"""Production orchestrator: drives one batch through the fixed workflow.

This is the application state/service layer the README requires to
enforce the production sequence. The GUI only asks it to start a batch,
advance, scan a QR or release a finished batch; every rule about what
may happen next lives in the Batch aggregate and in this controller,
never in button enablement.

Threading model
---------------
advance() blocks for the duration of an automatic stage and is meant to
run on an OperationManager worker thread. Inside a stage, every eligible
slot gets its own worker (one MPCLI subprocess per populated slot).
All Batch mutations happen under a single lock, so the GUI can take a
consistent snapshot() at any time from the Qt thread.

Persistence model
-----------------
State is written before and after every external operation. In
particular, MACs are persisted as PROGRAMMING before MPCLI starts, so a
crash leaves them for RecoveryRepository to quarantine rather than
silently returning them to the pool.
"""

from __future__ import annotations

import hashlib
import logging
import re
import threading
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol

from stationapp.concurrency.cancellation import CancellationToken
from stationapp.domain.batch import Batch, BatchState, ProgrammingMode, RetryStep, SlotDisposition
from stationapp.domain.batch_code import BatchCodeError, BatchCodeState, completed_codes
from stationapp.domain.errors import DomainError, DuplicateModuleQr, VerificationMismatch
from stationapp.domain.events import EventType, ManufacturingEvent
from stationapp.domain.golden_rig import GoldenRigTarget
from stationapp.domain.mac import TEMPORARY_ALLOCATION_ID, AllocatedMac, MacAddress, MacPurpose, temporary_stock_mac
from stationapp.domain.slot import DeviceState
from stationapp.domain.users import AccessError, AuthenticatedUser
from stationapp.drivers.mpcli.driver import PHASE_ERASING, PHASE_FLASHING, PHASE_SESSION_ERASE, PHASE_WRITING_MAC
from stationapp.drivers.mpcli.types import IdentityOutcome
from stationapp.drivers.pricol.functional import FunctionalTestOutcome
from stationapp.drivers.qr_scanner import InvalidScan, ScanFormat
from stationapp.services.golden_rig_eligibility import GoldenRigEligibilityService
from stationapp.services.golden_rig_lock import golden_rig_exchange
from stationapp.services.golden_rig_result_processor import GoldenRigResultProcessor
from stationapp.services.golden_rig_service import GoldenRigTestReport
from stationapp.services.jig_status_projection import JigStatusProjection, JigView
from stationapp.services import process_timing as timing
from stationapp.services.process_timing import ProcessTiming
from stationapp.services.programming import (
    ProgrammingTarget,
    SlotProgrammingResult,
    SlotReadbackResult,
)
from stationapp.services.workflow import OperatorWorkflow, WorkflowService

# SDK 8.0 Module.repeated_qr values (box_reporting.REPROGRAMMED / SUPPLIER_DUPLICATE).
REPEATED_QR_REPROGRAMMED = "reprogrammed"
REPEATED_QR_SUPPLIER_DUPLICATE = "supplier_duplicate"

logger = logging.getLogger(__name__)

# Printable ASCII without spaces. Tighten once the module QR format is fixed.
DEFAULT_QR_PATTERN = r"^[!-~]{4,128}$"

# (stock image, pricol image, chip_erase=<Supervisor's per-tray choice>)
ProgrammerFactory = Callable[..., "SlotProgrammer"]

# Step names recorded with STAGE_RETRY events (operator RETRY on a slot).
STAGE_STOCK_PROGRAMMING = "STOCK_PROGRAMMING"
STAGE_STOCK_RF = "STOCK_RF_TEST"
STAGE_PRICOL_PROGRAMMING = "PRICOL_PROGRAMMING"
STAGE_PRICOL_APP = "PRICOLAPP_TEST"
STAGE_PRICOL_DFU = "PRICOLDFU_TEST"

_RETRY_STAGE = {
    RetryStep.STOCK: STAGE_STOCK_PROGRAMMING,
    RetryStep.STOCK_RF: STAGE_STOCK_RF,
    RetryStep.PRICOL: STAGE_PRICOL_PROGRAMMING,
    RetryStep.PRICOL_APP: STAGE_PRICOL_APP,
    RetryStep.PRICOL_DFU: STAGE_PRICOL_DFU,
}

# Job number (never a slot) of the one worker that runs every RF retry
# together in a single Golden Rig request.
_RF_GROUP = 0

# MPCLI output lines written to the log when a programming run fails.
_FAILURE_TAIL_LINES = 25


class ProductionError(Exception):
    """A production command was refused; the message is operator-facing."""


# ---------------------------------------------------------------------------
# Ports
# ---------------------------------------------------------------------------


class SlotProgrammer(Protocol):
    """ProgrammingService, or a simulator with the same surface."""

    def program_stock(self, target: ProgrammingTarget, *, cancellation_token: CancellationToken | None = None, on_phase: Callable[[str], None] | None = None) -> SlotProgrammingResult: ...

    def program_pricol(self, target: ProgrammingTarget, *, cancellation_token: CancellationToken | None = None, on_phase: Callable[[str], None] | None = None) -> SlotProgrammingResult: ...

    def verify_stock_mac(self, target: ProgrammingTarget, *, cancellation_token: CancellationToken | None = None) -> SlotReadbackResult: ...

    def verify_pricol_mac(self, target: ProgrammingTarget, *, cancellation_token: CancellationToken | None = None) -> SlotReadbackResult: ...


class RfTester(Protocol):
    """GoldenRigService, or a simulator with the same surface."""

    def run_test(self, *, batch_id: str, station_id: str, jig_id: str, targets: tuple[GoldenRigTarget, ...], cancel_event: threading.Event | None = None) -> GoldenRigTestReport: ...


class FunctionalTester(Protocol):
    """Pricol UART functional test (PRICOLAPP / PRICOLDFU after reset).

    Returns True (pass), False (fail) or None when the outcome could not
    be established, or a FunctionalTestOutcome carrying that verdict plus
    the command/response evidence. None quarantines the slot on HOLD.
    """

    def run_app_test(self, *, slot_number: int, com_port: str, cancellation_token: CancellationToken | None = None) -> bool | None | FunctionalTestOutcome: ...

    def run_dfu_test(self, *, slot_number: int, com_port: str, cancellation_token: CancellationToken | None = None) -> bool | None | FunctionalTestOutcome: ...


class ProductionAccess(Protocol):
    """StationAccessService: who may run production right now."""

    def require_production_access(self) -> tuple[str, str]:
        """(session_id, operator_id), or raise AccessError."""
        ...


class QrReuseGate(Protocol):
    """BoxReportService: the station hold for a QR scanned again."""

    def scanning_stopped(self) -> bool: ...

    def hold_for_reused_qr(self, qr: str, previous: str, batch_id: str) -> None: ...

    def reuse_decision(self, qr: str) -> str | None: ...

    def reuse_bound(self, qr: str) -> None: ...

    def reuse_committed(self, qrs) -> None: ...

    def reprogramming(self, session_id: str | None) -> bool: ...


class BatchCodes(Protocol):
    """BatchCodeService: the session's running Batch Code."""

    def problem(self, session_id: str | None = None) -> str | None: ...

    def allocate(self, session_id: str | None, passed: tuple[bool, ...]) -> tuple[tuple[str, ...], BatchCodeState]: ...

    def notify(self) -> None: ...

    def codes_completed(self, session_id: str | None, codes: tuple[str, ...]) -> None: ...


class ProductionStore(Protocol):
    """SqlProductionStore, or an in-memory double in tests."""

    def create(self, batch: Batch, events: Iterable[ManufacturingEvent] = ()) -> None: ...

    def reserve_macs(self, batch: Batch, purpose: MacPurpose, slot_numbers: tuple[int, ...]) -> tuple[AllocatedMac, ...]: ...

    def save(self, batch: Batch, events: Iterable[ManufacturingEvent] = ()) -> None: ...

    def save_and_enqueue(self, batch: Batch, events: Iterable[ManufacturingEvent], upload_payload: dict[str, Any], *, batch_code_state: BatchCodeState | None = None) -> str: ...

    def module_qr_in_use(self, module_qr: str) -> bool: ...


# ---------------------------------------------------------------------------
# Values exchanged with the GUI
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SlotPort:
    """Session binding of one physical slot to its programming interface."""

    slot_number: int
    port_identity: str
    com_port: str


@dataclass(frozen=True, slots=True)
class SlotActivity:
    text: str
    progress: int | None = None


@dataclass(frozen=True, slots=True)
class ProductionSnapshot:
    """Consistent, immutable view of the controller for rendering."""

    workflow: OperatorWorkflow | None
    jig: JigView | None
    last_error: str | None
    running: bool
    programming_mode: ProgrammingMode | None = None
    batch_label: str | None = None
    occupied_slots: tuple[int, ...] = ()
    restarts: int = 0
    # (slot, RetryStep) of each failed slot the operator may RETRY now,
    # i.e. while the rest of the tray waits at the next step.
    retry_slots: tuple[tuple[int, RetryStep], ...] = ()

    @property
    def has_batch(self) -> bool:
        return self.workflow is not None


# States whose primary action is an operator confirmation followed,
# possibly, by an automatic stage.
_OPERATOR_STATES = frozenset({
    BatchState.STOCK_MACS_RESERVED,
    BatchState.AWAITING_STOCK_PROGRAM_MODE,
    BatchState.STOCK_READBACK_VERIFIED,
    BatchState.AWAITING_STOCK_RF_MODE,
    BatchState.PRICOL_MACS_RESERVED,
    BatchState.AWAITING_PRICOL_PROGRAM_MODE,
    BatchState.PRICOL_READBACK_VERIFIED,
    BatchState.AWAITING_FUNCTIONAL_TEST_MODE,
    BatchState.AWAITING_PRICOLAPP_RESET,
    BatchState.AWAITING_PRICOLDFU_RESET,
    BatchState.QR_BOUND,
})

