"""Reporting finished trays to the box, and the station's hold.

A committed batch (one tray) waits in the outbox, saved in the same
transaction as the commit, until the box has recorded it (R1, R11, R12).
Each report carries, for every module that received a box address, its
QR, that address, whether it passed, its Batch Code (the SDK batch_id,
given when the tray was committed) and, for a repeated QR, its
repeated_qr (SDK 8.0, guide 4.12): the Stock MAC in Stock
Only mode, the Pricol MAC in Stock + Pricol mode. Temporary Stock MACs and
modules that never received a box address are not reported.

Reports run on a background thread and never stop the line (R13). While
the box is unreachable, busy, or the operator's box session has ended,
the trays stay queued and go out together later.

A report answering on_hold stops new trays until a supervisor clears
the hold at the station with their phone and PIN (R14-R16). The hold
and the rejected modules are saved, so they survive a restart.

A module whose Batch Code the SDK refuses (InvalidBatchIdError) also
stops the line: the box would refuse every later tray with it, so nothing
more is reported until a Supervisor corrects the Batch Code at the hold
screen and clears the hold with their phone and PIN.

Repeated QRs (SDK 8.0). In a reprogramming session (set by the
Supervisor when starting the session) every module is reported with
repeated_qr="reprogrammed" and a QR already bound here does not stop the
line. Otherwise the station holds itself when a QR already bound here is
scanned again, and the Supervisor clearing the hold says, per QR, what
happened:

- user defect: the same module programmed again. The QR is bound once
  more and the module is reported with repeated_qr="reprogrammed"; the
  box replaces the old address.
- manufacturer defect: a second module printed with a used label. The
  module is put on HOLD to be kept apart and is reported with
  repeated_qr="supplier_duplicate"; the box keeps it aside.

A QR the box already has from another station comes back as
"qr_already_used" (the module is already kept aside at the box). The
station holds itself the same way and the Supervisor decides: user
defect sends the module again with repeated_qr="reprogrammed";
manufacturer defect sends nothing more.
"""

from __future__ import annotations

import logging
import threading
import copy
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from sqlalchemy.orm import Session, sessionmaker
from unisemble_client import InvalidBatchIdError, Module, errors, normalize_batch_id

from stationapp.data.models import OutboxModel, StationSettingModel
from stationapp.data.reprogramming_repository import reprogramming_enabled
from stationapp.data.sync_repository import QrRegistryRepository, ReportQueueRepository, trace_earlier_module, tray_modules
from stationapp.data.unit_of_work import UnitOfWork
from stationapp.domain.audit import AuditRecord
from stationapp.domain.events import EventType, ManufacturingEvent
from stationapp.domain.mac import MacAddress
from stationapp.domain.users import AuthenticationFailed, AuthorizationError
from stationapp.drivers.box.gateway import BoxGateway
from stationapp.services.box_blocks import BoxBlockService, describe_box_error

logger = logging.getLogger(__name__)

HOLD_KEY = "box_hold"
QR_REUSE_KEY = "qr_reuse_hold"
BATCH_ID_KEY = "batch_id_hold"
QR_USED_KEY = "qr_used_elsewhere_hold"   # "qr_already_used" answers waiting for a Supervisor
RESEND_KEY = "qr_resend"                 # modules to send again with repeated_qr="reprogrammed"
MAX_MODULES_PER_REPORT = 500
NOTE_LIMIT = 500

# SDK 8.0 Module.repeated_qr values (guide 4.12).
REPROGRAMMED = "reprogrammed"
SUPPLIER_DUPLICATE = "supplier_duplicate"
# The Supervisor's choice on the hold screen for a repeated QR.
DEFECT_CHOICES: dict[str, str] = {
    REPROGRAMMED: "User defect - the same module programmed again",
    SUPPLIER_DUPLICATE: "Manufacturer defect - supplier printed this QR twice (set the module aside)",
}

REJECT_WORDS = {
    "duplicate": "This address is already on another module. Two modules must never share an address. "
                 "Take this module out and keep it apart.",
    "not_this_station": "This address was never given to this station. Take this module out and keep it apart.",
    "qr_already_used": "This QR is already on another module. The box has kept this module aside. "
                       "Supervisor: was it programmed again (user defect), or is it a supplier duplicate (manufacturer defect)?",
}


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class ReportInProgress(Exception):
    """A report is already running."""


class BatchIdCorrectionError(ValueError):
    """A corrected Batch Code is missing or breaks the box's rule."""


class RepeatedQrDecisionError(ValueError):
    """A repeated QR on hold has no user / manufacturer defect choice."""


@dataclass(frozen=True, slots=True)
class RejectedModule:
    qr: str
    mac: str
    reason: str
    # For "duplicate": the earlier module on this station with this MAC
    # (tray, slot, QR, Batch Code, how many modules back), if found.
    trace: str | None = None

    @property
    def words(self) -> str:
        words = REJECT_WORDS.get(self.reason, f"Rejected by the box: {self.reason}.")
        if self.reason == "duplicate":
            words += f" Earlier module with this address: {self.trace}." if self.trace else " No earlier module with this address was found on this station."
        return words


@dataclass(frozen=True, slots=True)
class ReusedQr:
    """A QR scanned again that is already bound on this station."""

    qr: str
    previous: str       # where it is bound, e.g. "this station, batch B-1, slot 2"
    batch_id: str       # the tray in which it was scanned again
    since: str

    @property
    def key(self) -> str:
        """Key of the Supervisor's decision on the hold screen."""
        return self.qr


