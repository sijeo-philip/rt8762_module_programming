"""Persistence of live production state and the upload outbox.

The domain Batch aggregate is the source of truth while a batch runs.
After every workflow step the orchestrator writes a snapshot of the
batch, its physical slots and every MAC it touched, together with the
append-only manufacturing events for that step, in one Unit of Work.

Writing MAC status as it changes is what makes startup recovery work:
RecoveryRepository quarantines any MAC still recorded as PROGRAMMING.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from stationapp.data.batch_code_repository import save_batch_code
from stationapp.data.box_block_repository import closed_block_allocations
from stationapp.data.errors import InvalidPersistedBatch
from stationapp.data.models import (
    AllocatedMacModel,
    BatchModel,
    BatchSlotModel,
    ModuleQrRegistryModel,
    OutboxModel,
)
from stationapp.data.repositories import BatchRepository
from stationapp.data.unit_of_work import UnitOfWork
from stationapp.domain.batch import Batch, BatchState
from stationapp.domain.batch_code import BatchCodeState
from stationapp.domain.events import ManufacturingEvent
from stationapp.domain.mac import AllocatedMac, MacPurpose, MacStatus, is_temporary


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


_COMMITTED_STATES = frozenset({
    BatchState.COMMITTED,
    BatchState.UPLOAD_PENDING,
    BatchState.UPLOADED,
})

_STATUS_TIMESTAMP = {
    MacStatus.PROGRAMMING: "programming_started_at",
    MacStatus.ISSUED: "issued_at",
    MacStatus.CONFIRMED: "confirmed_at",
    MacStatus.HOLD: "held_at",
}


class ProductionStateRepository:
    """Session-bound writer for batch, slot and MAC state.

    Flushes but never commits; the caller's Unit of Work owns the
    transaction.
    """

    def __init__(self, session: Session) -> None:
        self._session = session

    def sync_batch(self, batch: Batch) -> None:
        model = self._session.get(BatchModel, batch.batch_id)

        if model is None:
            raise InvalidPersistedBatch(f"Batch {batch.batch_id} was never persisted")

        model.state = batch.state.value
        model.hold_reason = batch.hold_reason

        if batch.state in _COMMITTED_STATES and model.committed_at is None:
            model.committed_at = utc_now()

        if batch.state is BatchState.UPLOADED and model.uploaded_at is None:
            model.uploaded_at = utc_now()

        rows = {row.slot_number: row for row in model.slots}

        for slot in batch.ordered_slots:
            row = rows.get(slot.number)
            if row is None:
                raise InvalidPersistedBatch(
                    f"Batch {batch.batch_id} has no persisted slot {slot.number}"
                )

            row.port_identity = slot.port_identity
            row.device_state = slot.state.value
            row.module_qr = slot.module_qr
            row.pricol_app_passed = slot.functional.pricol_app_passed
            row.pricol_dfu_passed = slot.functional.pricol_dfu_passed
            row.hold_reason = slot.hold_reason

            for record in (slot.stock_mac_record, slot.pricol_mac_record):
                if record is not None:
                    self.sync_mac(record)

        # MACs of modules that were not detected: back to AVAILABLE.
        for record in batch.released_macs:
            self.sync_mac(record)

        # Pricol MACs of a restarted tray, waiting for the Pricol step.
        for record in batch.carried_pricol_macs.values():
            self.sync_mac(record)

        self._session.flush()

    def sync_mac(self, record: AllocatedMac) -> None:
        if is_temporary(record):
            # Per-slot temporary Stock MAC: not a cache row; its use is in
            # the batch events.
            return
        row = self._session.scalar(
            select(AllocatedMacModel).where(
                AllocatedMacModel.address == record.address.compact
            )
        )

        if row is None:
            raise InvalidPersistedBatch(
                f"MAC {record.address} is not in the local authorized cache"
            )

        if row.status != record.status.value:
            column = _STATUS_TIMESTAMP.get(record.status)
            if column is not None and getattr(row, column) is None:
                setattr(row, column, utc_now())

        row.status = record.status.value
        row.batch_id = record.batch_id
        row.slot_number = record.slot_number
        row.module_qr = record.module_qr
        row.hold_reason = record.hold_reason

    def count_available(self, purpose: MacPurpose) -> int:
        return int(
            self._session.scalar(
                select(func.count(AllocatedMacModel.id)).where(
                    AllocatedMacModel.purpose == purpose.value,
                    AllocatedMacModel.status == MacStatus.AVAILABLE.value,
                    AllocatedMacModel.allocation_id.not_in(closed_block_allocations()),
                )
            )
            or 0
        )

    def module_qr_in_use(self, module_qr: str) -> bool:
        return (
            self._session.scalar(
                select(BatchSlotModel.id).where(BatchSlotModel.module_qr == module_qr.strip())
            )
            is not None
        )

    def enqueue_upload(self, *, aggregate_type: str, aggregate_id: str, payload: dict[str, Any]) -> str:
        transaction_id = str(uuid4())
        self._session.add(
            OutboxModel(
                client_transaction_id=transaction_id,
                aggregate_type=aggregate_type,
                aggregate_id=aggregate_id,
                payload=payload,
                status="PENDING",
                attempt_count=0,
                created_at=utc_now(),
                next_attempt_at=utc_now(),
            )
        )
        self._session.flush()
        return transaction_id

    def pending_upload_count(self) -> int:
        return int(
            self._session.scalar(
                select(func.count(OutboxModel.id)).where(OutboxModel.status != "UPLOADED")
            )
            or 0
        )


class SqlProductionStore:
    """Transactional persistence used by the production orchestrator."""

    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self._session_factory = session_factory
        self._batches = BatchRepository(session_factory)

    def create(self, batch: Batch, events: Sequence[ManufacturingEvent] = ()) -> None:
        self._batches.create_batch(batch)
        self.save(batch, events)

    def reserve_macs(self, batch: Batch, purpose: MacPurpose, slot_numbers: tuple[int, ...]) -> tuple[AllocatedMac, ...]:
        return self._batches.reserve_macs(
            batch_id=batch.batch_id,
            purpose=purpose,
            slot_numbers=slot_numbers,
        )

    def save(self, batch: Batch, events: Iterable[ManufacturingEvent] = ()) -> None:
        with UnitOfWork(self._session_factory) as uow:
            ProductionStateRepository(uow.session).sync_batch(batch)
            for event in events:
                uow.events.append(event)
            uow.commit()

    def save_and_enqueue(self, batch: Batch, events: Iterable[ManufacturingEvent], upload_payload: dict[str, Any], *, batch_code_state: BatchCodeState | None = None) -> str:
        """Commit final batch state and queue its upload atomically.

        batch_code_state: the running Batch Code after this tray, saved in
        the same transaction so the passed count always matches the
        trays queued for the box."""
        with UnitOfWork(self._session_factory) as uow:
            if batch_code_state is not None:
                save_batch_code(uow.session, batch_code_state, batch.operator_id or "STATION")
            repository = ProductionStateRepository(uow.session)
            repository.sync_batch(batch)
            for event in events:
                uow.events.append(event)
            transaction_id = repository.enqueue_upload(
                aggregate_type="BATCH",
                aggregate_id=batch.batch_id,
                payload=upload_payload,
            )
            # QRs scanned before a restart and not scanned again.
            _drop_registry_rows(uow.session, batch.batch_id, keep={slot.module_qr for slot in batch.ordered_slots if slot.module_qr})
            uow.commit()
            return transaction_id

    def restart(self, batch: Batch, events: Iterable[ManufacturingEvent]) -> None:
        """Persist a restarted tray. The QRs scanned before the restart
        are released, except a re-worked module's: its registry row keeps
        the supervisor's approval for this tray."""
        with UnitOfWork(self._session_factory) as uow:
            _drop_registry_rows(uow.session, batch.batch_id, keep_reworked=True)
            ProductionStateRepository(uow.session).sync_batch(batch)
            for event in events:
                uow.events.append(event)
            uow.commit()

    def module_qr_in_use(self, module_qr: str) -> bool:
        return self.module_qr_owner(module_qr) is not None

    def module_qr_owner(self, module_qr: str, *, ignore_batch: str | None = None, scanned_in_tray: int = 0) -> str | None:
        """Where the QR is already used on this station, with the earlier
        module's MAC, Batch Code and how many modules back it was.
        ignore_batch: a binding in this batch (before a restart) does not
        count. scanned_in_tray: modules already scanned in this tray."""
        from stationapp.data.sync_repository import module_qr_owner

        with self._session_factory() as session:
            return module_qr_owner(session, module_qr.strip(), ignore_batch=ignore_batch, scanned_in_tray=scanned_in_tray)

    def rework_notes(self, batch_id: str) -> dict[int, str]:
        """slot -> where each re-worked module of this tray was bound
        before (the supervisor-approved repeated QR), for the box note."""
        from stationapp.data.sync_repository import REWORK_PREFIX

        with self._session_factory() as session:
            rows = session.scalars(select(ModuleQrRegistryModel).where(ModuleQrRegistryModel.batch_id == batch_id))
            return {
                row.slot_number: row.conflict_detail
                for row in rows
                if row.slot_number is not None and row.conflict_detail and row.conflict_detail.startswith(REWORK_PREFIX)
            }

    def bind_module_qr(self, batch: Batch, events: Iterable[ManufacturingEvent], *, module_qr: str, slot_number: int, server_status: str, rework_of: str | None = None, keep_registry: bool = False) -> None:
        """Persist a QR binding and its registry entry in one transaction.

        The registry primary key makes a second binding of the same QR
        fail the whole transaction, unless a supervisor approved it as a
        re-worked module (rework_of: where it was bound before).
        keep_registry: a supplier duplicate set aside by a Supervisor; the
        QR's registry entry stays the original module's.
        """
        from stationapp.data.sync_repository import QrRegistryRepository

        with UnitOfWork(self._session_factory) as uow:
            registry = QrRegistryRepository(uow.session)
            existing = registry.get(module_qr)
            if keep_registry:
                pass
            elif existing is not None and existing.batch_id == batch.batch_id:
                # Bound in this tray before a restart: scanned again.
                existing.slot_number, existing.bound_at = slot_number, utc_now()
            elif rework_of:
                registry.rebind(
                    module_qr=module_qr,
                    station_id=batch.station_id,
                    batch_id=batch.batch_id,
                    slot_number=slot_number,
                    server_status=server_status,
                    previous=rework_of,
                )
            else:
                registry.add(
                    module_qr=module_qr,
                    source="LOCAL",
                    station_id=batch.station_id,
                    batch_id=batch.batch_id,
                    slot_number=slot_number,
                    server_status=server_status,
                )
            ProductionStateRepository(uow.session).sync_batch(batch)
            for event in events:
                uow.events.append(event)
            uow.commit()

    def available_count(self, purpose: MacPurpose) -> int:
        with self._session_factory() as session:
            return ProductionStateRepository(session).count_available(purpose)

    def pending_upload_count(self) -> int:
        with self._session_factory() as session:
            return ProductionStateRepository(session).pending_upload_count()


def _drop_registry_rows(session: Session, batch_id: str, *, keep: set[str] = frozenset(), keep_reworked: bool = False) -> None:
    """Remove this batch's QR registry rows, except the QRs in keep and,
    with keep_reworked, a re-worked module's (approved for this tray)."""
    rows = session.scalars(select(ModuleQrRegistryModel).where(ModuleQrRegistryModel.batch_id == batch_id))
    for row in rows:
        if row.module_qr in keep:
            continue
        if keep_reworked and (row.conflict_detail or "").startswith("Re-worked module"):
            continue
        session.delete(row)
    session.flush()