_FINISHED_STATES = frozenset({
    BatchState.COMMITTED,
    BatchState.UPLOAD_PENDING,
    BatchState.UPLOADED,
    BatchState.ABORTED,
})


class ProductionController:
    """Owns the active batch and executes the production workflow."""

    def __init__(self, *, station_id: str, jig_id: str, slot_count: int, store: ProductionStore, rf_tester: RfTester, functional_tester: FunctionalTester, programmer: SlotProgrammer | None = None, programmer_factory: ProgrammerFactory | None = None, readiness_gate: Callable[[ProgrammingMode, tuple[int, ...]], tuple[str, ...]] | None = None, qr_pattern: str = DEFAULT_QR_PATTERN, require_firmware: bool = True, access: ProductionAccess | None = None, temporary_stock_mac_base: MacAddress | None = None, enabled_slots: Callable[[], tuple[int, ...]] | None = None, qr_format: ScanFormat | None = None, qr_reuse: QrReuseGate | None = None, batch_codes: BatchCodes | None = None, process_timing: ProcessTiming | None = None) -> None:
        """programmer_factory builds a programmer for the firmware images
        chosen at batch setup; programmer is a fixed alternative.

        temporary_stock_mac_base: Stock + Pricol batches program slot N
        with base + N - 1 for the Stock stages, or with the built-in
        TEMPORARY_STOCK_MACS when None; only the Pricol MAC comes from a
        box block.

        qr_reuse: with it, a QR already bound on this station puts the
        station on hold instead of being refused, and is bound again (a
        re-worked module) once a supervisor has cleared the hold.

        batch_codes: with it, a tray starts only once the session's Batch
        Code series is entered, and each committed tray's modules are
        recorded with their Batch Code (SDK 7.0 batch_id).

        process_timing: where step durations are written (by default the
        timing log, logs/stationapp_timing.log).

        Every step runs once per slot. A slot that fails is tried again
        only when the operator presses its RETRY (retry_slot), as often as
        needed, while the rest of the tray waits at the next step."""
        if slot_count not in (4, 8):
            raise ValueError("slot_count must be 4 or 8")
        if (programmer is None) == (programmer_factory is None):
            raise ValueError("Provide exactly one of programmer or programmer_factory")

        self._station_id = station_id
        self._jig_id = jig_id
        self._slot_count = slot_count
        self._store = store
        self._programmer = programmer
        self._programmer_factory = programmer_factory
        self._require_firmware = require_firmware
        self._access = access
        self._temporary_stock_mac_base = temporary_stock_mac_base
        self._qr_reuse = qr_reuse
        self._batch_codes = batch_codes
        self._timing = process_timing or ProcessTiming()
        # Operator retries in this tray per (slot, step), for the records.
        self._retry_counts: Counter[tuple[int, RetryStep]] = Counter()
        # The current tray's chip-erase choice, for the timing log.
        self._chip_erase = True
        self._enabled_slots = enabled_slots
        self._qr_format = qr_format
        self._commit_listeners: list[Callable[[Batch], None]] = []
        self._rf_tester = rf_tester
        self._functional = functional_tester
        self._readiness_gate = readiness_gate
        self._qr_pattern = re.compile(qr_pattern)

        self._lock = threading.RLock()
        self._batch: Batch | None = None
        self._ports: dict[int, SlotPort] = {}
        # Every loaded slot's port: a restart binds them all again.
        self._tray_ports: dict[int, SlotPort] = {}
        self._activity: dict[int, SlotActivity] = {}
        self._last_error: str | None = None
        self._running = False
        self._listeners: list[Callable[[], None]] = []

        self._workflow = WorkflowService()
        self._projection = JigStatusProjection()
        self._rf_eligibility = GoldenRigEligibilityService()
        self._rf_processor = GoldenRigResultProcessor()

    # ------------------------------------------------------------------
    # Observation
    # ------------------------------------------------------------------

    def add_listener(self, callback: Callable[[], None]) -> None:
        """callback is invoked from any thread after each state change."""
        self._listeners.append(callback)

    @property
    def batch(self) -> Batch | None:
        return self._batch

    @property
    def is_running(self) -> bool:
        """Automatic steps are running now (no lock: a plain flag read)."""
        return self._running

    @property
    def has_active_batch(self) -> bool:
        """A batch exists and is not yet committed or aborted."""
        with self._lock:
            return self._batch is not None and self._batch.state not in _FINISHED_STATES

    @property
    def qr_format(self) -> ScanFormat | None:
        return self._qr_format

    @property
    def slot_count(self) -> int:
        return self._slot_count

    def snapshot(self) -> ProductionSnapshot:
        with self._lock:
            batch = self._batch
            if batch is None:
                return ProductionSnapshot(workflow=None, jig=None, last_error=self._last_error, running=self._running)

            view = self._projection.project(batch)
            if self._activity:
                view = replace(
                    view,
                    slots=tuple(
                        self._overlay(slot_view)
                        for slot_view in view.slots
                    ),
                )

            return ProductionSnapshot(
                workflow=self._workflow.describe(batch),
                jig=view,
                last_error=self._last_error,
                running=self._running,
                programming_mode=batch.programming_mode,
                batch_label=batch.batch_label,
                occupied_slots=tuple(batch.occupied_slot_numbers or ()),
                restarts=batch.restart_count,
                retry_slots=tuple(
                    (number, step)
                    for number in sorted(batch.slots)
                    if (step := batch.retry_step(number)) is not None
                ),
            )

    def _overlay(self, slot_view):
        activity = self._activity.get(slot_view.number)
        if activity is None:
            return slot_view
        return replace(
            slot_view,
            stage=activity.text,
            progress=activity.progress if activity.progress is not None else slot_view.progress,
        )

    # ------------------------------------------------------------------
    # Commands
    # ------------------------------------------------------------------

    def start_batch(self, *, occupied: tuple[int, ...], ports: Mapping[int, SlotPort], mode: ProgrammingMode, batch_label: str | None = None, operator_id: str | None = None, stock_firmware: Path | None = None, pricol_firmware: Path | None = None, chip_erase: bool = True) -> Batch:
        """READY -> START: create the batch, bind ports, reserve Stock MACs.

        chip_erase: the Supervisor's per-tray choice; erase the whole flash
        before Stock and Pricol programming of this tray."""
        with self._lock:
            if self._running:
                raise ProductionError("Another production step is still running")

            if self._batch is not None and self._batch.state not in _FINISHED_STATES:
                raise ProductionError("The current batch has not been completed")

            session_id = None
            if self._access is not None:
                # The authenticated Operator, never a typed-in name, owns the batch.
                session_id, operator_id = self._require_access()

            if self._batch_codes is not None:
                problem = self._batch_codes.problem(session_id)
                if problem:
                    raise ProductionError(problem)

            occupied = tuple(sorted(occupied))
            if self._enabled_slots is not None:
                disabled = sorted(set(occupied) - set(self._enabled_slots()))
                if disabled:
                    raise ProductionError(
                        "Slot(s) " + ", ".join(map(str, disabled)) + " are disabled by the Supervisor"
                    )
            if not occupied:
                raise ProductionError("Select at least one loaded slot")

            missing = [number for number in occupied if number not in ports]
            if missing:
                raise ProductionError(
                    "No verified programming interface for slot(s) "
                    + ", ".join(str(number) for number in missing)
                )

            if self._readiness_gate is not None:
                problems = self._readiness_gate(mode, occupied)
                if problems:
                    raise ProductionError("Station is not READY: " + "; ".join(problems))

            if mode is ProgrammingMode.STOCK_ONLY:
                pricol_firmware = None

            firmware = {}
            if self._programmer_factory is not None:
                if self._require_firmware and stock_firmware is None:
                    raise ProductionError("Select the Stock firmware image")
                if self._require_firmware and mode is ProgrammingMode.STOCK_AND_PRICOL and pricol_firmware is None:
                    raise ProductionError("Select the Pricol firmware image")
                try:
                    self._programmer = self._programmer_factory(stock_firmware, pricol_firmware, chip_erase=chip_erase)
                    firmware = {
                        "stock_firmware": _firmware_identity(stock_firmware),
                        "pricol_firmware": _firmware_identity(pricol_firmware),
                    }
                except (OSError, ValueError) as exc:
                    raise ProductionError(f"Firmware configuration invalid: {exc}") from exc

            batch = Batch(
                station_id=self._station_id,
                jig_id=self._jig_id,
                slot_count=self._slot_count,
                programming_mode=mode,
                batch_label=(batch_label or "").strip() or None,
                operator_id=(operator_id or "").strip() or None,
                session_id=session_id,
            )
            batch.configure_occupied_slots(occupied)

            self._store.create(batch, [self._event(batch, EventType.BATCH_CREATED, mode=mode.value, occupied=list(occupied), batch_label=batch.batch_label, operator_id=batch.operator_id, session_id=session_id, chip_erase=chip_erase, **firmware)])

            self._batch = batch
            self._ports = {number: ports[number] for number in occupied}
            self._tray_ports = dict(self._ports)
            self._activity = {}
            self._last_error = None
            self._retry_counts.clear()

            batch.begin_port_binding()
            events = []
            for number in occupied:
                port = self._ports[number]
                batch.bind_port(number, port.port_identity)
                events.append(self._event(batch, EventType.PORT_BOUND, slot=number, port_identity=port.port_identity, com_port=port.com_port))
            self._store.save(batch, events)

            try:
                if mode is ProgrammingMode.STOCK_AND_PRICOL:
                    records = self._temporary_stock_macs(batch, occupied)
                else:
                    records = self._store.reserve_macs(batch, MacPurpose.STOCK_RF_TEST, occupied)
            except Exception as exc:
                # Reservation is atomic in the repository: nothing was consumed.
                batch.abort(f"Stock MAC reservation failed: {exc}")
                self._store.save(batch, [self._event(batch, EventType.HOLD_PLACED, reason=batch.hold_reason)])
                self._notify()
                raise ProductionError(str(batch.hold_reason)) from exc

            batch.accept_stock_reservations(records)
            self._store.save(batch, [
                self._event(batch, EventType.STOCK_MAC_RESERVED, slot=record.slot_number, mac=str(record.address), allocation_id=record.allocation_id)
                for record in records
            ])

            self._chip_erase = chip_erase
            logger.info("Batch started | batch_id=%s mode=%s occupied=%s chip_erase=%s", batch.batch_id, mode.value, occupied, chip_erase)

        self._notify()
        return batch

    def advance(self, cancellation_token: CancellationToken | None = None) -> None:
        """Perform the current operator confirmation and any automatic stage.

        Runs until the batch next needs the operator. Blocking: call on a
        worker thread.
        """
        with self._lock:
            batch = self._require_batch()
            if self._running:
                raise ProductionError("A production step is already running")
            if self._access is not None:
                try:
                    self._require_access()
                except ProductionError as exc:
                    self._last_error = str(exc)
                    self._notify()
                    raise
            self._running = True
            self._last_error = None

        self._notify()

        try:
            self._advance(batch, cancellation_token)
        except ProductionError as exc:
            self._fail(str(exc))
            raise
        except DomainError as exc:
            self._fail(str(exc))
            raise ProductionError(str(exc)) from exc
        except Exception as exc:
            logger.exception("Production step failed | batch_id=%s", batch.batch_id)
            self._fail(f"Unexpected error: {exc}")
            raise
        finally:
            with self._lock:
                self._running = False
                self._activity = {}
                if self._batch is not None:
                    try:
                        self._store.save(self._batch)
                    except Exception:  # noqa: BLE001 - do not mask the original error
                        logger.exception("Could not persist batch state after step")
            self._notify()

    def scan_qr(self, raw: str) -> int:
        """Bind a scanned QR to the next eligible slot (ascending order)."""
        with self._lock:
            batch = self._require_batch()

            if self._running:
                raise ProductionError("Wait for the current step to finish before scanning")

            if batch.state is not BatchState.QR_SCANNING:
                raise ProductionError("QR scanning is not active")

            if self._access is not None:
                self._require_access()

            if self._qr_reuse is not None and self._qr_reuse.scanning_stopped():
                raise ProductionError("STATION ON HOLD: a QR was scanned again. A Supervisor must check the module and clear the hold.")

            qr = raw.strip()
            if self._qr_format is not None:
                # Same normalisation as the scanner field (hex only, last N),
                # enforced here so every input path obeys it.
                try:
                    qr = self._qr_format.validate(raw)
                except InvalidScan as exc:
                    raise ProductionError(str(exc)) from exc
            if not self._qr_pattern.fullmatch(qr):
                raise ProductionError(f"Invalid QR data: {qr!r}")

            owner = self._qr_owner(qr, batch)
            rework_of = None
            supplier_duplicate = False
            if owner is not None and not any(slot.module_qr == qr for slot in batch.slots.values()) and self._qr_reuse is not None:
                # Same QR, new MAC: a module programmed again, or a second
                # module printed with a used label (SDK 8.0 repeated_qr).
                if self._qr_reuse.reprogramming(batch.session_id):
                    # Reprogramming session: the whole batch is programmed again.
                    decision = REPEATED_QR_REPROGRAMMED
                else:
                    decision = self._qr_reuse.reuse_decision(qr)
                if decision is None:
                    self._qr_reuse.hold_for_reused_qr(qr, owner, batch.batch_id)
                    self._last_error = f"Station on hold: QR {qr} is already bound at {owner}"
                    self._notify()
                    raise ProductionError(
                        f"STATION ON HOLD: QR {qr} is already bound at {owner}. "
                        "A Supervisor must check the module, choose User defect or Manufacturer defect "
                        "and clear the hold; then scan it again."
                    )
                if decision == REPEATED_QR_SUPPLIER_DUPLICATE:
                    supplier_duplicate = True
                else:
                    rework_of = owner
            elif owner is not None:
                raise ProductionError(f"Duplicate QR: {qr} is already bound at {owner}")

            expected_slot = batch.next_qr_slot
            if expected_slot is None:
                raise ProductionError("All module QRs have been scanned")

            # The box checks the QR when the finished tray is reported.
            server_status = "UNCONFIRMED"

            try:
                slot_number = batch.scan_module_qr(qr)
            except (DuplicateModuleQr, DomainError) as exc:
                raise ProductionError(str(exc)) from exc

            payload = {"rework_of": rework_of} if rework_of else {}
            events = [self._event(batch, EventType.MODULE_QR_BOUND, slot=slot_number, module_qr=qr, server_status=server_status, module_failed=batch.slots[slot_number].is_held, **payload)]
            if supplier_duplicate:
                # Manufacturer defect: a second module with a used label. It
                # is put on HOLD to be kept apart and reported as a supplier
                # duplicate; the QR stays the original module's.
                reason = f"Supplier duplicate QR {qr} (already bound at {owner}): set this module aside"
                batch.set_aside_module(slot_number, reason)
                events.append(self._event(batch, EventType.MODULE_SET_ASIDE, slot=slot_number, module_qr=qr, by="supervisor", repeated_qr=REPEATED_QR_SUPPLIER_DUPLICATE, previous=owner))
            bind = getattr(self._store, "bind_module_qr", None)
            if bind is not None:
                bind(batch, events, module_qr=qr, slot_number=slot_number, server_status=server_status, rework_of=rework_of, keep_registry=supplier_duplicate)
            else:
                self._store.save(batch, events)
            if rework_of and self._qr_reuse is not None:
                self._qr_reuse.reuse_bound(qr)
            self._last_error = (
                f"SLOT {slot_number}: QR {qr} is a supplier duplicate. The module is on HOLD - set it aside with the rejects."
                if supplier_duplicate else None
            )
            if batch.state is BatchState.QR_BOUND:
                self._timing.mark_done(batch.batch_id, timing.QR_SCAN, (slot.number for slot in batch.qr_scan_slots))

        self._notify()
        return slot_number

    def _temporary_stock_macs(self, batch: Batch, slots: tuple[int, ...]) -> tuple[AllocatedMac, ...]:
        """Per-slot temporary Stock MACs of a Stock + Pricol batch."""
        records = []
        for number in slots:
            record = AllocatedMac(
                allocation_id=TEMPORARY_ALLOCATION_ID,
                address=temporary_stock_mac(self._temporary_stock_mac_base, number),
                purpose=MacPurpose.STOCK_RF_TEST,
            )
            record.reserve(batch_id=batch.batch_id, slot_number=number)
            records.append(record)
        return tuple(records)

    def _qr_owner(self, qr: str, batch: Batch) -> str | None:
        lookup = getattr(self._store, "module_qr_owner", None)
        if lookup is not None:
            # A QR bound in this tray before a restart is not reused.
            # The scanned count places the earlier module "N modules back".
            scanned = sum(1 for slot in batch.slots.values() if slot.module_qr)
            return lookup(qr, ignore_batch=batch.batch_id, scanned_in_tray=scanned)
        return "another module" if self._store.module_qr_in_use(qr) else None

    def add_commit_listener(self, callback: Callable[[Batch], None]) -> None:
        """callback(batch) after a batch is committed and queued for upload."""
        self._commit_listeners.append(callback)

    def abort_batch(self, *, reason: str, actor_id: str | None = None, supervisor: AuthenticatedUser | None = None) -> None:
        """Supervisor disposition of a batch that cannot continue.

        With access control, supervisor must be an authenticated Supervisor.
        """
        if self._access is not None:
            if supervisor is None or not supervisor.is_supervisor:
                raise ProductionError("Supervisor authorization is required to abort a batch")
        if supervisor is not None:
            actor_id = supervisor.user_id

        with self._lock:
            batch = self._require_batch()
            if self._running:
                raise ProductionError("Stop the running step before aborting")
            if not reason.strip():
                raise ProductionError("An abort reason is required")

            try:
                batch.abort(reason)
            except DomainError as exc:
                raise ProductionError(str(exc)) from exc

            events = [self._event(batch, EventType.HOLD_PLACED, reason=reason.strip(), actor_id=actor_id, action="BATCH_ABORTED")]
            events.extend(self._disposition_events(batch))
            self._store.save(batch, events)
            self._last_error = None
            self._timing.aborted(batch.batch_id, reason.strip())

        self._notify()

    def restart_batch(self, *, actor_id: str | None = None, supervisor: AuthenticatedUser | None = None) -> None:
        """Send the tray back to its first step, keeping its MAC addresses.

        Allowed at any step until the tray is committed (QR scanning
        included, e.g. for a label that cannot be read): every loaded
        module is programmed and tested again with the same MACs, and
        every QR is scanned again. A tray on HOLD needs a Supervisor.
        """
        with self._lock:
            batch = self._require_batch()
            if self._running:
                raise ProductionError("Stop the running step before restarting the tray")
            if batch.state in _FINISHED_STATES:
                raise ProductionError("This tray is finished and cannot be restarted")
            if supervisor is not None:
                if not supervisor.is_supervisor:
                    raise ProductionError("Supervisor authorization is required")
                actor_id = supervisor.user_id
            elif self._access is not None:
                _session_id, operator_id = self._require_access()
                actor_id = actor_id or operator_id
                if batch.state is BatchState.HOLD:
                    raise ProductionError("The tray is on HOLD: a Supervisor must authorize the restart")

            ports = self._tray_ports
            loaded = tuple(batch.loaded_slot_numbers or batch.occupied_slot_numbers)
            stock_only = batch.programming_mode is ProgrammingMode.STOCK_ONLY
            # A slot without a Stock MAC (module not detected) gets a new
            # one first; if that fails, the tray is left as it was.
            missing = tuple(number for number in loaded if batch.slots[number].stock_mac_record is None)
            fresh: tuple[AllocatedMac, ...] = ()
            if stock_only and missing:
                try:
                    fresh = self._store.reserve_macs(batch, MacPurpose.STOCK_RF_TEST, missing)
                except Exception as exc:
                    raise ProductionError(
                        "Restart refused: no Stock MAC for slot(s) " + ", ".join(map(str, missing)) + f": {exc}"
                    ) from exc

            previous_state = batch.state
            try:
                kept = batch.restart()
            except DomainError as exc:
                raise ProductionError(str(exc)) from exc

            batch.begin_port_binding()
            for number in loaded:
                batch.bind_port(number, ports[number].port_identity)
            if stock_only:
                records = tuple(kept[number] for number in loaded if number in kept) + fresh
            else:
                records = self._temporary_stock_macs(batch, loaded)
            batch.accept_stock_reservations(records)

            self._ports = dict(ports)
            self._activity = {}
            self._last_error = None
            self._retry_counts.clear()
            events = [self._event(
                batch,
                EventType.BATCH_RESTARTED,
                actor_id=actor_id,
                attempt=batch.restart_count + 1,
                from_state=previous_state.value,
                stock_macs={str(record.slot_number): str(record.address) for record in records},
                pricol_macs={str(number): str(record.address) for number, record in batch.carried_pricol_macs.items()},
            )]
            restart = getattr(self._store, "restart", None)
            if restart is not None:
                restart(batch, events)
            else:
                self._store.save(batch, events)
            logger.info("Tray restarted | batch_id=%s from=%s attempt=%d", batch.batch_id, previous_state.value, batch.restart_count + 1)
            self._timing.restarted(batch.batch_id, batch.restart_count + 1)

        self._notify()

    def release_batch(self) -> None:
        """Prepare for the next batch once the current one is finished."""
        with self._lock:
            batch = self._require_batch()
            if batch.state not in _FINISHED_STATES:
                raise ProductionError("Only a completed or aborted batch can be released")
            self._batch = None
            self._ports = {}
            self._activity = {}
            self._last_error = None

        self._notify()

    def retry_slot(self, slot_number: int, cancellation_token: CancellationToken | None = None) -> None:
        """Repeat, on one failed slot only, the step it failed.

        Allowed only while the rest of the tray waits for the operator at
        the next step (Batch.retry_step) and nothing else is running, so it
        never runs beside another step. A pass brings the module level with
        the rest of the tray; a failure leaves it failed, and it may be
        retried again, any number of times, until the tray moves on.
        Blocking: call on a worker thread.
        """
        self._retry((slot_number,), cancellation_token)

    def retry_failed(self, cancellation_token: CancellationToken | None = None) -> tuple[int, ...]:
        """RETRY FAILED: repeat, together, the failed step of every slot that
        may be retried now (snapshot().retry_slots). Each slot repeats its
        own step; modules that passed are not touched. Same rules as
        retry_slot. Returns the slots retried. Blocking: call on a worker
        thread."""
        return self._retry(None, cancellation_token)

    def _retry(self, requested: tuple[int, ...] | None, token: CancellationToken | None) -> tuple[int, ...]:
        """requested None: every slot that may be retried now."""
        with self._lock:
            batch = self._require_batch()
            if self._running:
                raise ProductionError("Wait for the running step to finish before retrying")
            if self._access is not None:
                try:
                    self._require_access()
                except ProductionError as exc:
                    self._last_error = str(exc)
                    self._notify()
                    raise
            numbers = requested if requested is not None else tuple(sorted(batch.slots))
            plan: dict[int, tuple[RetryStep, int]] = {}
            for number in numbers:
                step = batch.retry_step(number)
                if step is None:
                    if requested is not None:
                        raise ProductionError(
                            f"Slot {number} cannot be retried now: a slot is retried only while "
                            "the other modules wait for the next step"
                        )
                    continue
                plan[number] = (step, 0)
            if not plan:
                raise ProductionError("No failed module can be retried now")
            for number, (step, _) in plan.items():
                self._retry_counts[(number, step)] += 1
                plan[number] = (step, self._retry_counts[(number, step)])
            self._running = True
            self._last_error = None

        self._notify()
        slots = tuple(plan)
        for number, (step, count) in plan.items():
            logger.info("Slot retry | batch_id=%s slot=%s step=%s retry=%d", batch.batch_id, number, step.value, count)

        # Every RF retry goes to the Golden Rig in ONE request (as the
        # tray's RF test does); one rig request per slot queued at the rig
        # lock and timed out ("Golden Rig is busy") with many slots.
        rf_slots = {number: count for number, (step, count) in plan.items() if step is RetryStep.STOCK_RF}
        jobs = tuple(number for number in plan if number not in rf_slots) + ((_RF_GROUP,) if rf_slots else ())

        def run(number: int) -> None:
            if number == _RF_GROUP:
                self._retry_rf(batch, rf_slots, token)
                return
            step, count = plan[number]
            self._run_slot_retry(batch, number, step, count, token)

        try:
            # One worker per slot, as in the automatic steps; MPCLI's own
            # limit (MPCLI_MAX_PARALLEL) paces the programming runs.
            with self._timing.tray_process(batch.batch_id, timing.RETRY, slots):
                self._parallel(jobs, run)
        except ProductionError as exc:
            self._fail(str(exc))
            raise
        except DomainError as exc:
            self._fail(str(exc))
            raise ProductionError(str(exc)) from exc
        except Exception as exc:
            logger.exception("Slot retry failed | batch_id=%s slots=%s", batch.batch_id, slots)
            self._fail(f"Unexpected error: {exc}")
            raise
        finally:
            with self._lock:
                self._running = False
                for number in slots:
                    self._activity.pop(number, None)
                try:
                    self._store.save(batch)
                except Exception:  # noqa: BLE001 - do not mask the original error
                    logger.exception("Could not persist batch state after slot retry")
            self._notify()
        return slots

    def _retry_event(self, batch: Batch, number: int, step: RetryStep, count: int) -> ManufacturingEvent:
        """STAGE_RETRY event of one slot (caller holds the lock)."""
        slot = batch.slots[number]
        previous = batch.not_detected_slots.get(number) or slot.hold_reason or (
            "functional test failed" if slot.state is DeviceState.FUNCTIONAL_TEST_FAILED else None
        )
        if step is RetryStep.PRICOL_APP and slot.functional.pricol_app_passed is False:
            previous = "PRICOLAPP failed"
        if step is RetryStep.PRICOL_DFU and slot.functional.pricol_dfu_passed is False:
            previous = "PRICOLDFU failed"
        return self._event(batch, EventType.STAGE_RETRY, slot=number, stage=_RETRY_STAGE[step], attempt=count, manual=True, message=previous)

    def _run_slot_retry(self, batch: Batch, number: int, step: RetryStep, count: int, token: CancellationToken | None) -> None:
        prefix = f"Retry {count}: "
        with self._lock:
            slot = batch.slots[number]
            retry_event = self._retry_event(batch, number, step, count)

        stock = step is RetryStep.STOCK
        with self._lock:
            events = [retry_event]
            record = None
            if stock and number in batch.not_detected_slots:
                # The slot left the tray (module not detected): it needs a
                # Stock MAC again and its port back.
                port = self._tray_ports.get(number)
                if port is None:
                    raise ProductionError(f"Slot {number} has no programming port")
                if batch.programming_mode is ProgrammingMode.STOCK_AND_PRICOL:
                    record = self._temporary_stock_macs(batch, (number,))[0]
                else:
                    record = self._reserve_one(batch, MacPurpose.STOCK_RF_TEST, number)
                self._ports[number] = port
            elif step is RetryStep.PRICOL and slot.pricol_mac_record is None:
                record = self._reserve_one(batch, MacPurpose.PRICOL_PRODUCTION, number)

            port = self._ports[number]
            batch.reopen_for_retry(number, step, port_identity=port.port_identity, record=record)
            slot = batch.slots[number]
            if record is not None:
                events.append(self._event(
                    batch,
                    EventType.STOCK_MAC_RESERVED if stock else EventType.PRICOL_MAC_RESERVED,
                    slot=number, mac=str(record.address), allocation_id=record.allocation_id,
                ))
            if stock:
                events.append(self._event(batch, EventType.STOCK_PROGRAMMING_STARTED, slot=number, mac=str(slot.stock_mac)))
            elif step is RetryStep.PRICOL:
                events.append(self._event(batch, EventType.PRICOL_PROGRAMMING_STARTED, slot=number, mac=str(slot.pricol_mac)))
            self._store.save(batch, events)

        self._notify()

        done = False
        try:
            if step in (RetryStep.PRICOL_APP, RetryStep.PRICOL_DFU):
                dfu = step is RetryStep.PRICOL_DFU
                passed, reason, evidence = self._functional_once(batch, number, port.com_port, dfu=dfu, token=token, prefix=prefix + "Reset this module now - ", retry=count)
                with self._lock:
                    self._record_functional(batch, number, port.com_port, dfu=dfu, passed=passed, reason=reason, evidence=evidence, retry=True)
                done = True
                return

            purpose = MacPurpose.STOCK_RF_TEST if stock else MacPurpose.PRICOL_PRODUCTION
            target = self._target(batch, number, purpose)
            succeeded, not_detected, detail = self._program_once(number, target, stock=stock, token=token, prefix=prefix, retry=count)
            with self._lock:
                self._record_programming(batch, number, target, stock=stock, succeeded=succeeded, not_detected=not_detected, detail=detail, retry=True)
            if not succeeded:
                done = True
                return
            self._notify()

            reported, reason = self._readback_once(number, target, stock=stock, token=token, prefix=prefix, retry=count)
            with self._lock:
                self._record_readback(batch, number, target, stock=stock, reported=reported, reason=reason, retry=True)
            done = True
        finally:
            if not done:
                self._abandon_retry(batch, number)

    def _retry_rf(self, batch: Batch, counts: Mapping[int, int], token: CancellationToken | None) -> None:
        """Golden Rig RF test of every slot being retried, in ONE rig
        request (counts: slot -> retry number). With Pricol to follow,
        each slot's Pricol MAC is secured first, so a pass always joins
        the Pricol step. Every slot keeps its earlier result until the rig
        has given a valid new one: a rig that cannot test leaves them as
        they were, ready to retry."""
        numbers = tuple(sorted(counts))
        with self._lock:
            needed = tuple(
                number for number in numbers
                if batch.requires_pricol and number not in batch.carried_pricol_macs
            )
            reserved = self._reserve(batch, MacPurpose.PRICOL_PRODUCTION, needed) if needed else ()
            pricol_records = {record.slot_number: record for record in reserved}
            targets = tuple(GoldenRigTarget(slot_number=number, expected_mac=batch.slots[number].stock_mac) for number in numbers)
            for number in numbers:
                self._activity[number] = SlotActivity(f"Retry {counts[number]}: Golden Rig RF test")
            self._store.save(batch, [self._retry_event(batch, number, RetryStep.STOCK_RF, counts[number]) for number in numbers])

        self._notify()
        together = len(numbers) > 1
        label = ", ".join(map(str, numbers))

        started = self._timing.now()
        try:
            report = self._run_rf(batch, targets, token, purpose=f"RF retry of slot{'s' if together else ''} {label}")
            with self._lock:
                results = self._rf_processor.validate_retries(batch, report, numbers)
        except Exception as exc:
            took = self._timing.now() - started
            for number in numbers:
                self._timing.slot(batch.batch_id, timing.RF_TEST, number, took, "RIG ERROR", retry=counts[number])
            logger.exception("Golden Rig RF retry could not run | batch_id=%s slots=%s", batch.batch_id, list(numbers))
            with self._lock:
                for record in pricol_records.values():
                    batch.release_retry_mac(record)
                self._store.save(batch)
            raise ProductionError(
                f"Golden Rig RF test of slot{'s' if together else ''} {label} could not run: {exc}. "
                "Check the rig, then press RETRY FAILED again."
            ) from exc

        with self._lock:
            took = self._timing.now() - started
            events: list[ManufacturingEvent] = []
            for number in numbers:
                result = results[number]
                slot = batch.reopen_for_retry(number, RetryStep.STOCK_RF)
                slot.record_golden_rf_evidence(result)
                # Read before the Pricol MAC is assigned: that moves the
                # slot on from STOCK_RF_CONFIRMED.
                passed = slot.state is DeviceState.STOCK_RF_CONFIRMED
                events.extend(self._rf_events(batch, report, result, attempt=counts[number] + 1, manual_retry=True))
                pricol_record = pricol_records.get(number)
                if passed and batch.requires_pricol:
                    carried = batch.carried_pricol_macs.get(number)
                    record = carried or pricol_record
                    assert record is not None
                    batch.assign_retry_pricol_mac(number, record)
                    events.append(self._event(batch, EventType.PRICOL_MAC_RESERVED, slot=number, mac=str(record.address), allocation_id=record.allocation_id, reused=carried is not None))
                elif pricol_record is not None:
                    batch.release_retry_mac(pricol_record)
                outcome = ("PASS" if passed else "FAIL") + (" (tested together)" if together else "")
                self._timing.slot(batch.batch_id, timing.RF_TEST, number, took, outcome, retry=counts[number])
            self._store.save(batch, events)

    def _reserve(self, batch: Batch, purpose: MacPurpose, numbers: tuple[int, ...]) -> tuple[AllocatedMac, ...]:
        """Reserve one MAC per slot (caller holds the lock).

        A reserved address may be one this batch released earlier (a
        retry that did not need it). That released copy is dropped from
        the batch at once: saved later it would write the address back to
        AVAILABLE while a slot holds it, and the next reservation could
        hand the same MAC to a second slot."""
        try:
            records = self._store.reserve_macs(batch, purpose, numbers)
        except Exception as exc:
            kind = "Stock" if purpose is MacPurpose.STOCK_RF_TEST else "Pricol"
            slots = ", ".join(map(str, numbers))
            raise ProductionError(f"No {kind} MAC for slot(s) {slots}: {exc}. Check the MAC blocks (Station status), then retry.") from exc
        for record in records:
            batch.forget_released(record)
        return records

    def _reserve_one(self, batch: Batch, purpose: MacPurpose, number: int) -> AllocatedMac:
        (record,) = self._reserve(batch, purpose, (number,))
        return record

    def _abandon_retry(self, batch: Batch, number: int, reason: str | None = None) -> None:
        """A retry stopped before its result: the module goes back on HOLD."""
        with self._lock:
            slot = batch.slots[number]
            if number in batch.occupied_slot_numbers and not slot.is_held:
                slot.place_on_hold(reason or "Retry did not finish; the outcome is uncertain")
                self._store.save(batch, [self._event(batch, EventType.HOLD_PLACED, slot=number, reason=slot.hold_reason)])

    # ------------------------------------------------------------------
    # Dispatch
    # ------------------------------------------------------------------

    def _advance(self, batch: Batch, token: CancellationToken | None) -> None:
        state = batch.state

        if state in {BatchState.HOLD, BatchState.ABORTED}:
            raise ProductionError(batch.hold_reason or "Batch requires supervisor review")

        if state in _FINISHED_STATES:
            raise ProductionError("Batch is complete; load the next batch")

        if state not in _OPERATOR_STATES and state not in {
            BatchState.STOCK_PROGRAMMING,
            BatchState.STOCK_PROGRAMMED,
            BatchState.STOCK_RF_TESTING,
            BatchState.STOCK_RF_CONFIRMED,
            BatchState.PRICOL_PROGRAMMING,
            BatchState.PRICOL_PROGRAMMED,
            BatchState.FUNCTIONAL_TEST_COMPLETE,
        }:
            raise ProductionError(f"No operator action is valid in state {state.value}")

        # Operator confirmation for the current step.
        with self._lock:
            confirm = {
                BatchState.STOCK_MACS_RESERVED: batch.request_stock_program_mode,
            }.get(state)

            if confirm is not None:
                confirm()
                self._store.save(batch)
                return

            if state is BatchState.AWAITING_STOCK_PROGRAM_MODE:
                # Persist PROGRAMMING before any MPCLI process starts.
                batch.confirm_stock_program_mode()
                self._timing.programming_started(batch.batch_id, batch.occupied_slot_numbers, chip_erase=self._chip_erase)
                self._store.save(batch, [
                    self._event(batch, EventType.STOCK_PROGRAMMING_STARTED, slot=number, mac=str(batch.slots[number].stock_mac))
                    for number in batch.occupied_slot_numbers
                    if batch.slots[number].state is DeviceState.STOCK_PROGRAMMING
                ])

            elif state in (BatchState.STOCK_READBACK_VERIFIED, BatchState.AWAITING_STOCK_RF_MODE):
                # RUN RF TEST: the operator has reset the modules from boot
                # (download) mode into application mode. The RF test never
                # starts without this press.
                if state is BatchState.STOCK_READBACK_VERIFIED:
                    batch.request_stock_rf_mode()
                batch.begin_stock_rf_test()
                self._store.save(batch)

            elif state in (BatchState.PRICOL_MACS_RESERVED, BatchState.AWAITING_PRICOL_PROGRAM_MODE):
                # PROGRAM PRICOL FIRMWARE: the operator has switched the
                # modules back to boot mode and reset them.
                if state is BatchState.PRICOL_MACS_RESERVED:
                    batch.request_pricol_program_mode()
                batch.confirm_pricol_program_mode()
                self._store.save(batch, [
                    self._event(batch, EventType.PRICOL_PROGRAMMING_STARTED, slot=number, mac=str(batch.slots[number].pricol_mac))
                    for number in batch.occupied_slot_numbers
                    if batch.slots[number].state is DeviceState.PRICOL_PROGRAMMING
                ])

            elif state in (
                BatchState.PRICOL_READBACK_VERIFIED,
                BatchState.AWAITING_FUNCTIONAL_TEST_MODE,
                BatchState.AWAITING_PRICOLAPP_RESET,
            ):
                # RUN APP TEST: the operator has switched the modules to
                # application mode and power-cycled them.
                if state is BatchState.PRICOL_READBACK_VERIFIED:
                    batch.request_functional_test_mode()
                    state = BatchState.AWAITING_FUNCTIONAL_TEST_MODE
                if state is BatchState.AWAITING_FUNCTIONAL_TEST_MODE:
                    batch.confirm_functional_test_mode()
                batch.confirm_pricol_app_reset()
                self._store.save(batch)

            elif state is BatchState.AWAITING_PRICOLDFU_RESET:
                batch.confirm_pricol_dfu_reset()
                self._store.save(batch)

            elif state is BatchState.QR_BOUND:
                self._finalise(batch)
                return

        self._notify()
        self._run_automatic(batch, token)

    def _run_automatic(self, batch: Batch, token: CancellationToken | None) -> None:
        """Run automatic stages until the batch needs the operator."""
        while True:
            state = batch.state

            if state is BatchState.STOCK_PROGRAMMING:
                self._program_stage(batch, MacPurpose.STOCK_RF_TEST, token)
            elif state is BatchState.STOCK_PROGRAMMED:
                self._readback_stage(batch, MacPurpose.STOCK_RF_TEST, token)
            elif state is BatchState.STOCK_RF_TESTING:
                self._rf_stage(batch, token)
            elif state is BatchState.STOCK_RF_CONFIRMED:
                self._after_rf(batch)
            elif state is BatchState.PRICOL_PROGRAMMING:
                self._program_stage(batch, MacPurpose.PRICOL_PRODUCTION, token)
            elif state is BatchState.PRICOL_PROGRAMMED:
                self._readback_stage(batch, MacPurpose.PRICOL_PRODUCTION, token)
            elif state is BatchState.PRICOLAPP_TESTING:
                self._functional_stage(batch, dfu=False, token=token)
            elif state is BatchState.PRICOLDFU_TESTING:
                self._functional_stage(batch, dfu=True, token=token)
            elif state is BatchState.FUNCTIONAL_TEST_COMPLETE:
                with self._lock:
                    batch.begin_qr_scanning()
                    self._store.save(batch, [self._event(batch, EventType.QR_SCANNING_STARTED, slots=[slot.number for slot in batch.qr_scan_slots])])
            else:
                return

            if batch.state is BatchState.QR_SCANNING and state not in (BatchState.STOCK_RF_CONFIRMED, BatchState.FUNCTIONAL_TEST_COMPLETE):
                # Every module failed at this stage: straight to QR scanning.
                with self._lock:
                    self._store.save(batch, [self._event(batch, EventType.QR_SCANNING_STARTED, slots=[slot.number for slot in batch.qr_scan_slots], all_modules_failed=True)])

            if batch.state is BatchState.QR_SCANNING:
                self._timing.mark(batch.batch_id, timing.QR_SCAN)

            self._notify()

            if token is not None and token.is_cancelled:
                return

    # ------------------------------------------------------------------
    # Stages
    # ------------------------------------------------------------------

    def _program_stage(self, batch: Batch, purpose: MacPurpose, token: CancellationToken | None) -> None:
        stock = purpose is MacPurpose.STOCK_RF_TEST
        busy_state = DeviceState.STOCK_PROGRAMMING if stock else DeviceState.PRICOL_PROGRAMMING

        with self._lock:
            slots = tuple(slot.number for slot in batch.occupied_slots if slot.state is busy_state)
            targets = {number: self._target(batch, number, purpose) for number in slots}

        def run(number: int) -> None:
            target = targets[number]
            succeeded, not_detected, detail = self._program_once(number, target, stock=stock, token=token)
            with self._lock:
                self._record_programming(batch, number, target, stock=stock, succeeded=succeeded, not_detected=not_detected, detail=detail, retry=False)
                self._activity.pop(number, None)
            self._notify()

        with self._timing.tray_process(batch.batch_id, timing.STOCK_PROGRAM if stock else timing.PRICOL_PROGRAM, slots):
            self._parallel(slots, run)

    def _readback_stage(self, batch: Batch, purpose: MacPurpose, token: CancellationToken | None) -> None:
        stock = purpose is MacPurpose.STOCK_RF_TEST

        with self._lock:
            slots = batch.stock_readback_targets if stock else batch.pricol_readback_targets
            targets = {number: self._target(batch, number, purpose) for number in slots}

        def run(number: int) -> None:
            target = targets[number]
            reported, reason = self._readback_once(number, target, stock=stock, token=token)
            with self._lock:
                self._record_readback(batch, number, target, stock=stock, reported=reported, reason=reason, retry=False)
                self._activity.pop(number, None)
            self._notify()

        with self._timing.tray_process(batch.batch_id, timing.STOCK_READBACK if stock else timing.PRICOL_READBACK, slots):
            self._parallel(slots, run)

    def _program_once(self, number: int, target: ProgrammingTarget, *, stock: bool, token: CancellationToken | None, prefix: str = "", retry: int = 0) -> tuple[bool, bool, dict[str, Any]]:
        """One MPCLI programming run: (succeeded, module_not_detected, detail)."""
        programmer = self._programmer
        assert programmer is not None

        def on_phase(phase: str) -> None:
            if phase == PHASE_ERASING:
                self._set_activity(number, prefix + "Erasing chip", None)
            elif phase == PHASE_SESSION_ERASE:
                self._set_activity(number, prefix + "Erasing chip + programming firmware", None)
            elif phase == PHASE_FLASHING:
                self._set_activity(number, prefix + "Programming firmware", None)
            elif phase == PHASE_WRITING_MAC:
                self._set_activity(number, prefix + "Writing MAC", None)

        self._set_activity(number, prefix + "Programming firmware", None)
        started = self._timing.now()
        outcome = "ERROR"
        try:
            program = programmer.program_stock if stock else programmer.program_pricol
            result = program(target, cancellation_token=token, on_phase=on_phase)
            programming = result.programming
            outcome = "PASS" if programming.succeeded else ("NOT DETECTED" if programming.module_not_detected else "FAIL")
            if not programming.succeeded:
                _log_programming_failure(number, "Stock" if stock else "Pricol", outcome, programming, retry)
            return programming.succeeded, programming.module_not_detected, {
                "outcome": programming.outcome.value,
                "message": programming.message,
                "exit_code": programming.process.return_code,
                "process_outcome": programming.process.outcome.value,
                "duration_seconds": round(programming.process.duration_seconds, 3),
            }
        except Exception as exc:  # noqa: BLE001 - per-slot isolation
            logger.exception("Programming raised | slot=%s", number)
            return False, False, {"outcome": "UNCERTAIN", "message": f"{type(exc).__name__}: {exc}"}
        finally:
            self._timing.slot(target.batch_id, timing.STOCK_PROGRAM if stock else timing.PRICOL_PROGRAM, number, self._timing.now() - started, outcome, retry=retry)

    def _record_programming(self, batch: Batch, number: int, target: ProgrammingTarget, *, stock: bool, succeeded: bool, not_detected: bool, detail: dict[str, Any], retry: bool) -> None:
        """Apply one programming outcome (caller holds the lock).

        retry: a single slot repeated by the operator; the tray's state is
        left as it is."""
        slot = batch.slots[number]
        if not_detected:
            # Nothing was written: release the MAC. A Stock slot leaves
            # the batch (no tests, no QR).
            if stock and retry:
                batch.record_retry_stock_not_detected(number, reason=detail["message"])
            elif stock:
                batch.record_stock_module_not_detected(number, reason=detail["message"])
            elif retry:
                batch.record_retry_pricol_not_detected(number, reason=detail["message"])
            else:
                batch.record_pricol_module_not_detected(number, reason=detail["message"])
            self._store.save(batch, [self._event(
                batch, EventType.MODULE_NOT_DETECTED, slot=number, released_mac=str(target.mac),
                stage="STOCK" if stock else "PRICOL", **detail,
            )])
            if stock:
                self._ports.pop(number, None)
            return

        reason = None if succeeded else detail.get("message")
        if retry:
            if stock:
                slot.complete_stock_programming(succeeded, reason)
            else:
                slot.complete_pricol_programming(succeeded, reason)
        elif stock:
            batch.record_stock_programming(number, succeeded=succeeded, reason=reason)
        else:
            batch.record_pricol_programming(number, succeeded=succeeded, reason=reason)

        event_type = (
            (EventType.STOCK_PROGRAMMED if succeeded else EventType.STOCK_PROGRAMMING_UNCERTAIN)
            if stock
            else (EventType.PRICOL_PROGRAMMED if succeeded else EventType.PRICOL_PROGRAMMING_UNCERTAIN)
        )
        self._store.save(batch, [self._event(batch, event_type, slot=number, mac=str(target.mac), **detail)])

    def _readback_once(self, number: int, target: ProgrammingTarget, *, stock: bool, token: CancellationToken | None, prefix: str = "", retry: int = 0) -> tuple[Any, str | None]:
        """One MPCLI MAC readback: (reported MAC or None, failure reason)."""
        programmer = self._programmer
        assert programmer is not None
        self._set_activity(number, prefix + "Verifying MAC readback", None)
        started = self._timing.now()
        outcome = "ERROR"
        try:
            verify = programmer.verify_stock_mac if stock else programmer.verify_pricol_mac
            result = verify(target, cancellation_token=token)
            if result.verification.outcome is IdentityOutcome.NOT_VERIFIED or result.readback.mac is None:
                outcome = "FAIL"
                return None, result.verification.message or result.readback.message
            outcome = "PASS" if _same_mac(result.readback.mac, target.mac) else "MAC MISMATCH"
            return result.readback.mac, None
        except Exception as exc:  # noqa: BLE001 - per-slot isolation
            logger.exception("Readback raised | slot=%s", number)
            return None, f"{type(exc).__name__}: {exc}"
        finally:
            self._timing.slot(target.batch_id, timing.STOCK_READBACK if stock else timing.PRICOL_READBACK, number, self._timing.now() - started, outcome, retry=retry)

    def _record_readback(self, batch: Batch, number: int, target: ProgrammingTarget, *, stock: bool, reported: Any, reason: str | None, retry: bool) -> None:
        """Apply one readback outcome (caller holds the lock)."""
        slot = batch.slots[number]
        if reported is not None:
            try:
                if retry:
                    (slot.verify_stock_readback if stock else slot.verify_pricol_readback)(str(reported))
                elif stock:
                    batch.record_stock_readback(number, str(reported))
                else:
                    batch.record_pricol_readback(number, str(reported))
                event = self._event(
                    batch,
                    EventType.STOCK_MAC_READBACK_CONFIRMED if stock else EventType.PRICOL_MAC_READBACK_CONFIRMED,
                    slot=number,
                    expected_mac=str(target.mac),
                    reported_mac=str(reported),
                )
            except VerificationMismatch as exc:
                event = self._event(batch, EventType.HOLD_PLACED, slot=number, reason=str(exc), expected_mac=str(target.mac), reported_mac=str(reported))
        else:
            reason = reason or "readback failed"
            if retry:
                slot.place_on_hold(f"{'Stock' if stock else 'Pricol'} MAC readback not verified: {reason}")
            elif stock:
                batch.record_stock_readback_unverified(number, reason=reason)
            else:
                batch.record_pricol_readback_unverified(number, reason=reason)
            event = self._event(batch, EventType.HOLD_PLACED, slot=number, reason=slot.hold_reason, expected_mac=str(target.mac))

        self._store.save(batch, [event])

    def _rf_stage(self, batch: Batch, token: CancellationToken | None) -> None:
        with self._lock:
            targets = self._rf_eligibility.build_targets(batch)
            for target in targets:
                self._activity[target.slot_number] = SlotActivity("Golden Rig RF test")

        self._notify()

        slots = tuple(target.slot_number for target in targets)
        started = self._timing.now()
        try:
            with self._timing.tray_process(batch.batch_id, timing.RF_TEST, slots):
                report = self._run_rf(batch, targets, token, purpose="tray RF test")
        except Exception as exc:
            # The batch stays in STOCK_RF_TESTING with no slot changed,
            # so the operator may retry once the rig is restored.
            logger.exception("Golden Rig RF test failed | batch_id=%s", batch.batch_id)
            raise ProductionError(
                f"Golden Rig RF test could not run: {exc}. "
                "Supervisor intervention required; press RETRY once the rig is available."
            ) from exc

        with self._lock:
            self._rf_processor.apply(batch, report)
            events = []
            for result in report.response.results:
                events.extend(self._rf_events(batch, report, result))
            self._store.save(batch, events)
            self._activity = {}
            # The rig tests the tray in one exchange: each slot's time is the tray's.
            took = self._timing.now() - started
            for number in slots:
                passed = batch.slots[number].state is DeviceState.STOCK_RF_CONFIRMED
                self._timing.slot(batch.batch_id, timing.RF_TEST, number, took, ("PASS" if passed else "FAIL") + " (tested together)")

    def _run_rf(self, batch: Batch, targets: tuple[GoldenRigTarget, ...], token: CancellationToken | None, *, purpose: str) -> GoldenRigTestReport:
        """The only path to the Golden Rig: one request at a time, holding
        the station's rig lock for the whole exchange, so an RF retry never
        meets the tray's RF test (or a supervisor check) at the rig."""
        with golden_rig_exchange(purpose):
            logger.info("Golden Rig request | batch_id=%s %s slots=%s", batch.batch_id, purpose, [target.slot_number for target in targets])
            return self._rf_tester.run_test(
                batch_id=batch.batch_id,
                station_id=batch.station_id,
                jig_id=batch.jig_id,
                targets=targets,
                cancel_event=token.event if token is not None else None,
            )

    def _rf_events(self, batch: Batch, report: GoldenRigTestReport, result, **extra: Any) -> list[ManufacturingEvent]:
        events = [self._event(
            batch,
            EventType.STOCK_RF_RESULT,
            slot=result.slot_number,
            request_id=report.request.request_id,
            rig_id=report.response.rig_id,
            outcome=result.outcome.value,
            expected_mac=str(result.expected_mac),
            reported_mac=str(result.reported_mac) if result.reported_mac else None,
            connected=result.connected,
            disconnected=result.disconnected,
            error_code=result.error_code,
            detail=result.detail,
            **extra,
        )]
        if batch.slots[result.slot_number].state is DeviceState.STOCK_RF_CONFIRMED:
            events.append(self._event(batch, EventType.STOCK_RF_CONFIRMED, slot=result.slot_number, mac=str(result.expected_mac)))
        return events

    def _after_rf(self, batch: Batch) -> None:
        with self._lock:
            if not batch.requires_pricol:
                batch.begin_qr_scanning()
                self._store.save(batch, [self._event(batch, EventType.QR_SCANNING_STARTED, slots=[slot.number for slot in batch.qr_scan_slots])])
                return

            eligible = tuple(slot.number for slot in batch.pricol_eligible_slots)
            # A restarted tray programs each slot's earlier Pricol MAC again.
            carried = tuple(batch.carried_pricol_macs[number] for number in eligible if number in batch.carried_pricol_macs)
            needed = tuple(number for number in eligible if number not in batch.carried_pricol_macs)
            records: tuple[AllocatedMac, ...] = ()
            if needed:
                try:
                    records = self._store.reserve_macs(batch, MacPurpose.PRICOL_PRODUCTION, needed)
                except Exception as exc:
                    raise ProductionError(
                        f"Pricol MAC reservation failed: {exc}. Wait until the box has issued a Pricol block (Station status), then press RETRY."
                    ) from exc
                for record in records:
                    batch.forget_released(record)

            try:
                batch.accept_pricol_reservations(carried + records)
            except Exception:
                # Hand the new reservations back: left RESERVED for this
                # batch, every later RETRY would fail on the database's
                # one-MAC-per-slot rule.
                for record in records:
                    batch.release_retry_mac(record)
                self._store.save(batch)
                raise
            self._store.save(batch, [
                self._event(batch, EventType.PRICOL_MAC_RESERVED, slot=record.slot_number, mac=str(record.address), allocation_id=record.allocation_id, reused=record in carried)
                for record in carried + records
            ])

    def _functional_stage(self, batch: Batch, *, dfu: bool, token: CancellationToken | None) -> None:
        with self._lock:
            slots = batch.functional_dfu_targets if dfu else batch.functional_app_targets
            ports = {number: self._ports[number].com_port for number in slots}

        def run(number: int) -> None:
            passed, reason, evidence = self._functional_once(batch, number, ports[number], dfu=dfu, token=token)
            with self._lock:
                self._record_functional(batch, number, ports[number], dfu=dfu, passed=passed, reason=reason, evidence=evidence, retry=False)
                self._activity.pop(number, None)
            self._notify()

        with self._timing.tray_process(batch.batch_id, timing.DFU_TEST if dfu else timing.APP_TEST, slots):
            self._parallel(slots, run)

    def _functional_once(self, batch: Batch, number: int, com_port: str, *, dfu: bool, token: CancellationToken | None, prefix: str = "", retry: int = 0) -> tuple[bool | None, str | None, dict[str, Any]]:
        """One PRICOLAPP/PRICOLDFU test: (passed or None, reason, evidence)."""
        self._set_activity(number, prefix + ("DFU test" if dfu else "Application test"), None)
        started = self._timing.now()
        outcome = "ERROR"
        try:
            test = self._functional.run_dfu_test if dfu else self._functional.run_app_test
            result = test(slot_number=number, com_port=com_port, cancellation_token=token)
            passed = result.passed if isinstance(result, FunctionalTestOutcome) else result
            outcome = "UNVERIFIED" if passed is None else ("PASS" if passed else "FAIL")
            if isinstance(result, FunctionalTestOutcome):
                return result.passed, None if result.passed else result.detail, {
                    "command": result.command,
                    "expected": result.expected,
                    "response": result.response,
                    "detail": result.detail,
                    "start_message": getattr(result, "start_message", ""),
                    "duration_seconds": result.duration_seconds,
                }
            return result, None if result is not None else "no trustworthy test result", {}
        except Exception as exc:  # noqa: BLE001 - per-slot isolation
            logger.exception("Functional test raised | slot=%s", number)
            return None, f"{type(exc).__name__}: {exc}", {}
        finally:
            self._timing.slot(batch.batch_id, timing.DFU_TEST if dfu else timing.APP_TEST, number, self._timing.now() - started, outcome, retry=retry)

    def _record_functional(self, batch: Batch, number: int, com_port: str, *, dfu: bool, passed: bool | None, reason: str | None, evidence: dict[str, Any], retry: bool) -> None:
        """Apply one functional test outcome (caller holds the lock)."""
        slot = batch.slots[number]
        if passed is None:
            text = reason or "unverified"
            if retry:
                slot.place_on_hold(f"{'PRICOLDFU' if dfu else 'PRICOLAPP'} outcome unverified: {text}")
            elif dfu:
                batch.record_pricol_dfu_unverified(number, reason=text)
            else:
                batch.record_pricol_app_unverified(number, reason=text)
        elif retry:
            (slot.record_pricol_dfu if dfu else slot.record_pricol_app)(passed)
        elif dfu:
            batch.record_pricol_dfu(number, passed)
        else:
            batch.record_pricol_app(number, passed)

        self._store.save(batch, [self._event(
            batch,
            EventType.PRICOLDFU_RESULT if dfu else EventType.PRICOLAPP_RESULT,
            slot=number,
            passed=passed,
            reason=reason,
            com_port=com_port,
            **evidence,
        )])

    def _finalise(self, batch: Batch) -> None:
        """Final validation, commit, and queue for server upload."""
        if not batch.can_commit:
            raise ProductionError(
                "Final validation failed: a slot is missing a mandatory "
                "programming, verification or QR record"
            )

        # Batch Codes before the commit: if they cannot be given, the tray
        # stays uncommitted and the operator may retry.
        codes, code_state, completed = self._allocate_batch_codes(batch)

        batch.commit()
        events = list(self._disposition_events(batch))
        committed: dict[str, Any] = {"dispositions": {str(number): value.value for number, value in batch.dispositions.items()}}
        if code_state is not None:
            committed["batch_codes"] = {str(number): code for number, code in codes.items()}
            committed["batch_code_after"] = {"code": code_state.code, "passed": code_state.passed, "threshold": code_state.threshold}
            if completed:
                committed["batch_codes_completed"] = list(completed)
        events.append(self._event(batch, EventType.BATCH_COMMITTED, **committed))
        batch.queue_upload()
        events.append(self._event(batch, EventType.UPLOAD_QUEUED))
        notes = getattr(self._store, "rework_notes", None)
        rework = notes(batch.batch_id) if notes is not None else {}
        repeated = self._repeated_qr_flags(batch, rework)
        record = build_batch_record(batch, batch_codes=codes, notes=rework or None, repeated_qr=repeated)
        if code_state is None:
            self._store.save_and_enqueue(batch, events, record)
        else:
            self._store.save_and_enqueue(batch, events, record, batch_code_state=code_state)
        logger.info("Batch committed and queued | batch_id=%s batch_codes=%s", batch.batch_id, sorted(set(codes.values())) or "-")
        self._timing.completed(batch.batch_id, {
            number: value.value for number, value in batch.dispositions.items() if value is not SlotDisposition.EMPTY
        })
        duplicates = [batch.slots[number].module_qr for number, flag in repeated.items() if flag == REPEATED_QR_SUPPLIER_DUPLICATE]
        if duplicates and self._qr_reuse is not None:
            self._qr_reuse.reuse_committed(duplicates)
        if self._batch_codes is not None:
            self._batch_codes.notify()
            if completed:
                logger.info("Batch Code(s) completed | batch_id=%s codes=%s", batch.batch_id, list(completed))
                self._batch_codes.codes_completed(batch.session_id, completed)
        for callback in tuple(self._commit_listeners):
            try:
                callback(batch)
            except Exception:  # noqa: BLE001 - upload problems never fail production
                logger.exception("Commit listener failed")

    def _repeated_qr_flags(self, batch: Batch, rework: Mapping[int, str]) -> dict[int, str]:
        """slot -> SDK 8.0 repeated_qr of each module of a tray about to be
        committed: every module in a reprogramming session; otherwise a
        module whose repeated QR the Supervisor judged a user defect
        (re-programmed) or a manufacturer defect (supplier duplicate)."""
        if self._qr_reuse is None:
            return {}
        modules = {slot.number: slot.module_qr for slot in batch.ordered_slots if slot.module_qr}
        if self._qr_reuse.reprogramming(batch.session_id):
            return {number: REPEATED_QR_REPROGRAMMED for number in modules}
        flags = {number: REPEATED_QR_REPROGRAMMED for number in rework if number in modules}
        for number, qr in modules.items():
            if number not in flags and self._qr_reuse.reuse_decision(qr) == REPEATED_QR_SUPPLIER_DUPLICATE:
                flags[number] = REPEATED_QR_SUPPLIER_DUPLICATE
        return flags

    def _allocate_batch_codes(self, batch: Batch) -> tuple[dict[int, str], BatchCodeState | None, tuple[str, ...]]:
        """Batch Code of every module of a tray about to be committed,
        the state after the tray, and the codes the tray filled up.

        Only PASS counts toward the threshold; a tray reaches this point
        only when its whole cycle is finished, so aborted trays and the
        earlier attempts of a restarted tray are never counted."""
        if self._batch_codes is None:
            return {}, None, ()
        slots = tuple(number for number, value in batch.dispositions.items() if value is not SlotDisposition.EMPTY)
        passed = tuple(batch.disposition_for(number) is SlotDisposition.PASS for number in slots)
        try:
            codes, state = self._batch_codes.allocate(batch.session_id, passed)
        except BatchCodeError as exc:
            raise ProductionError(f"Batch Code: {exc}") from exc
        return dict(zip(slots, codes)), state, completed_codes(codes, passed, state)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _parallel(self, slots: tuple[int, ...], run: Callable[[int], None]) -> None:
        """One worker per eligible slot; a failing slot never stops others."""
        if not slots:
            return

        errors: list[BaseException] = []
        with ThreadPoolExecutor(max_workers=len(slots), thread_name_prefix="slot") as pool:
            futures = [pool.submit(run, number) for number in slots]
            for future in futures:
                exc = future.exception()
                if exc is not None:
                    errors.append(exc)

        if errors:
            # A domain/persistence error after the external call is a
            # controller defect, not a DUT failure. Surface it.
            raise errors[0]

    def _target(self, batch: Batch, number: int, purpose: MacPurpose) -> ProgrammingTarget:
        slot = batch.slots[number]
        mac = slot.stock_mac if purpose is MacPurpose.STOCK_RF_TEST else slot.pricol_mac
        assert mac is not None
        return ProgrammingTarget(
            batch_id=batch.batch_id,
            slot_number=number,
            com_port=self._ports[number].com_port,
            mac=mac,
            purpose=purpose,
        )

    def _set_activity(self, number: int, text: str, progress: int | None) -> None:
        with self._lock:
            self._activity[number] = SlotActivity(text, progress)
        self._notify()

    def _fail(self, message: str) -> None:
        with self._lock:
            self._last_error = message
        logger.warning("Production step refused/failed: %s", message)

    def _require_access(self) -> tuple[str, str]:
        assert self._access is not None
        try:
            return self._access.require_production_access()
        except AccessError as exc:
            raise ProductionError(str(exc)) from exc

    def _require_batch(self) -> Batch:
        if self._batch is None:
            raise ProductionError("No active batch")
        return self._batch

    def _notify(self) -> None:
        for callback in tuple(self._listeners):
            try:
                callback()
            except Exception:  # noqa: BLE001 - a listener must not break production
                logger.exception("Production listener failed")

    def _event(self, batch: Batch, event_type: EventType, *, slot: int | None = None, **payload: Any) -> ManufacturingEvent:
        module_qr = batch.slots[slot].module_qr if slot is not None else None
        return ManufacturingEvent(
            event_type=event_type,
            batch_id=batch.batch_id,
            station_id=batch.station_id,
            jig_id=batch.jig_id,
            slot_number=slot,
            module_qr=module_qr,
            payload=payload,
        )

    def _disposition_events(self, batch: Batch) -> list[ManufacturingEvent]:
        return [
            self._event(batch, EventType.SLOT_DISPOSITION, slot=number, disposition=disposition.value, hold_reason=batch.slots[number].hold_reason)
            for number, disposition in batch.dispositions.items()
            if disposition is not SlotDisposition.EMPTY
        ]