@dataclass(frozen=True, slots=True)
class QrUsedElsewhere:
    """A reported module the box answered with "qr_already_used": its QR
    is live on another address (usually made at another station). The
    box has kept it aside; a Supervisor decides what it is."""

    qr: str
    mac: str
    passed: bool
    note: str | None
    batch_code: str | None
    tray: str
    jig: str
    slot: int
    original: str       # the module holding the QR now, in words
    since: str

    @property
    def key(self) -> str:
        return f"{self.qr}@{self.mac}"


@dataclass(frozen=True, slots=True)
class BadBatchId:
    """A queued module whose Batch Code the SDK refuses (InvalidBatchIdError)."""

    outbox_id: int      # the queued tray's outbox row
    tray: str           # the tray's batch id
    jig: str
    slot: int
    qr: str
    mac: str
    batch_code: str | None
    problem: str
    since: str

    @property
    def key(self) -> tuple[int, int]:
        return (self.outbox_id, self.slot)


@dataclass(frozen=True, slots=True)
class HoldState:
    """The line is stopped (on_hold): on hold by the box, by a re-used QR,
    or by a Batch Code the box cannot accept. Or a Supervisor decision is
    pending (decision_pending): the box answered qr_already_used, which
    does not stop the line (R14) but still needs a reason per module."""

    on_hold: bool = False
    reason: str | None = None
    rejected: tuple[RejectedModule, ...] = ()
    since: str | None = None
    box_on_hold: bool = False
    reused_qrs: tuple[ReusedQr, ...] = ()
    bad_batch_ids: tuple[BadBatchId, ...] = ()
    qr_used_elsewhere: tuple[QrUsedElsewhere, ...] = ()

    @property
    def decision_pending(self) -> bool:
        """A qr_already_used module waits for the Supervisor's reason."""
        return bool(self.qr_used_elsewhere)

    @property
    def needs_supervisor(self) -> bool:
        return self.on_hold or self.decision_pending

    @property
    def title(self) -> str:
        if not self.on_hold:
            return "QR already used on another module - Supervisor decision needed"
        if self.bad_batch_ids:
            return "Line stopped: Batch Code not accepted"
        if self.box_on_hold:
            return "Line stopped by the box"
        if self.reused_qrs:
            return "Line stopped: QR scanned again"
        return "Line stopped"

    @property
    def repeated_qr_keys(self) -> tuple[str, ...]:
        """Every repeated QR the Supervisor must judge before clearing."""
        return tuple(item.key for item in self.reused_qrs) + tuple(item.key for item in self.qr_used_elsewhere)


@dataclass(frozen=True, slots=True)
class ReportRun:
    trigger: str
    success: bool
    modules: int = 0
    batches: int = 0
    rejected: int = 0
    detail: str = ""
    login_required: bool = False
    held: bool = False          # not sent: the station is on hold for a Batch Code


@dataclass(frozen=True, slots=True)
class ReportStatus:
    configured: bool
    running: bool
    pending_modules: int
    pending_batches: int
    hold: HoldState
    login_required: bool
    last_success_at: datetime | None
    last_error: str | None

    @property
    def on_hold(self) -> bool:
        return self.hold.on_hold


@dataclass(slots=True)
class _Pending:
    rows: list = field(default_factory=list)
    modules: list[Module] = field(default_factory=list)
    where: dict[int, tuple[str, str, int]] = field(default_factory=dict)   # module index -> (batch, jig, slot)
    resent: list[str] = field(default_factory=list)     # keys of RESEND_KEY entries in this report


def modules_of(record: dict[str, Any]) -> list[tuple[int, Module]]:
    """(slot, Module) for every module of a committed batch record that
    received a box address."""
    final_mac = "pricol_mac" if record.get("programming_mode") == "STOCK_AND_PRICOL" else "stock_mac"
    modules = []
    for slot in record.get("slots", []):
        mac, qr = slot.get(final_mac), slot.get("module_qr")
        if not mac or not qr or slot.get("disposition") == "EMPTY":
            continue
        passed = slot.get("disposition") == "PASS"
        failure = None if passed else (slot.get("hold_reason") or slot.get("disposition") or "failed")
        # The station's own note (e.g. a re-worked module: where its QR
        # was bound before and how many modules back) goes with it.
        note = "; ".join(text for text in (failure, slot.get("note")) if text)[:NOTE_LIMIT] or None
        repeated = slot.get("repeated_qr")
        modules.append((slot["slot_number"], Module(
            qr=qr, mac=MacAddress.parse(mac).compact, passed=passed, note=note, batch_id=slot.get("batch_code"),
            repeated_qr=repeated if repeated in (REPROGRAMMED, SUPPLIER_DUPLICATE) else None,
        )))
    return modules


