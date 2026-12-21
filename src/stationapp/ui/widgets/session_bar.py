"""Always-visible strip: session state, logins, box reports and holds."""

from __future__ import annotations

from PyQt6.QtCore import Qt, QTimer, pyqtSignal
from PyQt6.QtWidgets import QFrame, QHBoxLayout, QLabel, QMessageBox, QPushButton, QWidget

from stationapp.services.access import StationAccessService
from stationapp.services.box_reporting import BoxReportScheduler
from stationapp.ui.dialogs.access_dialogs import ClearHoldDialog, SupervisorLoginDialog

GREEN = "#166534"
RED = "#991b1b"
AMBER = "#92400e"
GREY = "#64748b"


class SessionBar(QFrame):
    _changed = pyqtSignal()

    def __init__(self, access: StationAccessService, parent: QWidget | None = None, *, box_reports: BoxReportScheduler | None = None) -> None:
        super().__init__(parent)
        self._access = access
        self._compact = False
        self.setFrameShape(QFrame.Shape.StyledPanel)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(8, 4, 8, 4)

        self.session_label = QLabel()
        self.operator_label = QLabel()
        self.supervisor_label = QLabel()
        for label in (self.session_label, self.operator_label, self.supervisor_label):
            label.setTextFormat(Qt.TextFormat.RichText)
            layout.addWidget(label)
            layout.addSpacing(18)
        layout.addStretch()

        self._sync = box_reports
        self.sync_label = QLabel()
        self.sync_label.setTextFormat(Qt.TextFormat.RichText)
        self.sync_button = QPushButton("Report now")
        self.sync_button.clicked.connect(self._sync_now)
        # Always visible while the box has the line stopped (R14-R16).
        self.hold_button = QPushButton("LINE STOPPED - Clear hold")
        self.hold_button.setStyleSheet(f"QPushButton {{ color: white; background: {RED}; font-weight: 700; padding: 4px 10px; }}")
        self.hold_button.clicked.connect(self._clear_hold)
        self.hold_button.hide()
        if box_reports is not None:
            layout.addWidget(self.sync_label)
            layout.addWidget(self.sync_button)
            layout.addWidget(self.hold_button)
            layout.addSpacing(18)
            box_reports.add_listener(self._changed.emit)
        else:
            self.sync_label.hide()
            self.sync_button.hide()

        self.error_codes_button = QPushButton("Error codes")
        self.error_codes_button.setToolTip("What each MPCLI error number means and what to do")
        self.error_codes_button.clicked.connect(self._show_error_codes)
        layout.addWidget(self.error_codes_button)

        self.operator_button = QPushButton()
        self.operator_button.clicked.connect(self._toggle_operator)
        layout.addWidget(self.operator_button)

        self.supervisor_button = QPushButton()
        self.supervisor_button.clicked.connect(self._toggle_supervisor)
        layout.addWidget(self.supervisor_button)

        self._changed.connect(self.render, Qt.ConnectionType.QueuedConnection)
        access.add_listener(self._changed.emit)

        # Logins end after inactivity; keep the labels honest.
        self._timer = QTimer(self)
        self._timer.setInterval(30_000)
        self._timer.timeout.connect(self.render)
        self._timer.start()
        self.render()

    def render(self) -> None:
        access = self._access
        session = access.session
        if session is None:
            self.session_label.setText(f"<b>Session:</b> <span style='color:{RED}'>none - Supervisor must start one</span>")
        else:
            started = session.started_at.astimezone().strftime("%d-%b %H:%M")
            self.session_label.setText(f"<b>Session:</b> <span style='color:{GREEN}'>OPEN</span> since {started} ({session.supervisor_id})")

        operator = access.operator
        if operator is None:
            colour = GREY if session is None else AMBER
            self.operator_label.setText(f"<b>Operator:</b> <span style='color:{colour}'>not logged in</span>")
        else:
            self.operator_label.setText(f"<b>Operator:</b> {operator.label}")

        supervisor = access.supervisor
        self.supervisor_label.setText(
            f"<b>Supervisor:</b> {supervisor.label}" if supervisor else f"<b>Supervisor:</b> <span style='color:{GREY}'>-</span>"
        )

        # Logins happen on the login screen; the bar offers only
        # Supervisor elevation (Operator view) and Log out.
        self.operator_button.setText("Log out" + (" Supervisor" if supervisor and operator else ""))
        self.operator_button.setEnabled(operator is not None or supervisor is not None)
        self.supervisor_button.setText("Supervisor")
        self.supervisor_button.setVisible(supervisor is None and operator is not None)

        compact = self._compact
        self.session_label.setVisible(not compact)
        self.supervisor_label.setVisible(not compact)
        if self._sync is not None:
            self.sync_label.setVisible(not compact)
            self.sync_button.setVisible(not compact)
        self._render_sync()

    def set_compact(self, compact: bool) -> None:
        """Operator view: name and buttons only."""
        self._compact = compact
        self.render()

    def _render_sync(self) -> None:
        if self._sync is None:
            return
        try:
            status = self._sync.service.status()
        except Exception:  # noqa: BLE001 - indicator only
            self.sync_label.setText("<b>Box:</b> status unavailable")
            return
        self.hold_button.setVisible(status.hold.needs_supervisor)
        self.hold_button.setText("LINE STOPPED - Clear hold" if status.on_hold else "QR decision needed")
        if status.on_hold:
            text, colour = "LINE STOPPED - on hold", RED
        elif status.hold.decision_pending:
            text, colour = f"QR already used on another module - Supervisor decision needed ({len(status.hold.qr_used_elsewhere)})", AMBER
        elif status.running:
            text, colour = "reporting...", GREY
        elif not status.configured:
            text, colour = f"not configured ({status.pending_modules} modules queued)", AMBER
        elif status.login_required and status.pending_modules:
            text, colour = f"{status.pending_modules} modules wait for a login", AMBER
        elif status.last_error and status.pending_modules:
            text, colour = f"not answering - {status.pending_modules} modules queued, retrying", AMBER
        else:
            text, colour = f"{status.pending_modules} modules to report", GREEN
        if status.last_success_at is not None:
            text += f" &middot; last report {status.last_success_at.astimezone():%H:%M}"
        self.sync_label.setText(f"<b>Box:</b> <span style='color:{colour}'>{text}</span>")
        self.sync_button.setEnabled(status.configured and not status.running)

    def _sync_now(self) -> None:
        if self._sync is not None:
            self._sync.request("MANUAL")
            self.render()

    def _clear_hold(self) -> None:
        if self._sync is not None and ClearHoldDialog(self._sync.service, self).exec():
            QMessageBox.information(self, "Hold cleared", "The hold is cleared and the Supervisor's decisions are recorded.")
            self.render()

    def _show_error_codes(self) -> None:
        from stationapp.ui.dialogs.error_codes_dialog import ErrorCodesDialog

        ErrorCodesDialog(self).exec()

    def _toggle_operator(self) -> None:
        self._access.logout_current()

    def _toggle_supervisor(self) -> None:
        if self._access.supervisor is not None:
            return
        dialog = SupervisorLoginDialog(self._access, self)
        if dialog.exec() and self._access.session is None:
            QMessageBox.information(
                self,
                "No production session",
                "Open Station configuration -> Session to review the jig and Golden Rig and start a session.",
            )