def _log_programming_failure(number: int, stage: str, outcome: str, programming: Any, retry: int) -> None:
    """Why an MPCLI run failed, in the station log: exit code, the
    parser's reason and the last lines MPCLI printed (stdout + stderr)."""
    process = programming.process
    lines = [line.rstrip() for line in f"{process.stdout or ''}\n{process.stderr or ''}".splitlines() if line.strip()]
    tail = lines[-_FAILURE_TAIL_LINES:]
    logger.warning(
        "MPCLI %s programming %s | slot=%s retry=%d exit_code=%s process=%s duration=%.1fs reason=%s\n%s",
        stage,
        outcome,
        number,
        retry,
        process.return_code,
        process.outcome.value,
        process.duration_seconds,
        programming.message,
        "\n".join(f"    | {line}" for line in tail) if tail else "    | (no MPCLI output)",
    )


def _same_mac(reported: Any, expected: MacAddress) -> bool:
    try:
        return MacAddress.parse(str(reported)) == expected
    except Exception:  # noqa: BLE001 - an unreadable readback is a mismatch
        return False


def _firmware_identity(path: Path | None) -> dict[str, str] | None:
    """Path and SHA-256 of a firmware image, for the traceability record."""
    if path is None:
        return None
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return {"path": str(path), "sha256": digest.hexdigest()}