class BoxReportService:
    def __init__(self, *, session_factory: sessionmaker[Session], station_id: str, gateway: BoxGateway | None, blocks: BoxBlockService | None = None, on_session_ended: Callable[[], None] | None = None) -> None:
        self._session_factory = session_factory
        self._station_id = station_id
        self._gateway = gateway
        self._blocks = blocks
        self._on_session_ended = on_session_ended
        self._lock = threading.Lock()
        self._running = False
        self._login_required = False
        self._last_error: str | None = None
        self._hold_listeners: list[Callable[[], None]] = []
        self._cleared_listeners: list[Callable[[], None]] = []

    @property
    def configured(self) -> bool:
        return self._gateway is not None

    @property
    def gateway(self) -> BoxGateway | None:
        return self._gateway

    @property
    def running(self) -> bool:
        return self._running

    @property
    def login_required(self) -> bool:
        """Modules wait because no one holds a box session."""
        return self._login_required

    def set_session_listener(self, callback: Callable[[], None]) -> None:
        self._on_session_ended = callback

    def add_hold_listener(self, callback: Callable[[], None]) -> None:
        """callback() after the station put itself on hold."""
        self._hold_listeners.append(callback)

    def add_cleared_listener(self, callback: Callable[[], None]) -> None:
        """callback() after a Supervisor cleared the hold."""
        self._cleared_listeners.append(callback)

    # ------------------------------------------------------------------

    def report(self, trigger: str) -> ReportRun:
        """Send every queued module, up to one report of 500 modules."""
        if not self._lock.acquire(blocking=False):
            raise ReportInProgress("A report is already running")
        self._running = True
        try:
            return self._report(trigger)
        finally:
            self._running = False
            self._lock.release()

    def _report(self, trigger: str) -> ReportRun:
        if self._gateway is None:
            return ReportRun(trigger, False, detail="Box not configured")
        if self._blocks is not None:
            self._blocks.send_owed_promotes()

        if self._bad_batch_ids():
            # The box would refuse the report whole; wait for the Supervisor.
            return ReportRun(trigger, False, detail="On hold: a Batch Code must be corrected by a Supervisor", held=True)

        pending = self._collect()
        if pending.rows and not pending.modules and not pending.resent:
            # Trays in which no module received a box address.
            self._record(trigger, pending, None)
            return ReportRun(trigger, True, batches=len(pending.rows), detail="Nothing to report to the box")
        if not pending.modules:
            return ReportRun(trigger, True, detail="Nothing waiting")
        if self._gateway.holder is None:
            self._login_required = True
            return ReportRun(trigger, False, modules=len(pending.modules), detail="Waiting for an operator login", login_required=True)

        try:
            result = self._gateway.report(pending.modules)
        except (errors.SessionExpired, errors.NotLoggedIn):
            self._login_required = True
            self._failed(trigger, pending, "The operator's box session has ended - log in again")
            if self._on_session_ended is not None:
                self._on_session_ended()
            return ReportRun(trigger, False, modules=len(pending.modules), detail="Box session ended; log in again", login_required=True)
        except InvalidBatchIdError as exc:
            # Nothing was sent. Hold the line until a Supervisor corrects
            # the Batch Code: the box would refuse every later report too.
            detail = f"{exc}. The station is on hold until a Supervisor corrects the Batch Code."
            self._failed(trigger, pending, detail)
            bad = self._find_bad_batch_ids(pending)
            if bad:
                self._hold_for_batch_ids(bad, str(exc))
                return ReportRun(trigger, False, modules=len(pending.modules), detail=detail, held=True)
            return ReportRun(trigger, False, modules=len(pending.modules), detail=detail)
        except (errors.UnisembleError, ValueError) as exc:
            # ValueError: InvalidMacError, or a repeated_qr the SDK does not
            # know (SDK 8.0); nothing was sent and the trays stay queued.
            detail = describe_box_error(exc) if isinstance(exc, errors.UnisembleError) else str(exc)
            self._failed(trigger, pending, detail)
            return ReportRun(trigger, False, modules=len(pending.modules), detail=detail)

        self._login_required = False
        self._last_error = None
        used_elsewhere = self._record(trigger, pending, result)
        logger.info(
            "Box report | modules=%d accepted=%d reprogrammed=%d set_aside=%d rejected=%d on_hold=%s",
            len(pending.modules), len(result.accepted), len(result.reprogrammed), len(result.set_aside), len(result.rejected), result.on_hold,
        )
        if used_elsewhere:
            # No box hold and no line stop (R14): open the decision screen.
            self._call_listeners(self._hold_listeners)
        if self._blocks is not None:
            self._blocks.top_up_in_use()
        return ReportRun(trigger, True, modules=len(pending.modules), batches=len(pending.rows), rejected=len(result.rejected))

    def _collect(self) -> _Pending:
        pending = _Pending()
        with self._session_factory() as session:
            # Modules a Supervisor judged re-programmed after the box
            # answered "qr_already_used": the same module, sent again.
            for item in _resend_value(session):
                pending.where[len(pending.modules)] = (item["tray"], item["jig"], item["slot"])
                pending.resent.append(item["key"])
                pending.modules.append(Module(
                    qr=item["qr"], mac=item["mac"], passed=item["passed"], note=item.get("note"),
                    batch_id=item.get("batch_code"), repeated_qr=REPROGRAMMED,
                ))
            for row in ReportQueueRepository(session).pending():
                modules = modules_of(row.payload)
                if pending.modules and len(pending.modules) + len(modules) > MAX_MODULES_PER_REPORT:
                    break
                pending.rows.append(row)
                for slot, module in modules:
                    pending.where[len(pending.modules)] = (row.aggregate_id, row.payload.get("jig_id") or "?", slot)
                    pending.modules.append(module)
            session.expunge_all()
        return pending

    def _record(self, trigger: str, pending: _Pending, result) -> int:
        """Save the box's answer; returns how many modules came back as
        "qr_already_used" (a Supervisor decision, the line runs on)."""
        used_elsewhere: list[QrUsedElsewhere] = []
        with UnitOfWork(self._session_factory) as uow:
            queue = ReportQueueRepository(uow.session)
            registry = QrRegistryRepository(uow.session)
            run = queue.start_run(trigger)
            rows = [uow.session.merge(row) for row in pending.rows]
            queue.mark_uploaded(rows)
            if pending.resent:
                _save_resend(uow.session, [item for item in _resend_value(uow.session) if item["key"] not in pending.resent], "BOX")
            rejected: list[RejectedModule] = []
            if result is not None:
                # The SDK returns the very Module objects that were sent.
                refusals = {id(item.module): item for item in result.rejected}
                set_aside = {id(module) for module in result.set_aside}
                by_tray = {row.aggregate_id: row for row in rows}
                since = _utc_now().isoformat()
                for index, module in enumerate(pending.modules):
                    batch_id, jig_id, slot = pending.where[index]
                    refusal = refusals.get(id(module))
                    if id(module) in set_aside:
                        # A supplier duplicate: kept aside at the box, no hold.
                        # The QR's registry row stays the original module's.
                        uow.events.append(self._event(batch_id, jig_id, slot, module, EventType.MODULE_SET_ASIDE, by="box", repeated_qr=module.repeated_qr))
                        logger.warning("Box kept module aside | qr=%s mac=%s tray=%s slot=%s", module.qr, module.mac, batch_id, slot)
                        continue
                    if refusal is None:
                        registry.set_status(module.qr, "SYNCED")
                        continue
                    reason = refusal.reason
                    if reason == "qr_already_used":
                        item = QrUsedElsewhere(
                            qr=module.qr, mac=module.mac, passed=module.passed, note=module.note, batch_code=module.batch_id,
                            tray=batch_id, jig=jig_id, slot=slot, original=_describe_original(refusal.original), since=since,
                        )
                        used_elsewhere.append(item)
                        logger.error("Box: QR already used on another module | qr=%s mac=%s tray=%s slot=%s original=%s", module.qr, module.mac, batch_id, slot, item.original)
                        uow.events.append(self._event(batch_id, jig_id, slot, module, EventType.QR_CONFLICT_REPORTED, reason=reason, words=REJECT_WORDS[reason], original=item.original))
                        continue
                    trace = self._trace(uow.session, by_tray.get(batch_id), slot, module) if reason == "duplicate" else None
                    item = RejectedModule(module.qr, module.mac, reason, trace.describe() if trace is not None else None)
                    rejected.append(item)
                    registry.set_status(module.qr, "CONFLICT", item.words)
                    logger.error(
                        "Box rejected module | qr=%s mac=%s reason=%s tray=%s slot=%s earlier=%s",
                        module.qr, module.mac, reason, batch_id, slot, item.trace or "-",
                    )
                    extra = {} if trace is None else {
                        "earlier_qr": trace.qr, "earlier_tray": trace.tray, "earlier_slot": trace.slot,
                        "earlier_mac": trace.mac, "earlier_batch_code": trace.batch_code, "modules_back": trace.modules_back,
                    }
                    uow.events.append(self._event(batch_id, jig_id, slot, module, EventType.QR_CONFLICT_REPORTED, reason=reason, words=item.words, **extra))
                for row in rows:
                    uow.events.append(ManufacturingEvent(
                        event_type=EventType.UPLOAD_CONFIRMED,
                        batch_id=row.aggregate_id,
                        station_id=self._station_id,
                        jig_id=row.payload.get("jig_id") or "?",
                        payload={"reported_to": "box", "trigger": trigger},
                    ))
                self._save_hold(uow.session, result.on_hold, result.hold_reason, rejected)
                if used_elsewhere:
                    held = _qr_used_value(uow.session)
                    known = {item["key"] for item in held}
                    held += [_used_json(item) for item in used_elsewhere if item.key not in known]
                    _save_qr_used(uow.session, held, "BOX")
                    uow.audit.append(AuditRecord(
                        user_id="SYSTEM", station_id=self._station_id, record_type="QR_REUSE_HOLD", record_id=self._station_id,
                        action="HOLD_SET", reason="The box answered qr_already_used: a Supervisor must say re-programmed or supplier duplicate",
                        new_value={"modules": [_used_json(item) for item in used_elsewhere]},
                    ))
            run.status = "SUCCESS"
            run.finished_at = _utc_now()
            run.modules = len(pending.modules)
            run.batches = len(rows)
            run.qr_conflicts = len(rejected) + len(used_elsewhere)
            run.detail = None if result is None else (
                f"accepted {len(result.accepted)}, reprogrammed {len(result.reprogrammed)}, "
                f"set aside {len(result.set_aside)}, rejected {len(result.rejected)}"
            )
            uow.commit()
        return len(used_elsewhere)

    @staticmethod
    def _trace(session: Session, row: OutboxModel | None, slot: int, module: Module):
        """The earlier module on this station with the same MAC as module."""
        if row is None:
            return None
        position = next((index for index, item in enumerate(tray_modules(row.payload or {}), start=1) if item["slot_number"] == slot), 1)
        return trace_earlier_module(session, mac=module.mac, exclude_qr=module.qr, before_outbox_id=row.id, current_position=position)

    def _failed(self, trigger: str, pending: _Pending, detail: str) -> None:
        self._last_error = detail
        logger.warning("Box report not sent: %s", detail)
        with UnitOfWork(self._session_factory) as uow:
            queue = ReportQueueRepository(uow.session)
            run = queue.start_run(trigger)
            queue.mark_failed([row.id for row in pending.rows], detail)
            run.status = "FAILED"
            run.finished_at = _utc_now()
            run.modules = len(pending.modules)
            run.batches = len(pending.rows)
            run.detail = detail[:2000]
            uow.commit()

    def _event(self, batch_id: str, jig_id: str, slot: int, module: Module, event_type: EventType, **payload) -> ManufacturingEvent:
        return ManufacturingEvent(
            event_type=event_type,
            batch_id=batch_id,
            station_id=self._station_id,
            jig_id=jig_id,
            slot_number=slot,
            module_qr=module.qr,
            payload={"mac": module.mac, **payload},
        )

    # -- hold ------------------------------------------------------------

    def hold(self) -> HoldState:
        with self._session_factory() as session:
            row = session.get(StationSettingModel, HOLD_KEY)
            box = row.value if row is not None and row.value.get("on_hold") else {}
            reused = tuple(ReusedQr(**item) for item in _qr_reuse_value(session)["held"])
            bad = _bad_batch_ids(session)
            elsewhere = tuple(QrUsedElsewhere(**{k: v for k, v in item.items() if k != "key"}) for item in _qr_used_value(session))
        if not box and not reused and not bad and not elsewhere:
            return HoldState()
        reasons = [box["reason"]] if box.get("reason") else []
        reasons += [f"QR {item.qr} scanned again; already bound at {item.previous}" for item in reused]
        reasons += [f"QR {item.qr} (MAC {item.mac}) is already used on another module: {item.original}" for item in elsewhere]
        if bad:
            reasons.append(
                f"{len(bad)} module(s) have a Batch Code the box cannot accept ({bad[0].problem}). "
                "No tray is reported until a Supervisor corrects it"
            )
        return HoldState(
            # qr_already_used alone does not stop the line (R14).
            on_hold=bool(box or reused or bad),
            reason="; ".join(reasons) or "On hold by the box",
            rejected=tuple(RejectedModule(**item) for item in box.get("rejected", [])),
            since=box.get("since") or (bad[0].since if bad else None) or (reused[0].since if reused else None) or (elsewhere[0].since if elsewhere else None),
            box_on_hold=bool(box),
            reused_qrs=reused,
            bad_batch_ids=bad,
            qr_used_elsewhere=elsewhere,
        )

    def reprogramming(self, session_id: str | None) -> bool:
        """True when session_id is a reprogramming session (the whole
        session is reported with repeated_qr="reprogrammed")."""
        with self._session_factory() as session:
            return reprogramming_enabled(session, session_id)

    # -- Batch Code the box cannot accept ----------------------------------

    def _bad_batch_ids(self) -> tuple[BadBatchId, ...]:
        with self._session_factory() as session:
            return _bad_batch_ids(session)

    @staticmethod
    def _find_bad_batch_ids(pending: _Pending) -> list[BadBatchId]:
        """Every module of the refused report whose Batch Code breaks the box's rule."""
        since = _utc_now().isoformat()
        rows = {row.aggregate_id: row for row in pending.rows}
        bad = []
        for index, module in enumerate(pending.modules):
            try:
                normalize_batch_id(module.qr, module.batch_id)
            except InvalidBatchIdError as exc:
                tray, jig, slot = pending.where[index]
                bad.append(BadBatchId(
                    outbox_id=rows[tray].id, tray=tray, jig=jig, slot=slot, qr=module.qr, mac=module.mac,
                    batch_code=module.batch_id, problem=str(exc), since=since,
                ))
        return bad

    def _hold_for_batch_ids(self, bad: list[BadBatchId], error: str) -> None:
        with UnitOfWork(self._session_factory) as uow:
            _save_bad_batch_ids(uow.session, bad, "STATION")
            uow.audit.append(AuditRecord(
                user_id="SYSTEM",
                station_id=self._station_id,
                record_type="BATCH_ID_HOLD",
                record_id=self._station_id,
                action="HOLD_SET",
                reason=f"Report refused before sending: {error}",
                new_value={"modules": [_bad_json(item) for item in bad]},
            ))
            uow.commit()
        logger.error("Station on hold: %d module(s) with a Batch Code the box cannot accept (%s)", len(bad), error)
        self._call_listeners(self._hold_listeners)

    def _call_listeners(self, listeners: list[Callable[[], None]]) -> None:
        for callback in tuple(listeners):
            try:
                callback()
            except Exception:  # noqa: BLE001 - an indicator must not stop the hold
                logger.exception("Hold listener failed")

    # -- QR scanned again (same QR, new MAC) -------------------------------

    def hold_for_reused_qr(self, qr: str, previous: str, batch_id: str) -> None:
        """Stop the line: qr is already bound on this station."""
        with UnitOfWork(self._session_factory) as uow:
            value = _qr_reuse_value(uow.session)
            if not any(item["qr"] == qr for item in value["held"]):
                value["held"].append({"qr": qr, "previous": previous, "batch_id": batch_id, "since": _utc_now().isoformat()})
            _save_qr_reuse(uow.session, value, "STATION")
            uow.audit.append(AuditRecord(
                user_id="SYSTEM",
                station_id=self._station_id,
                record_type="QR_REUSE_HOLD",
                record_id=qr,
                action="HOLD_SET",
                reason=f"QR {qr} scanned again in batch {batch_id}; already bound at {previous}",
                new_value={"qr": qr, "previous": previous, "batch_id": batch_id},
            ))
            uow.commit()
        logger.warning("Station on hold: QR %s scanned again in batch %s (already bound at %s)", qr, batch_id, previous)
        self._call_listeners(self._hold_listeners)

    def scanning_stopped(self) -> bool:
        """True while a re-used QR waits for a supervisor."""
        with self._session_factory() as session:
            return bool(_qr_reuse_value(session)["held"])

    def reuse_decision(self, qr: str) -> str | None:
        """The Supervisor's decision for a QR scanned again, once the hold
        is cleared: REPROGRAMMED or SUPPLIER_DUPLICATE; None if not approved."""
        with self._session_factory() as session:
            return _qr_reuse_value(session)["approved"].get(qr)

    def reuse_approved(self, qr: str) -> bool:
        return self.reuse_decision(qr) is not None

    def reuse_bound(self, qr: str) -> None:
        """A re-programmed module's QR is bound again; the approval is used
        up (the registry row now carries it, also across a tray restart).
        A supplier duplicate's approval stays until its tray is committed
        (reuse_committed): its QR stays the original module's."""
        with UnitOfWork(self._session_factory) as uow:
            value = _qr_reuse_value(uow.session)
            if value["approved"].get(qr) == REPROGRAMMED:
                del value["approved"][qr]
                _save_qr_reuse(uow.session, value, "STATION")
                uow.commit()

    def reuse_committed(self, qrs) -> None:
        """The tray carrying these QRs is committed; their approvals are used up."""
        qrs = set(qrs)
        if not qrs:
            return
        with UnitOfWork(self._session_factory) as uow:
            value = _qr_reuse_value(uow.session)
            if qrs & set(value["approved"]):
                value["approved"] = {qr: decision for qr, decision in value["approved"].items() if qr not in qrs}
                _save_qr_reuse(uow.session, value, "STATION")
                uow.commit()

    def clear_hold(self, phone: str, pin: str, corrections: Mapping[tuple[int, int], str] | None = None, decisions: Mapping[str, str] | None = None) -> None:
        """A supervisor's phone and PIN, typed at the station (R16).

        corrections: the corrected Batch Code of every module held for one
        the box cannot accept, keyed by BadBatchId.key. They are checked
        before the box is asked, and saved only once the box has accepted
        the Supervisor.
        decisions: for every repeated QR on hold (HoldState.repeated_qr_keys),
        REPROGRAMMED (user defect) or SUPPLIER_DUPLICATE (manufacturer
        defect). Also checked before the box is asked.

        Raises AuthenticationFailed, AuthorizationError or
        BatchIdCorrectionError when the hold stays; the line restarts only
        when this returns.
        """
        if self._gateway is None:
            raise AuthenticationFailed("The box is not configured")
        fixed = self._check_corrections(corrections or {})
        chosen = self._check_decisions(decisions or {})
        try:
            cleared = self._gateway.clear_hold(phone.strip(), pin)
        except errors.WrongPin as exc:
            raise AuthenticationFailed("Phone number or PIN not recognised.") from exc
        except errors.AccountLocked as exc:
            raise AuthenticationFailed(f"Too many wrong PINs. Try again in {exc.retry_after_seconds // 60 + 1} minutes.") from exc
        except errors.UnisembleError as exc:
            raise AuthenticationFailed(f"Hold not cleared: {describe_box_error(exc)}.") from exc
        if not cleared:
            raise AuthorizationError(
                "This person cannot clear holds: not a Supervisor, or their PIN is a first-time PIN. "
                "Log in once with that PIN on the station login screen to set a new PIN, then clear the hold."
            )

        previous = self.hold()
        with UnitOfWork(self._session_factory) as uow:
            self._save_hold(uow.session, False, None, [])
            if previous.bad_batch_ids:
                self._apply_corrections(uow, previous.bad_batch_ids, fixed, phone.strip() or "SUPERVISOR")
            by = phone.strip() or "SUPERVISOR"
            reuse = _qr_reuse_value(uow.session)
            if reuse["held"]:
                # The supervisor has seen the module: its QR may be scanned
                # again, and is then reported as the Supervisor decided.
                for item in reuse["held"]:
                    reuse["approved"][item["qr"]] = chosen[item["qr"]]
                    self._decision_audit(uow, by, item["qr"], chosen[item["qr"]], f"QR scanned again; already bound at {item['previous']}")
                reuse["held"] = []
                _save_qr_reuse(uow.session, reuse, by)
            if previous.qr_used_elsewhere:
                resend = _resend_value(uow.session)
                for item in previous.qr_used_elsewhere:
                    decision = chosen[item.key]
                    self._decision_audit(uow, by, item.qr, decision, f"Box: QR already used ({item.original}); module MAC {item.mac}")
                    if decision == REPROGRAMMED and not any(entry["key"] == item.key for entry in resend):
                        # The same module programmed again: send it again so
                        # the box makes it the live one (guide 4.12, case 6).
                        resend.append(_used_json(item))
                    elif decision == SUPPLIER_DUPLICATE:
                        # Already kept aside at the box; nothing more to send.
                        uow.events.append(ManufacturingEvent(
                            event_type=EventType.MODULE_SET_ASIDE, batch_id=item.tray, station_id=self._station_id, jig_id=item.jig,
                            slot_number=item.slot, module_qr=item.qr, payload={"mac": item.mac, "by": by, "repeated_qr": SUPPLIER_DUPLICATE},
                        ))
                _save_resend(uow.session, resend, by)
                _save_qr_used(uow.session, [], by)
            uow.audit.append(AuditRecord(
                user_id=phone.strip() or "UNKNOWN",
                station_id=self._station_id,
                record_type="BOX_HOLD",
                record_id=self._station_id,
                action="HOLD_CLEARED",
                reason="Hold cleared with the supervisor's phone and PIN",
                previous_value={
                    "reason": previous.reason,
                    "rejected": [_rejected_json(item) for item in previous.rejected],
                    "reused_qrs": [item.qr for item in previous.reused_qrs],
                    "qr_used_elsewhere": [item.key for item in previous.qr_used_elsewhere],
                    "bad_batch_ids": [_bad_json(item) for item in previous.bad_batch_ids],
                    "repeated_qr_decisions": chosen,
                },
                new_value={"on_hold": False},
            ))
            uow.commit()
        logger.info("Station hold cleared by a supervisor")
        self._call_listeners(self._cleared_listeners)

    def _check_decisions(self, decisions: Mapping[str, str]) -> dict[str, str]:
        """The Supervisor's user / manufacturer defect choice for every
        repeated QR on hold."""
        chosen: dict[str, str] = {}
        hold = self.hold()
        names = {item.key: item.qr for item in hold.reused_qrs} | {item.key: item.qr for item in hold.qr_used_elsewhere}
        for key in hold.repeated_qr_keys:
            decision = decisions.get(key)
            if decision not in DEFECT_CHOICES:
                raise RepeatedQrDecisionError(f"Choose User defect or Manufacturer defect for QR {names[key]}.")
            chosen[key] = decision
        return chosen

    def _decision_audit(self, uow: UnitOfWork, by: str, qr: str, decision: str, context: str) -> None:
        uow.audit.append(AuditRecord(
            user_id=by,
            station_id=self._station_id,
            record_type="REPEATED_QR",
            record_id=qr,
            action="REPEATED_QR_DECIDED",
            reason=f"{DEFECT_CHOICES[decision]} ({context})",
            new_value={"qr": qr, "repeated_qr": decision},
        ))
        logger.info("Repeated QR decided by a Supervisor | qr=%s repeated_qr=%s", qr, decision)

    def _check_corrections(self, corrections: Mapping[tuple[int, int], str]) -> dict[tuple[int, int], str]:
        """The corrected Batch Codes, trimmed and checked against the box's rule."""
        fixed: dict[tuple[int, int], str] = {}
        for item in self._bad_batch_ids():
            text = corrections.get(item.key)
            if text is None or not str(text).strip():
                raise BatchIdCorrectionError(f"Enter the corrected Batch Code for module {item.qr} (tray {item.tray}, slot {item.slot}).")
            try:
                fixed[item.key] = normalize_batch_id(item.qr, text)
            except InvalidBatchIdError as exc:
                raise BatchIdCorrectionError(f"{exc}. Use 1 to 64 letters, digits, spaces or punctuation (e.g. S5A01).") from exc
        return fixed

    def _apply_corrections(self, uow: UnitOfWork, bad: tuple[BadBatchId, ...], fixed: dict[tuple[int, int], str], by: str) -> None:
        """Write the corrected Batch Codes into the queued trays; the next
        report sends them."""
        for outbox_id in sorted({item.outbox_id for item in bad}):
            row = uow.session.get(OutboxModel, outbox_id)
            if row is None:
                continue
            payload = copy.deepcopy(row.payload)
            for slot in payload.get("slots", []):
                key = (outbox_id, slot.get("slot_number"))
                if key in fixed:
                    slot["batch_code"] = fixed[key]
            row.payload = payload            # a new object, so the JSON column is saved
        for item in bad:
            uow.audit.append(AuditRecord(
                user_id=by,
                station_id=self._station_id,
                record_type="BATCH_CODE",
                record_id=item.qr,
                action="BATCH_CODE_CORRECTED",
                reason=f"Batch Code refused before reporting ({item.problem}); corrected by a Supervisor at the hold screen",
                previous_value={"tray": item.tray, "slot": item.slot, "batch_code": item.batch_code},
                new_value={"tray": item.tray, "slot": item.slot, "batch_code": fixed[item.key]},
            ))
        _save_bad_batch_ids(uow.session, [], by)

    def _save_hold(self, session: Session, on_hold: bool, reason: str | None, rejected: list[RejectedModule]) -> None:
        row = session.get(StationSettingModel, HOLD_KEY)
        if not on_hold:
            value: dict[str, Any] = {"on_hold": False}
        else:
            previous = row.value if row is not None and row.value.get("on_hold") else {}
            value = {
                "on_hold": True,
                "reason": reason or previous.get("reason"),
                "rejected": list(previous.get("rejected", [])) + [_rejected_json(item) for item in rejected],
                "since": previous.get("since") or _utc_now().isoformat(),
            }
        if row is None:
            session.add(StationSettingModel(key=HOLD_KEY, value=value, updated_at=_utc_now(), updated_by="BOX"))
        else:
            row.value = value
            row.updated_at = _utc_now()
            row.updated_by = "BOX"
        session.flush()

    # -- status ----------------------------------------------------------

    def status(self) -> ReportStatus:
        with self._session_factory() as session:
            queue = ReportQueueRepository(session)
            rows = queue.pending()
            modules = sum(len(modules_of(row.payload)) for row in rows)
            last = queue.last_success()
            last_success_at = last.finished_at if last is not None else None
        return ReportStatus(
            configured=self.configured,
            running=self._running,
            pending_modules=modules,
            pending_batches=len(rows),
            hold=self.hold(),
            login_required=self._login_required,
            last_success_at=last_success_at,
            last_error=self._last_error,
        )


