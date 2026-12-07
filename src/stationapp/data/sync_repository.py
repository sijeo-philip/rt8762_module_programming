"""Session-bound repositories for the module QR registry and box reports.

Committed batches wait in the outbox until the box has recorded them.
Flush only; the caller's Unit of Work commits.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from stationapp.data.models import (
    BatchModel,
    BatchSlotModel,
    ModuleQrRegistryModel,
    OutboxModel,
    SyncRunModel,
)

UPLOADED = "UPLOADED"
# conflict_detail of a re-worked module's registry row (QR bound again).
REWORK_PREFIX = "Re-worked module"


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class QrRegistryRepository:
    def __init__(self, session: Session) -> None:
        self._session = session

    def get(self, module_qr: str) -> ModuleQrRegistryModel | None:
        return self._session.get(ModuleQrRegistryModel, module_qr)

    def add(self, *, module_qr: str, source: str, station_id: str, batch_id: str | None, slot_number: int | None, server_status: str, bound_at: datetime | None = None) -> ModuleQrRegistryModel:
        row = ModuleQrRegistryModel(
            module_qr=module_qr,
            source=source,
            station_id=station_id,
            batch_id=batch_id,
            slot_number=slot_number,
            bound_at=bound_at or utc_now(),
            server_status=server_status,
        )
        self._session.add(row)
        self._session.flush()
        return row

    def rebind(self, *, module_qr: str, station_id: str, batch_id: str, slot_number: int, server_status: str, previous: str) -> ModuleQrRegistryModel:
        """A re-worked module: the QR now points at its new binding."""
        row = self.get(module_qr)
        if row is None:
            return self.add(module_qr=module_qr, source="LOCAL", station_id=station_id, batch_id=batch_id, slot_number=slot_number, server_status=server_status)
        row.source, row.station_id = "LOCAL", station_id
        row.batch_id, row.slot_number = batch_id, slot_number
        row.bound_at, row.server_status = utc_now(), server_status
        row.conflict_detail = f"{REWORK_PREFIX}; previously bound at {previous}"[:2000]
        self._session.flush()
        return row

    def set_status(self, module_qr: str, server_status: str, detail: str | None = None) -> None:
        row = self.get(module_qr)
        if row is not None:
            row.server_status = server_status
            row.conflict_detail = detail
            self._session.flush()

    def conflicts(self) -> list[ModuleQrRegistryModel]:
        return list(self._session.scalars(
            select(ModuleQrRegistryModel)
            .where(ModuleQrRegistryModel.server_status == "CONFLICT")
            .order_by(ModuleQrRegistryModel.bound_at.desc())
        ))

    def count_by_status(self, status: str) -> int:
        return int(self._session.scalar(
            select(func.count()).select_from(ModuleQrRegistryModel).where(
                ModuleQrRegistryModel.server_status == status,
                ModuleQrRegistryModel.source == "LOCAL",
            )
        ) or 0)


class ReportQueueRepository:
    """Committed batches (outbox rows) not yet recorded by the box."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def pending(self, limit: int | None = None) -> list[OutboxModel]:
        query = select(OutboxModel).where(OutboxModel.status != UPLOADED).order_by(OutboxModel.id)
        if limit is not None:
            query = query.limit(limit)
        return list(self._session.scalars(query))

    def mark_uploaded(self, outbox_rows: list[OutboxModel]) -> None:
        now = utc_now()
        batch_ids = [row.aggregate_id for row in outbox_rows if row.aggregate_type == "BATCH"]
        for row in outbox_rows:
            row.status = UPLOADED
            row.uploaded_at = now
            row.last_attempt_at = now
            row.attempt_count += 1
            row.last_error = None
        for batch in self._session.scalars(select(BatchModel).where(BatchModel.batch_id.in_(batch_ids))):
            if batch.state == "UPLOAD_PENDING":
                batch.state = "UPLOADED"
                batch.uploaded_at = now
        self._session.flush()

    def mark_failed(self, outbox_ids: list[int], error: str) -> None:
        now = utc_now()
        for row in self._session.scalars(select(OutboxModel).where(OutboxModel.id.in_(outbox_ids))):
            row.status = "RETRY"
            row.attempt_count += 1
            row.last_attempt_at = now
            row.last_error = error[:2000]
        self._session.flush()

    # -- run history -----------------------------------------------------

    def start_run(self, trigger: str) -> SyncRunModel:
        run = SyncRunModel(trigger=trigger, status="RUNNING", started_at=utc_now(), modules=0, batches=0, events=0, audits=0, qr_conflicts=0)
        self._session.add(run)
        self._session.flush()
        return run

    def last_runs(self, limit: int = 20) -> list[SyncRunModel]:
        return list(self._session.scalars(select(SyncRunModel).order_by(SyncRunModel.id.desc()).limit(limit)))

    def last_success(self) -> SyncRunModel | None:
        return self._session.scalar(
            select(SyncRunModel).where(SyncRunModel.status == "SUCCESS").order_by(SyncRunModel.id.desc()).limit(1)
        )