def build_batch_record(batch: Batch, *, batch_codes: Mapping[int, str] | None = None, notes: Mapping[int, str] | None = None, repeated_qr: Mapping[int, str] | None = None) -> dict[str, Any]:
    """Self-contained upload record preserving original identity and time.

    batch_codes: each module's Batch Code (slot -> code), reported to
    the box as the module's batch_id.
    notes: slot -> text for the module's box note (e.g. a re-worked
    module: where its QR was bound before, and how many modules back).
    repeated_qr: slot -> the module's SDK 8.0 repeated_qr
    ("reprogrammed" or "supplier_duplicate")."""
    batch_codes = batch_codes or {}
    notes = notes or {}
    repeated_qr = repeated_qr or {}
    slots = []
    for slot in batch.ordered_slots:
        rf = slot.golden_rf_result
        slots.append({
            "slot_number": slot.number,
            "disposition": batch.disposition_for(slot.number).value,
            "device_state": slot.state.value,
            "port_identity": slot.port_identity,
            "module_qr": slot.module_qr,
            "stock_mac": str(slot.stock_mac) if slot.stock_mac else None,
            "stock_readback_mac": str(slot.stock_readback_mac) if slot.stock_readback_mac else None,
            "stock_rf_outcome": rf.outcome.value if rf is not None else None,
            "pricol_mac": str(slot.pricol_mac) if slot.pricol_mac else None,
            "pricol_readback_mac": str(slot.pricol_readback_mac) if slot.pricol_readback_mac else None,
            "pricol_app_passed": slot.functional.pricol_app_passed,
            "pricol_dfu_passed": slot.functional.pricol_dfu_passed,
            "hold_reason": slot.hold_reason,
            "batch_code": batch_codes.get(slot.number),
            "note": notes.get(slot.number),
            "repeated_qr": repeated_qr.get(slot.number),
        })

    return {
        "schema_version": 2 if batch_codes else 1,
        "batch_id": batch.batch_id,
        "batch_label": batch.batch_label,
        "station_id": batch.station_id,
        "jig_id": batch.jig_id,
        "operator_id": batch.operator_id,
        "session_id": batch.session_id,
        "programming_mode": batch.programming_mode.value,
        "state": batch.state.value,
        "created_at": batch.created_at.isoformat(),
        "committed_at": datetime.now(timezone.utc).isoformat(),
        "slots": slots,
    }