def _rejected_json(item: RejectedModule) -> dict[str, str | None]:
    return {"qr": item.qr, "mac": item.mac, "reason": item.reason, "trace": item.trace}


def _bad_json(item: BadBatchId) -> dict[str, Any]:
    return {
        "outbox_id": item.outbox_id, "tray": item.tray, "jig": item.jig, "slot": item.slot, "qr": item.qr,
        "mac": item.mac, "batch_code": item.batch_code, "problem": item.problem, "since": item.since,
    }


def _bad_batch_ids(session: Session) -> tuple[BadBatchId, ...]:
    row = session.get(StationSettingModel, BATCH_ID_KEY)
    held = row.value.get("held", []) if row is not None else []
    return tuple(BadBatchId(**item) for item in held)


def _save_bad_batch_ids(session: Session, bad: list[BadBatchId], updated_by: str) -> None:
    value = {"held": [_bad_json(item) for item in bad]}
    row = session.get(StationSettingModel, BATCH_ID_KEY)
    if row is None:
        session.add(StationSettingModel(key=BATCH_ID_KEY, value=value, updated_at=_utc_now(), updated_by=updated_by))
    else:
        row.value, row.updated_at, row.updated_by = value, _utc_now(), updated_by
    session.flush()


def _qr_reuse_value(session: Session) -> dict[str, Any]:
    """held: QRs scanned again, waiting for a Supervisor.
    approved: QR -> the Supervisor's repeated_qr decision. (A list of QRs,
    from before SDK 8.0, reads as re-programmed modules.)"""
    row = session.get(StationSettingModel, QR_REUSE_KEY)
    value = dict(row.value) if row is not None else {}
    approved = value.get("approved", {})
    if isinstance(approved, list):
        approved = {qr: REPROGRAMMED for qr in approved}
    return {"held": list(value.get("held", [])), "approved": dict(approved)}


