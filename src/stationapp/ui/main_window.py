""" The station application's main window

Two tabs:
    Production      -- the guided operator workflow (ProductionPanel)
    Station status  -- environment health and jig serial topology

No business logic lives here -- the window asks services for state and
renders it. Workflow rules live in ProductionController and the domain.
"""

from __future__ import annotations

from PyQt6.QtCore import QEvent, QObject, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QColor, QFont
from PyQt6.QtWidgets import (
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMainWindow,
    QPushButton,
    QStackedWidget,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from stationapp.bootstrap import AppContext
from stationapp.services.health import HealthCheck, Severity, run_all_checks, summarise

import logging
from PyQt6.QtGui import QCloseEvent
from PyQt6.QtWidgets import QApplication, QMessageBox


from stationapp.concurrency.manager import OperationManager
from stationapp.services.serial_topology import (StationSerialTopologyService, SlotTopologyStatus, SerialTopology)

from stationapp.services.slot_eligibility import (JigEligibility, SlotEligibilityStatus)
from stationapp.domain.batch import Batch

from stationapp.services.jig_status_projection import (JigStatusProjection, JigView)
from stationapp.ui.widgets.jig_slot_grid import (JigSlotGrid)
from stationapp.ui.widgets.production_panel import ProductionPanel
from stationapp.ui.widgets.session_bar import SessionBar
from stationapp.ui.widgets.login_page import LoginPage
from stationapp.ui.widgets.production_settings_page import ProductionSettingsPage
from stationapp.ui.widgets.production_records_page import ProductionRecordsPage
from stationapp.ui.widgets.station_configuration import StationConfigurationWidget

logger = logging.getLogger(__name__)



_SEVERITY_COLOURS = {
    Severity.OK: QColor("#1b7f3b"),     # Green
    Severity.WARN: QColor("#b26a00"),    # Amber
    Severity.FAIL: QColor("#b3261e")    # red
}

_TOPOLOGY_COLOURS = {
    SlotTopologyStatus.READY: QColor("#1b7f3b"),     # Green
    SlotTopologyStatus.UNBOUND: QColor("#7a7a7a"),    # Grey
    SlotTopologyStatus.MISSING: QColor("#b3261e"),    # red
    SlotTopologyStatus.MOVED: QColor("#b26a00")       # Amber
}

_ELIGIBILITY_COLOURS = {
    SlotEligibilityStatus.ELIGIBLE: QColor("#1b7f3b"),
    SlotEligibilityStatus.BLOCKED_UNBOUND: QColor("#7a7a7a"),
    SlotEligibilityStatus.BLOCKED_MISSING: QColor("#b3261e"),
    SlotEligibilityStatus.BLOCKED_MOVED: QColor("#b26a00"),
}

# Health is re-checked on this interval while window is open
_HEALTH_REFRESH_MS = 30_000
_SERIAL_TOPOLOGY_REFRESH_MS = 5_000

class MainWindow(QMainWindow):
    _access_changed = pyqtSignal()
    _hold_changed = pyqtSignal()
    def __init__(self, context: AppContext) -> None:
        super().__init__()
        self._operation_manager = OperationManager(self)
        self._production_panel: ProductionPanel | None = None
        self._closing = False
        self._context = context
        self._last_topology: SerialTopology | None = None
        self._last_eligibility: (JigEligibility | None) = None

        self.setWindowTitle(
        f"Station App {context.app_version} - { context.station_label}"
        )
        self.resize(1150, 850)
        self._jig_status_projection = JigStatusProjection()
        self._active_batch_id: str | None = None
        self._build_ui()
        self.refresh_health()
        self.refresh_serial_topology()
        if self._production_panel is not None:
            # Initial READY evaluation, topping up the MAC cache if needed.
            self._production_panel.check_station(top_up=True)

        # The screen follows who is logged in. Logins end after a period
        # with no input at the station, so check periodically; any key,
        # click, touch or scan anywhere in the application is activity.
        self._activity_filter = None
        if self._context.access is not None:
            self._access_changed.connect(self._update_view, Qt.ConnectionType.QueuedConnection)
            self._context.access.add_listener(self._access_changed.emit)
            self._view_timer = QTimer(self)
            self._view_timer.setInterval(15_000)
            self._view_timer.timeout.connect(self._check_inactivity)
            self._view_timer.start()
            app = QApplication.instance()
            if app is not None:
                self._activity_filter = ActivityFilter(self._context.access, self)
                app.installEventFilter(self._activity_filter)
        self._update_view()
        # A hold (box rejection, QR scanned again, Batch Code not accepted)
        # opens the hold screen at once; reports run on worker threads.
        self._hold_screen_open = False
        if self._context.box_reports is not None:
            self._hold_changed.connect(self._on_hold_changed, Qt.ConnectionType.QueuedConnection)
            self._context.box_reports.add_listener(self._hold_changed.emit)
            QTimer.singleShot(0, self._on_hold_changed)
        self._start_pos_scanner()
        #Periodic re-check: Mpcli can be closed, a USB cable pulled. The
        # station's condition is not a startup time fact
        self._timer = QTimer(self)
        self._timer.setInterval(_HEALTH_REFRESH_MS)
        self._timer.timeout.connect(self.refresh_health)
        self._timer.start()
        self._topology_timer = QTimer(self)
        self._topology_timer.setInterval(_SERIAL_TOPOLOGY_REFRESH_MS)
        self._topology_timer.start()

        #-----------------UI CONSTRUCTION -------------------------------
    def _build_ui(self) -> None:
        # Login page when nobody is logged in; otherwise the work area,
        # whose content depends on the logged-in role.
        self._stack = QStackedWidget()
        self.setCentralWidget(self._stack)
        self._login_page: LoginPage | None = None
        if self._context.access is not None:
            self._login_page = LoginPage(self._context.access, station_label=self._context.station_label)
            self._stack.addWidget(self._login_page)

        root = QWidget()
        root_layout = QVBoxLayout(root)
        root_layout.setContentsMargins(4, 4, 4, 4)
        self._stack.addWidget(root)
        self._work_page = root

        self._session_bar: SessionBar | None = None
        if self._context.access is not None:
            self._session_bar = SessionBar(self._context.access, self, box_reports=self._context.box_reports)
            root_layout.addWidget(self._session_bar)

        tabs = QTabWidget()
        root_layout.addWidget(tabs, 1)
        self._tabs = tabs

        self._jig_slot_grid = JigSlotGrid(self._context.settings.jig_positions, self)
        tabs.addTab(self._build_production_tab(), "Production")

        self._settings_page: ProductionSettingsPage | None = None
        if self._context.production_settings is not None:
            self._settings_page = ProductionSettingsPage(
                self._context.production_settings,
                jig_configuration=self._context.jig_configuration,
                simulation=self._context.simulation,
            )
            tabs.addTab(self._settings_page, "Production settings")

        self._station_configuration: StationConfigurationWidget | None = None
        context = self._context
        if context.access is not None and context.jig_configuration is not None and context.golden_rig_configuration is not None:
            self._station_configuration = StationConfigurationWidget(
                access=context.access,
                users=context.users,
                jig_configuration=context.jig_configuration,
                golden_rig=context.golden_rig_configuration,
                operations=self._operation_manager,
                jig_positions=context.settings.jig_positions,
                topology_service=context.serial_topology_service,
                simulation=context.simulation,
                box_reports=context.box_reports,
                box_blocks=context.mac_cache,
                batch_codes=context.batch_codes,
                parent=self,
            )
            tabs.addTab(self._station_configuration, "Station configuration")

        # Supervisor-only (like every tab but Production): search the
        # local records by date, MAC, Operator, QR and Batch Code.
        self._records_page: ProductionRecordsPage | None = None
        if context.production_records is not None:
            self._records_page = ProductionRecordsPage(context.production_records, context.device_history, batch_lists=context.batch_lists, parent=self)
            tabs.addTab(self._records_page, "Production records")

        central = QWidget()
        tabs.addTab(central, "Station status")
        layout = QVBoxLayout(central)

        title = QLabel(f"Station {self._context.station_label}")
        title_font = QFont()
        title_font.setPointSize(14)
        title_font.setBold(True)
        title.setFont(title_font)
        layout.addWidget(title)

        self._summary_label = QLabel("Checking...")
        summary_font = QFont()
        summary_font.setPointSize(11)
        summary_font.setBold(True)
        self._summary_label.setFont(summary_font)
        layout.addWidget(self._summary_label)

        self._checks_table = QTableWidget(0, 3)
        self._checks_table.setHorizontalHeaderLabels(["Check", "Status", "Detail"])
        self._checks_table.verticalHeader().setVisible(False)
        self._checks_table.setEditTriggers(
            QTableWidget.EditTrigger.NoEditTriggers
        )

        slot_title = QLabel("Jig Serial Topology")
        slot_title_font = QFont()
        slot_title_font.setBold(True)
        slot_title.setFont(slot_title_font)
        layout.addWidget(slot_title)

        self._slot_summary_label = QLabel("Checking Jig...")
        layout.addWidget(self._slot_summary_label)
        self._slot_table = QTableWidget(0, 6)
        self._slot_table.setHorizontalHeaderLabels(
            [
                "Slot",
                "Topology",
                "Eligibility",
                "COM Port",
                "USB Location",
                "Identity",
            ]
        )
        self._slot_table.verticalHeader().setVisible(False)
        self._slot_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        slot_header = (self._slot_table.horizontalHeader())
        slot_header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        slot_header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        slot_header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        slot_header.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        slot_header.setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        layout.addWidget(self._slot_table)

        header = self._checks_table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        layout.addWidget(self._checks_table)

        footer = QHBoxLayout()
        self._stage_label = QLabel(
            f"Box: {self._context.settings.box_url}"
            if self._context.settings.is_stage_two
            else "Box: not configured"
        )
        footer.addWidget(self._stage_label)
        footer.addStretch()

        self._refresh_button = QPushButton("Re-check now")
        self._refresh_button.clicked.connect(self.refresh_health)
        footer.addWidget(self._refresh_button)

        self._refresh_topology_button = QPushButton("Re-check Jig")
        self._refresh_topology_button.clicked.connect(self.refresh_serial_topology)
        footer.addWidget(self._refresh_topology_button)

        layout.addLayout(footer)

    def _build_production_tab(self) -> QWidget:
        context = self._context
        if context.production is None or context.readiness is None:
            container = QWidget()
            layout = QVBoxLayout(container)
            layout.addWidget(QLabel("Production services are not available in this session."))
            layout.addWidget(self._jig_slot_grid, 1)
            return container

        self._production_panel = ProductionPanel(
            controller=context.production,
            readiness=context.readiness,
            operations=self._operation_manager,
            jig_grid=self._jig_slot_grid,
            station_id=context.settings.station_id,
            default_stock_firmware=context.settings.stock_firmware_path,
            default_pricol_firmware=context.settings.pricol_firmware_path,
            simulation=context.simulation,
            access=context.access,
            settings_service=context.production_settings,
            scan_debounce_ms=context.settings.qr_debounce_ms,
            batch_codes=context.batch_codes,
            batch_lists=context.batch_lists,
            box_reports=context.box_reports,
            parent=self,
        )
        if context.recovered_macs:
            QMessageBox.warning(
                self,
                "Startup recovery",
                f"{context.recovered_macs} MAC address(es) were left in PROGRAMMING when "
                "the application last stopped. They have been placed on HOLD and will not "
                "be reused. Inform the Supervisor.",
            )
        return self._production_panel

    def refresh_health(self) -> None:
        """ Run the health checks and render the result.
        Run synchronously for now. Once the LAN server arrives (Stage 2)
        thread -- but only then. Adding thread Machinery before there is
        anything slow to run would be premature.
        """
        checks = run_all_checks(self._context.settings)
        severity, summary = summarise(checks)

        self._summary_label.setText(summary)
        self._summary_label.setStyleSheet(
        f"color: {_SEVERITY_COLOURS[severity].name()};"
        )
        self._populate_table(checks)

    def _populate_table(self, checks: list[HealthCheck]) -> None:
        self._checks_table.setRowCount(len(checks))
        for row, check in enumerate(checks):
            name_item = QTableWidgetItem(check.name)
            status_item = QTableWidgetItem(check.severity.value)
            status_item.setForeground(_SEVERITY_COLOURS[check.severity])
            detail_item = QTableWidgetItem(check.detail)

            for col, item in enumerate((name_item, status_item, detail_item)):
                self._checks_table.setItem(row, col, item)
                
                
    def refresh_serial_topology(self) -> None:
        """Refresh and render current jig serial topology."""

        self._refresh_topology_button.setEnabled(False)

        try:
            topology = (self._context.serial_topology_service.refresh())
            eligibility = (self._context.slot_eligibility_service.evaluate(topology))
            self._last_topology = topology
            self._last_eligibility = eligibility
            self._render_serial_topology(topology)
            if self._last_eligibility is not None:
                eligible = (self._last_eligibility.eligible_count)
                total = len(self._last_eligibility.slots)
                blocked = (self._last_eligibility.blocked_count)
                if blocked == 0:
                    self._slot_summary_label.setText(f"All {total} slots available")
                    self._slot_summary_label.setStyleSheet("color: #1b7f3b;")
                elif eligible > 0:
                    self._slot_summary_label.setText(f"{eligible}/{total} slots available; {blocked} blocked")
                    self._slot_summary_label.setStyleSheet("color: #b26a00;")
                else:
                    self._slot_summary_label.setText(f"No slots available; {blocked}/{total} blocked")
                    self._slot_summary_label.setStyleSheet("color: #b3261e;")

        except Exception as exc:
            logger.exception("Serial topology refresh failed")

            self._slot_summary_label.setText(f"Topology check failed: {exc}")
            self._slot_summary_label.setStyleSheet("color: #b3261e;")

        finally:
            self._refresh_topology_button.setEnabled(True)


    def _render_serial_topology(self,topology: SerialTopology) -> None:

        self._last_topology = topology
        self._slot_table.setRowCount(len(topology.slots))

        for row, slot in enumerate(topology.slots):
            eligibility = None

            if self._last_eligibility is not None:
                eligibility = (self._last_eligibility.get(slot.slot_number))

            slot_item = QTableWidgetItem(str(slot.slot_number))
            status_item = QTableWidgetItem(slot.status.value)

            status_item.setForeground(_TOPOLOGY_COLOURS[slot.status])
            eligibility_item = QTableWidgetItem((eligibility.status.value if eligibility is not None else "-"))

            if eligibility is not None:
                eligibility_item.setForeground(_ELIGIBILITY_COLOURS[eligibility.status])

                eligibility_item.setToolTip(eligibility.reason)

            # Important:
            # only show the COM port when the slot is actually eligible.
            if (eligibility is not None and eligibility.eligible):
                visible_com = (eligibility.com_port or "-")
            else:
                visible_com = "-"

            com_item = QTableWidgetItem(visible_com)
            location = "-"

            if slot.port is not None:
                location = (slot.port.identity.location or "-")

            location_item = QTableWidgetItem(location)

            identity_item = QTableWidgetItem(slot.stable_key or "-")

            items = (
                slot_item,
                status_item,
                eligibility_item,
                com_item,
                location_item,
                identity_item,
            )

            # Show topology diagnostic on every cell.
            for item in items:
                item.setToolTip(slot.message)

            # Keep the more specific eligibility message
            # on the eligibility cell.
            if eligibility is not None:
                eligibility_item.setToolTip(eligibility.reason)

            # Optional visual indication for blocked slots.
            if (eligibility is not None and not eligibility.eligible):
                for item in items:
                    font = item.font()
                    font.setItalic(True)
                    item.setFont(font)

            for column, item in enumerate(items):
                self._slot_table.setItem(row, column, item)

        # ----- Summary ----------------------------------------

        if self._last_eligibility is None:
            self._slot_summary_label.setText("Jig eligibility unavailable")
            self._slot_summary_label.setStyleSheet("color: #b3261e;")
            return
        eligible = (self._last_eligibility.eligible_count)
        total = len(self._last_eligibility.slots)

        blocked = (self._last_eligibility.blocked_count)

        if blocked == 0:
            self._slot_summary_label.setText(f"All {total} slots available")
            self._slot_summary_label.setStyleSheet("color: #1b7f3b;")
        elif eligible > 0:
            self._slot_summary_label.setText(f"{eligible}/{total} slots available; {blocked} blocked")
            self._slot_summary_label.setStyleSheet("color: #b26a00;")
        else:
            self._slot_summary_label.setText(f"No slots available; {blocked}/{total} blocked")
            self._slot_summary_label.setStyleSheet("color: #b3261e;")
        
    def closeEvent(self, event: QCloseEvent) -> None:
        """ Request cooperative shutdown of all active oeprations """
        
        # Only a running production step needs the operator's decision;
        # background checks (readiness, rig identity) are simply stopped.
        from stationapp.ui.widgets.production_panel import PRODUCTION_OPERATIONS

        if all(self._operation_manager.get(operation_id) is None for operation_id in PRODUCTION_OPERATIONS):
            self.shutdown()
            event.accept()
            return
        if getattr(self, "_pos_scanner", None) is not None:
            self._pos_scanner.stop()
            
        answer = QMessageBox.question(self, "Operations are still running",
                (
                    "A station operation is still active.\n\n"
                    "Closing now cancels it. Any module being programmed will be "
                    "placed on HOLD and its MAC address quarantined.\n\n"
                    "Cancel the operation and close the application?"
                ),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
        )
        
        if answer is QMessageBox.StandardButton.No:
            event.ignore()
            return 
            
        self._closing = True
        self._timer.stop()
        self._topology_timer.stop()
        if self._production_panel is not None:
            self._production_panel.shutdown()
        self._operation_manager.cancel_all()
        
        # MPCLI observes cancellation through its process runner and is
        # terminated within its grace period.

        
        if not self._operation_manager.wait_for_all(timeout_ms=15_000):
            self._closing = False
            self._timer.start()
            self._topology_timer.start()
            QMessageBox.critical(self, "Unable to close safely", 
                                 (
                                    "An operation did not stop safely within 15 seconds. \n"
                                    "The application will remain open."
                                 ),
                            )
            event.ignore()
            return 
            
        event.accept()

    
    # ----------------------------------------------- HID POS scanner

    def _start_pos_scanner(self) -> None:
        self._pos_scanner = None
        if not getattr(self._context.settings, "qr_scanner_hid_pos", False):
            return
        from stationapp.ui.widgets.pos_scanner_bridge import PosScannerBridge

        bridge = PosScannerBridge(self)
        self.attach_pos_scanner(bridge)
        bridge.start()

    def attach_pos_scanner(self, bridge) -> None:
        self._pos_scanner = bridge
        bridge.scanned.connect(self._on_pos_scan)

    def _on_pos_scan(self, raw: str) -> None:
        """A HID POS read goes where a keyboard scan would have gone: the
        module QR field while the batch is waiting for a QR."""
        access = self._context.access
        if access is not None and access.note_activity():
            logger.info("HID POS scan ignored - the login had lapsed: %r", raw)
            return
        panel = self._production_panel
        if panel is not None and panel.qr_input.isEnabled():
            panel.qr_input.submit(raw)
            return
        logger.info("HID POS scan ignored - no scan expected now: %r", raw)

    def shutdown(self, timeout_ms: int = 10_000) -> None:
        """Stop timers and background work (application exit, tests)."""
        self._closing = True
        if getattr(self, "_activity_filter", None) is not None:
            app = QApplication.instance()
            if app is not None:
                app.removeEventFilter(self._activity_filter)
            self._activity_filter = None
        if getattr(self, "_pos_scanner", None) is not None:
            self._pos_scanner.stop()
        for timer in (self._timer, self._topology_timer, getattr(self, "_view_timer", None)):
            if timer is not None:
                timer.stop()
        if self._production_panel is not None:
            self._production_panel.shutdown()
        self._operation_manager.cancel_all()
        self._operation_manager.wait_for_all(timeout_ms=timeout_ms)

    def _on_hold_changed(self) -> None:
        """Open the blocking hold screen while the station is on hold.

        A qr_already_used decision alone does not stop the line (R14): its
        screen opens once for each new set of modules and can be put off."""
        if self._closing:
            return
        reports = self._context.box_reports
        try:
            hold = reports.service.hold()
            on_hold = hold.on_hold
        except Exception:  # noqa: BLE001 - the indicator must not crash the window
            logger.exception("Hold state unavailable")
            return
        if on_hold != getattr(self, "_last_on_hold", None):
            self._last_on_hold = on_hold
            if self._production_panel is not None:
                # START follows the hold at once, not at the next check.
                self._production_panel.refresh_readiness()
        if self._hold_screen_open:
            return
        pending = frozenset(hold.repeated_qr_keys) if hold.decision_pending and not on_hold else frozenset()
        if not on_hold and (not pending or pending <= getattr(self, "_decisions_shown", frozenset())):
            if self._session_bar is not None:
                self._session_bar.render()
            return
        self._decisions_shown = getattr(self, "_decisions_shown", frozenset()) | pending
        from stationapp.ui.dialogs.access_dialogs import ClearHoldDialog

        self._hold_screen_open = True
        try:
            dialog = ClearHoldDialog(reports.service, self, blocking=True)
            dialog.resize(max(self.width() - 80, 760), max(self.height() - 120, 560))
            dialog.exec()
        finally:
            self._hold_screen_open = False
        if self._session_bar is not None:
            self._session_bar.render()
        # Another hold may have arrived while the screen was open.
        QTimer.singleShot(0, self._on_hold_changed)

    def _check_inactivity(self) -> None:
        """End lapsed logins (recorded and audited), then follow the view."""
        access = self._context.access
        if access is not None and not self._closing:
            try:
                access.expire_if_idle()
            except Exception:  # noqa: BLE001 - the timer must keep running
                logger.exception("Inactivity check failed")
        self._update_view()

    def _update_view(self) -> None:
        """Login page, Operator view or Supervisor view."""
        access = self._context.access
        if access is None:
            role = "SUPERVISOR"          # no access control (tests / tooling)
        elif access.supervisor is not None:
            role = "SUPERVISOR"
        elif access.operator is not None:
            role = "OPERATOR"
        else:
            role = None

        if role is None:
            if self._login_page is not None:
                if self._stack.currentWidget() is not self._login_page:
                    self._login_page.reset()
                self._stack.setCurrentWidget(self._login_page)
            return

        self._stack.setCurrentWidget(self._work_page)
        supervisor = role == "SUPERVISOR"
        for index in range(1, self._tabs.count()):
            self._tabs.setTabVisible(index, supervisor)
        self._tabs.tabBar().setVisible(supervisor)
        if not supervisor:
            self._tabs.setCurrentIndex(0)
        if self._production_panel is not None and self._production_panel.supervisor_view != supervisor:
            self._production_panel.set_supervisor_view(supervisor)
        if self._session_bar is not None:
            self._session_bar.set_compact(not supervisor)
        self.current_role = role

    def show_batch_snapshot(self, view: JigView) -> None:
        """Render an already-projected manufacturing snapshot.

        Call this only on the Qt GUI thread.
        """
        if view.station_id != self._context.settings.station_id:
            raise ValueError("Batch belongs to another station")

        if view.jig_id != self._context.settings.jig_id:
            raise ValueError("Batch belongs to another jig")

        self._jig_slot_grid.update_view(view)
        self._active_batch_id = view.batch_id


    def show_batch(self, batch: Batch) -> None:
        """Convenience adapter for GUI-thread batch updates."""
        self.show_batch_snapshot(self._jig_status_projection.project(batch))


    def clear_active_batch(self) -> None:
        """Clear display after the production controller closes a batch."""
        self._active_batch_id = None
        self._jig_slot_grid.clear_batch()
    
       
            
            


class ActivityFilter(QObject):
    """Application-wide event filter: real input resets the inactivity
    timer. Input that arrives after the logins lapsed ends them and is
    dropped, so the click that wakes an idle station acts on nothing."""

    _INPUT = frozenset({
        QEvent.Type.KeyPress,
        QEvent.Type.MouseButtonPress,
        QEvent.Type.MouseButtonDblClick,
        QEvent.Type.Wheel,
        QEvent.Type.TouchBegin,
    })

    def __init__(self, access, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._access = access

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802 - Qt API
        # One event reaches the filter once per widget it propagates
        # through; only the first delivery (to a widget) counts.
        if event.type() in self._INPUT and watched.isWidgetType():
            try:
                return self._access.note_activity()
            except Exception:  # noqa: BLE001 - input must never be lost to a fault here
                logger.exception("Activity tracking failed")
        return False
