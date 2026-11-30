"""RF retries in one Golden Rig request, and the MAC / logging fixes of 0.2.8.

Station logs of 30-Nov-2026 showed:
  A. a passed RF retry written as FAIL in the timing log (Stock + Pricol);
  B. RF retries sent one slot per rig request: with 6 slots the last ones
     waited over 30 s for the rig and stopped with "Golden Rig is busy";
  C. a released Pricol MAC written back to AVAILABLE while a slot held it,
     so a second slot could be given the same MAC; and a refused Pricol
     reservation left RESERVED, so every later RETRY failed on
     "UNIQUE constraint failed: allocated_macs...";
  D. no MPCLI exit code or output in the station log for a failed run.
"""

from __future__ import annotations

import logging
import threading

import pytest
from sqlalchemy import select

from stationapp.data.models import AllocatedMacModel
from stationapp.data.production_repository import SqlProductionStore
from stationapp.domain.batch import BatchState, ProgrammingMode, RetryStep, SlotDisposition
from stationapp.domain.errors import DuplicateMacAddress
from stationapp.domain.mac import MacStatus
from stationapp.domain.slot import DeviceState
from stationapp.services.process_timing import ProcessTiming
from stationapp.services.production import ProductionController, ProductionError

from tests.integration.services.test_manual_slot_retry import QRS, Bench, HeldRig, finish
from tests.integration.services.test_production_controller import (  # noqa: F401 - fixture
    JIG,
    STATION,
    TEMP_BASE,
    ports,
    run_until,
    session_factory,
)

SLOTS = (1, 2, 3, 4, 5, 6, 7, 8)


class _Lines(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())


@pytest.fixture
def timing_lines():
    log = logging.getLogger("test.rf_retry_timing")
    log.propagate = False
    log.setLevel(logging.INFO)
    handler = _Lines()
    log.addHandler(handler)
    yield log, handler.lines
    log.removeHandler(handler)


def make(session_factory, bench: Bench, timing: ProcessTiming | None = None) -> ProductionController:
    return ProductionController(
        station_id=STATION,
        jig_id=JIG,
        slot_count=8,
        store=SqlProductionStore(session_factory),
        programmer=bench,
        rf_tester=bench,
        functional_tester=bench,
        temporary_stock_mac_base=TEMP_BASE,
        process_timing=timing,
    )


def mac_row(session_factory, mac) -> AllocatedMacModel:
    with session_factory() as session:
        return session.scalar(select(AllocatedMacModel).where(AllocatedMacModel.address == mac.compact))


def assert_pricol_macs_consistent(session_factory, batch) -> None:
    """Every Pricol MAC is held by one slot only, and the cache agrees."""
    held = {number: slot.pricol_mac for number, slot in batch.slots.items() if slot.pricol_mac is not None}
    assert len(set(held.values())) == len(held), held
    for number, mac in held.items():
        row = mac_row(session_factory, mac)
        assert row.status == MacStatus.RESERVED.value, (number, mac, row.status)
        assert (row.batch_id, row.slot_number) == (batch.batch_id, number)


# --- B: one rig request ------------------------------------------------------

@pytest.mark.integration
def test_rf_retry_failed_sends_every_slot_in_one_rig_request(session_factory):
    rig = HeldRig("rf:1,rf:2,rf:3,rf:5,rf:6,rf:8")
    controller = make(session_factory, rig)
    batch = controller.start_batch(occupied=SLOTS, ports=ports(*SLOTS), mode=ProgrammingMode.STOCK_AND_PRICOL)
    run_until(controller, BatchState.PRICOL_MACS_RESERVED)
    assert [n for n, _ in controller.snapshot().retry_slots] == [1, 2, 3, 5, 6, 8]

    rig.fix("rf:1,rf:3,rf:5,rf:6")                       # 2 and 8 still fail
    assert controller.retry_failed() == (1, 2, 3, 5, 6, 8)

    assert rig.requests[-1] == (1, 2, 3, 5, 6, 8)         # one request, not six
    assert len(rig.requests) == 2
    assert rig.max_active == 1
    for number in (1, 3, 5, 6):
        assert batch.slots[number].state is DeviceState.PRICOL_MAC_RESERVED, number
    for number in (2, 8):
        assert batch.slots[number].is_held and batch.slots[number].pricol_mac is None
    assert controller.snapshot().retry_slots == ((2, RetryStep.STOCK_RF), (8, RetryStep.STOCK_RF))
    assert controller.snapshot().last_error is None
    assert_pricol_macs_consistent(session_factory, batch)

    rig.fix("rf:2,rf:8")
    assert controller.retry_failed() == (2, 8)
    assert rig.requests[-1] == (2, 8)
    assert_pricol_macs_consistent(session_factory, batch)

    finish(controller, QRS)
    assert all(batch.disposition_for(n) is SlotDisposition.PASS for n in SLOTS)