def _save_qr_reuse(session: Session, value: dict[str, Any], updated_by: str) -> None:
    _save_setting(session, QR_REUSE_KEY, value, updated_by)


def _qr_used_value(session: Session) -> list[dict[str, Any]]:
    row = session.get(StationSettingModel, QR_USED_KEY)
    return list(row.value.get("held", [])) if row is not None else []


def _save_qr_used(session: Session, held: list[dict[str, Any]], updated_by: str) -> None:
    _save_setting(session, QR_USED_KEY, {"held": held}, updated_by)


def _resend_value(session: Session) -> list[dict[str, Any]]:
    row = session.get(StationSettingModel, RESEND_KEY)
    return list(row.value.get("modules", [])) if row is not None else []


def _save_resend(session: Session, modules: list[dict[str, Any]], updated_by: str) -> None:
    _save_setting(session, RESEND_KEY, {"modules": modules}, updated_by)


def _save_setting(session: Session, key: str, value: dict[str, Any], updated_by: str) -> None:
    row = session.get(StationSettingModel, key)
    if row is None:
        session.add(StationSettingModel(key=key, value=value, updated_at=_utc_now(), updated_by=updated_by))
    else:
        row.value, row.updated_at, row.updated_by = value, _utc_now(), updated_by
    session.flush()