def module_qr_owner(session: Session, module_qr: str, *, ignore_batch: str | None = None, scanned_in_tray: int = 0) -> str | None:
    """Where a QR is already used, from the registry or batch history,
    with the earlier module's details when this station finished it.

    ignore_batch: a registry row of that batch is the tray's own binding
    from before a restart (for a re-worked module, already approved).
    scanned_in_tray: modules already scanned in the current tray, counted
    in "N modules back" together with the module being scanned now.
    """
    entry = session.get(ModuleQrRegistryModel, module_qr)
    if entry is not None and ignore_batch is not None and entry.batch_id == ignore_batch:
        return None
    if entry is not None:
        origin = "this station" if entry.source == "LOCAL" else f"station {entry.station_id}"
        where = origin
        if entry.batch_id:
            where += f", batch {entry.batch_id}"
        if entry.slot_number:
            where += f", slot {entry.slot_number}"
    else:
        slot = session.scalar(select(BatchSlotModel).where(BatchSlotModel.module_qr == module_qr))
        if slot is None:
            return None
        where = f"this station, batch {slot.batch_id}, slot {slot.slot_number}"
    trace = trace_earlier_module(session, qr=module_qr, current_position=scanned_in_tray + 1)
    if trace is not None:
        where += f" ({trace.details})"
    return where


# -- tracing a repeated QR or MAC to the earlier module ------------------------


@dataclass(frozen=True, slots=True)
class ModuleTrace:
    """The earlier module, finished on this station, that carries the same
    QR or MAC as the current one."""

    qr: str
    mac: str | None             # its final (reported) MAC, compact
    tray: str                   # the tray's batch id
    slot: int
    batch_code: str | None
    finished_at: str | None     # when the tray was committed (ISO)
    modules_back: int           # modules this station finished after it, up to and including the current one

    @property
    def details(self) -> str:
        parts = []
        if self.mac:
            parts.append(f"MAC {self.mac}")
        if self.batch_code:
            parts.append(f"Batch Code {self.batch_code}")
        when = _local_time(self.finished_at)
        if when:
            parts.append(f"finished {when}")
        return ", ".join(parts) + ("; " if parts else "") + self.back

    def describe(self) -> str:
        """One line for the hold screen, the log and the event."""
        parts = [f"QR {self.qr} ({self.back} on this station)", f"tray {self.tray}", f"slot {self.slot}"]
        if self.mac:
            parts.append(f"MAC {self.mac}")
        if self.batch_code:
            parts.append(f"Batch Code {self.batch_code}")
        if self.finished_at:
            parts.append(f"finished {_local_time(self.finished_at)}")
        return ", ".join(parts)

    @property
    def back(self) -> str:
        return f"{self.modules_back} module{'s' if self.modules_back != 1 else ''} back"


def trace_earlier_module(session: Session, *, qr: str | None = None, mac: str | None = None, exclude_qr: str | None = None, before_outbox_id: int | None = None, current_position: int = 1) -> ModuleTrace | None:
    """The latest module this station finished with this QR or this final
    MAC, from the committed tray records (newest first).

    exclude_qr: a module with this QR is not a match (the current module
    itself, when tracing its MAC).
    before_outbox_id: only trays committed before this one (the current
    tray's record), so trays finished later are not counted.
    current_position: where the current module stands in its own tray
    (1 = first module), counted in modules_back.
    """
    if qr is None and mac is None:
        return None
    wanted_mac = _compact(mac)
    query = select(OutboxModel).where(OutboxModel.aggregate_type == "BATCH").order_by(OutboxModel.id.desc())
    if before_outbox_id is not None:
        query = query.where(OutboxModel.id < before_outbox_id)
    after = 0
    for row in session.scalars(query):
        payload = row.payload or {}
        final = "pricol_mac" if payload.get("programming_mode") == "STOCK_AND_PRICOL" else "stock_mac"
        for slot in reversed(tray_modules(payload)):
            slot_qr, slot_mac = slot.get("module_qr"), _compact(slot.get(final))
            matched = (qr is not None and slot_qr == qr) or (wanted_mac is not None and slot_mac == wanted_mac)
            if matched and not (exclude_qr is not None and slot_qr == exclude_qr):
                return ModuleTrace(
                    qr=slot_qr, mac=slot_mac, tray=row.aggregate_id, slot=int(slot["slot_number"]),
                    batch_code=slot.get("batch_code"), finished_at=payload.get("committed_at"),
                    modules_back=after + current_position,
                )
            after += 1
    return None


def tray_modules(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """The modules (slots with a QR) of a tray record, in slot order."""
    return sorted((slot for slot in payload.get("slots", []) if slot.get("module_qr")), key=lambda slot: slot["slot_number"])


def _compact(mac: str | None) -> str | None:
    if not mac:
        return None
    text = "".join(ch for ch in str(mac) if ch.isalnum()).upper()
    return text or None


def _local_time(iso: str | None) -> str | None:
    if not iso:
        return None
    try:
        return datetime.fromisoformat(iso).astimezone().strftime("%d-%m-%Y %H:%M")
    except ValueError:
        return iso