@pytest.mark.integration
def test_rig_down_during_grouped_rf_retry_keeps_every_slot_retryable(session_factory):
    bench = Bench("rf:2,rf:4")
    controller = make(session_factory, bench)
    batch = controller.start_batch(occupied=(1, 2, 3, 4), ports=ports(1, 2, 3, 4), mode=ProgrammingMode.STOCK_AND_PRICOL)
    run_until(controller, BatchState.PRICOL_MACS_RESERVED)

    bench.rig_down = True
    with pytest.raises(ProductionError, match="slots 2, 4 could not run"):
        controller.retry_failed()

    for number in (2, 4):
        assert batch.slots[number].is_held and batch.slots[number].pricol_mac is None
    assert controller.snapshot().retry_slots == ((2, RetryStep.STOCK_RF), (4, RetryStep.STOCK_RF))
    # The Pricol MACs reserved for the retry went back to the cache.
    assert batch.released_macs
    assert all(mac_row(session_factory, record.address).status == MacStatus.AVAILABLE.value for record in batch.released_macs)

    bench.rig_down = False
    bench.fix("rf:2,rf:4")
    controller.retry_failed()
    assert_pricol_macs_consistent(session_factory, batch)


# --- A: timing log -----------------------------------------------------------

@pytest.mark.integration
def test_passed_rf_retry_is_logged_as_pass(session_factory, timing_lines):
    log, lines = timing_lines
    bench = Bench("rf:2,rf:3")
    controller = make(session_factory, bench, ProcessTiming(logger=log))
    controller.start_batch(occupied=(1, 2, 3), ports=ports(1, 2, 3), mode=ProgrammingMode.STOCK_AND_PRICOL)
    run_until(controller, BatchState.PRICOL_MACS_RESERVED)

    bench.fix("rf:2")                                      # slot 3 still fails
    controller.retry_failed()

    rf = [line for line in lines if "| RF TEST " in line and "(retry 1)" in line]
    slot2 = [line for line in rf if "| slot 2 " in line]
    slot3 = [line for line in rf if "| slot 3 " in line]
    assert len(slot2) == 1 and "| PASS (tested together)" in slot2[0]
    assert len(slot3) == 1 and "| FAIL (tested together)" in slot3[0]


@pytest.mark.integration
def test_single_rf_retry_is_logged_without_together(session_factory, timing_lines):
    log, lines = timing_lines
    bench = Bench("rf:2")
    controller = make(session_factory, bench, ProcessTiming(logger=log))
    controller.start_batch(occupied=(1, 2), ports=ports(1, 2), mode=ProgrammingMode.STOCK_AND_PRICOL)
    run_until(controller, BatchState.PRICOL_MACS_RESERVED)
    bench.fix("rf:2")
    controller.retry_slot(2)

    (line,) = [line for line in lines if "| RF TEST " in line and "(retry 1)" in line]
    assert line.rstrip().endswith("| PASS")


# --- C: Pricol MAC safety ------------------------------------------------------

@pytest.mark.integration
def test_reused_pricol_mac_stays_reserved_while_at_the_rig(session_factory):
    """A MAC released by a failed retry and reserved again is RESERVED in
    the cache for the whole rig exchange (it was written back to AVAILABLE,
    so a parallel reservation could hand it to a second slot)."""
    rig = HeldRig("rf:2,rf:3")
    controller = make(session_factory, rig)
    batch = controller.start_batch(occupied=(1, 2, 3), ports=ports(1, 2, 3), mode=ProgrammingMode.STOCK_AND_PRICOL)
    run_until(controller, BatchState.PRICOL_MACS_RESERVED)

    controller.retry_failed()                              # both fail: their MACs released
    released = {record.address for record in batch.released_macs}
    assert len(released) == 2

    rig.fix("rf:2,rf:3")
    rig.hold = True
    worker = threading.Thread(target=controller.retry_failed)
    worker.start()
    assert rig.entered.wait(5)
    try:
        reserved = [
            row for row in (mac_row(session_factory, mac) for mac in released)
            if row.status == MacStatus.RESERVED.value
        ]
        # The same addresses come back (first available) and stay RESERVED.
        assert len(reserved) == 2
        assert {row.slot_number for row in reserved} == {2, 3}
        assert not any(record.address in released for record in batch.released_macs)
    finally:
        rig.release.set()
        worker.join(5)

    assert_pricol_macs_consistent(session_factory, batch)