def _used_json(item: QrUsedElsewhere) -> dict[str, Any]:
    return {
        "key": item.key, "qr": item.qr, "mac": item.mac, "passed": item.passed, "note": item.note,
        "batch_code": item.batch_code, "tray": item.tray, "jig": item.jig, "slot": item.slot,
        "original": item.original, "since": item.since,
    }


def _describe_original(original) -> str:
    """The box's OriginalRecord in words for the hold screen."""
    if original is None:
        return "no details from the box"
    parts = [f"MAC {original.mac}", f"station {original.station}"]
    if original.batch_id:
        parts.append(f"Batch Code {original.batch_id}")
    if original.first_reported_at:
        parts.append(f"first reported {_local(original.first_reported_at)}")
    parts.append(f"state {original.state}")
    return ", ".join(parts)


def _local(iso: str) -> str:
    try:
        return datetime.fromisoformat(iso).astimezone().strftime("%d-%m-%Y %H:%M")
    except ValueError:
        return iso


class BoxReportScheduler:
    """Runs reports on a background thread; retries while modules wait."""

    def __init__(self, service: BoxReportService, *, retry_seconds: float = 60.0) -> None:
        self._service = service
        self._retry_seconds = retry_seconds
        self._listeners: list[Callable[[], None]] = []
        self._timer: threading.Timer | None = None
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        # A request that came while a report was running: that report may
        # have collected the queue before the new tray was committed, so
        # the same thread runs once more afterwards.
        self._again: str | None = None
        self._active = False        # the thread still takes follow-up requests
        self.last_report: ReportRun | None = None
        service.add_hold_listener(self._notify)
        # Trays held back by the hold go out as soon as it is cleared.
        service.add_cleared_listener(lambda: self.request("HOLD_CLEARED"))

    @property
    def service(self) -> BoxReportService:
        return self._service

    def add_listener(self, callback: Callable[[], None]) -> None:
        self._listeners.append(callback)

    def on_batch_committed(self, _batch=None) -> None:
        """Production hook: report each finished tray once (R11)."""
        self.request("TRAY")

    def request(self, trigger: str) -> bool:
        """Start a background report; False if one is already running."""
        if not self._service.configured:
            self._notify()
            return False
        with self._lock:
            if self._active:
                self._again = trigger
                return False
            self._cancel_timer()
            self._active = True
            self._thread = threading.Thread(target=self._run, args=(trigger,), name="box-report", daemon=True)
            self._thread.start()
        self._notify()
        return True

    def report_now(self, trigger: str) -> ReportRun:
        """Blocking report (e.g. before logout or closing the session)."""
        self.wait(timeout=60.0)
        try:
            run = self._service.report(trigger)
        except ReportInProgress as exc:
            run = ReportRun(trigger, False, detail=str(exc))
        self.last_report = run
        self._notify()
        return run

    def wait(self, timeout: float | None = None) -> None:
        thread = self._thread
        if thread is not None:
            thread.join(timeout)

    def wait_for_report(self, timeout: float) -> ReportRun | None:
        """Wait up to timeout seconds for the running report (including
        the run a just-committed tray asked for) and return its outcome.

        None: no box is configured, or the box has not answered in time;
        the tray then stays queued and goes out on its own.
        """
        if not self._service.configured:
            return None
        thread = self._thread
        if thread is None:
            return self.last_report
        thread.join(timeout)
        if thread.is_alive():
            return None
        return self.last_report

    def shutdown(self) -> None:
        with self._lock:
            self._cancel_timer()

    def _run(self, trigger: str) -> None:
        while True:
            try:
                run = self._service.report(trigger)
            except ReportInProgress as exc:
                # A blocking report (report_now) holds the service.
                run = ReportRun(trigger, False, detail=str(exc))
            except Exception:  # noqa: BLE001
                logger.exception("Background box report failed")
                run = ReportRun(trigger, False, detail="Unexpected error")
            with self._lock:
                again, self._again = self._again, None
                if again is None or not run.success:
                    # A failed run is followed by the retry timer instead.
                    self._active = False
                    break
            trigger = again
        self.last_report = run
        if not run.success and not run.login_required and not run.held:
            with self._lock:
                self._cancel_timer()
                self._timer = threading.Timer(self._retry_seconds, lambda: self.request("RETRY"))
                self._timer.daemon = True
                self._timer.start()
        self._notify()

    def _cancel_timer(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _notify(self) -> None:
        for callback in tuple(self._listeners):
            try:
                callback()
            except Exception:  # noqa: BLE001 - an indicator must not break reporting
                logger.exception("Report listener failed")