@pytest.mark.integration
def test_many_retry_rounds_never_share_a_pricol_mac(session_factory):
    bench = Bench("rf:1,rf:2,rf:3,rf:5,rf:6,rf:8")
    controller = make(session_factory, bench)
    batch = controller.start_batch(occupied=SLOTS, ports=ports(*SLOTS), mode=ProgrammingMode.STOCK_AND_PRICOL)
    run_until(controller, BatchState.PRICOL_MACS_RESERVED)

    for fixed in ("rf:5", "rf:1,rf:6", "", "rf:3", "rf:2,rf:8"):
        bench.fix(fixed)
        controller.retry_failed()
        assert_pricol_macs_consistent(session_factory, batch)

    finish(controller, QRS)
    assert all(batch.disposition_for(n) is SlotDisposition.PASS for n in SLOTS)


@pytest.mark.integration
def test_refused_pricol_reservation_is_released_so_retry_works(session_factory, monkeypatch):
    """A refused Pricol reservation set no longer leaves its rows RESERVED
    (the next RETRY failed on the cache's one-MAC-per-slot rule)."""
    bench = Bench()
    controller = make(session_factory, bench)
    batch = controller.start_batch(occupied=(1, 2), ports=ports(1, 2), mode=ProgrammingMode.STOCK_AND_PRICOL)
    run_until(controller, BatchState.STOCK_READBACK_VERIFIED)

    real = type(batch).accept_pricol_reservations
    calls = {"n": 0}

    def refuse_once(self, records):
        calls["n"] += 1
        if calls["n"] == 1:
            raise DuplicateMacAddress("Duplicate Pricol MAC in reservation set")
        return real(self, records)

    monkeypatch.setattr(type(batch), "accept_pricol_reservations", refuse_once)
    with pytest.raises(ProductionError, match="Duplicate Pricol MAC"):
        run_until(controller, BatchState.PRICOL_MACS_RESERVED)
    assert batch.state is BatchState.STOCK_RF_CONFIRMED

    controller.advance()                                   # RETRY: no UNIQUE constraint error
    assert batch.state is BatchState.PRICOL_MACS_RESERVED
    assert_pricol_macs_consistent(session_factory, batch)


@pytest.mark.integration
def test_a_pricol_mac_held_by_another_slot_is_refused(session_factory):
    bench = Bench("rf:2")
    controller = make(session_factory, bench)
    batch = controller.start_batch(occupied=(1, 2), ports=ports(1, 2), mode=ProgrammingMode.STOCK_AND_PRICOL)
    run_until(controller, BatchState.PRICOL_MACS_RESERVED)
    # Slot 2 failed RF; giving it slot 1's MAC must be refused.
    with pytest.raises(DuplicateMacAddress, match="already held by slot 1"):
        batch.assign_retry_pricol_mac(2, batch.slots[1].pricol_mac_record)


# --- D: MPCLI failure in the station log ----------------------------------------

@pytest.mark.integration
def test_failed_programming_logs_exit_code_and_output(session_factory):
    bench = Bench("stock_program:2")
    controller = make(session_factory, bench)
    controller.start_batch(occupied=(1, 2), ports=ports(1, 2), mode=ProgrammingMode.STOCK_ONLY)
    # Own handler on the logger itself: other tests' logging setup may
    # stop "stationapp" records reaching the root (and caplog).
    log = logging.getLogger("stationapp.services.production")
    handler = _Lines()
    handler.setLevel(logging.WARNING)
    previous = log.level
    log.addHandler(handler)
    log.setLevel(logging.INFO)
    try:
        run_until(controller, BatchState.STOCK_READBACK_VERIFIED)
    finally:
        log.removeHandler(handler)
        log.setLevel(previous)

    failures = [line for line in handler.lines if "MPCLI Stock programming" in line]
    assert len(failures) == 1
    assert "FAIL | slot=2 retry=0 exit_code=1 process=COMPLETED" in failures[0]
    assert "    | " in failures[0]                       # MPCLI output (or its absence) follows
