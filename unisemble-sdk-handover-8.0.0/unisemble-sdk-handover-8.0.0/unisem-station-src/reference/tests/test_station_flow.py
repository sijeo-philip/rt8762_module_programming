"""The reference station flow, through the real SDK, against the in-memory demo box."""
import json

import pytest

from reference.demo_server import (
    DEFAULT_MASTER_RANGE,
    DEMO_FORCE_CHANGE_PHONE,
    DEMO_FORCE_CHANGE_PIN,
    DEMO_OPERATOR_PHONE,
    DEMO_OPERATOR_PIN,
    DEMO_SUPERVISOR_PHONE,
    DEMO_SUPERVISOR_PIN,
    DemoBox,
    build_client,
)
from reference.station_core import BAD_BATCH, NO_ADDRESSES, NO_BATCH, Phase, StationSession
from unisemble_client import client as client_mod


@pytest.fixture(autouse=True)
def no_wait(monkeypatch):
    monkeypatch.setattr(client_mod, "_sleep", lambda s: None)


@pytest.fixture
def box():
    return DemoBox()


def session(box, **kw):
    return StationSession(build_client(box), DEFAULT_MASTER_RANGE, **kw)


def logged_in(box, **kw):
    """Logged in, holding a current block."""
    s = session(box, **kw)
    s.login(DEMO_OPERATOR_PHONE, DEMO_OPERATOR_PIN)
    assert s.state.phase is Phase.READY
    s.request_block()
    assert s.set_batch("S5A01")
    return s


# ── people ─────────────────────────────────────────────────────────────────────
def test_wrong_pin_stays_logged_out(box):
    s = session(box)
    s.login(DEMO_OPERATOR_PHONE, "999999")
    assert s.state.phase is Phase.LOGGED_OUT
    assert "not recognised" in s.state.message


def test_forced_pin_change_then_logged_in(box):
    s = session(box)
    s.login(DEMO_FORCE_CHANGE_PHONE, DEMO_FORCE_CHANGE_PIN)
    assert s.state.phase is Phase.CHANGE_PIN
    s.change_pin("135799")
    assert s.state.phase is Phase.READY
    assert s.state.operator == DEMO_FORCE_CHANGE_PHONE
    assert box.people[DEMO_FORCE_CHANGE_PHONE]["pin"] == "135799"


def test_voluntary_pin_change_keeps_working(box):
    s = logged_in(box)
    s.change_pin("654321", DEMO_OPERATOR_PIN)
    assert s.state.message == "PIN changed."
    assert s.state.phase is Phase.READY


def test_logout_reports_finished_modules_first(box):
    s = logged_in(box)
    box.down = True
    s.run_tray()
    assert len(s.state.pending) == 8
    box.down = False
    s.logout()
    assert s.state.pending == []
    assert s.state.phase is Phase.LOGGED_OUT
    assert len(box.modules) == 8


def test_session_ended_by_the_box_keeps_modules_and_sends_them_after_login(box):
    s = logged_in(box)
    box.end_session()
    s.run_tray()
    assert s.state.phase is Phase.LOGGED_OUT
    assert len(s.state.pending) == 8
    s.login(DEMO_OPERATOR_PHONE, DEMO_OPERATOR_PIN)
    assert s.state.pending == []
    assert len(box.modules) == 8


# ── trays and reports ──────────────────────────────────────────────────────────
def test_a_tray_is_reported_once_with_passed_and_failed_modules(box):
    s = logged_in(box)
    tray = s.run_tray(failing=[3])
    assert len(tray) == 8
    assert box.calls.count("/reports") == 1
    assert [box.modules[int(m.mac, 16)]["passed"] for m in tray].count(False) == 1
    assert s.state.phase is Phase.READY


def test_position_is_saved_before_programming(box, tmp_path):
    path = tmp_path / "state.json"
    s = logged_in(box, state_file=str(path))
    box.down = True                        # the tray cannot be reported...
    s.run_tray()
    saved = json.loads(path.read_text())
    assert saved["position"] == 8          # ...but the used addresses are on disk
    assert len(saved["pending"]) == 8


def test_box_down_keeps_the_line_running_and_sends_everything_later(box):
    s = logged_in(box)
    box.down = True
    s.run_tray()
    s.run_tray()
    assert len(s.state.pending) == 16
    box.down = False
    s.run_tray()
    assert s.state.pending == []
    assert len(box.modules) == 24


def report_sizes(box):
    return sorted(len(answer["results"]) for _, answer in box.reports.values())


def test_more_than_one_report_of_kept_modules_is_sent_in_several_reports(box):
    # 63 trays (504 modules) kept during an outage; a report holds at most 500.
    s = logged_in(box)
    box.down = True
    for _ in range(63):
        s.run_tray()
    assert len(s.state.pending) == 504
    box.down = False
    s.run_tray()
    assert s.state.phase is Phase.READY
    assert s.state.pending == []
    assert len(box.modules) == 512
    assert report_sizes(box) == [12, 500]


def test_more_than_one_report_of_kept_modules_is_sent_after_login(box):
    s = logged_in(box)
    box.down = True
    for _ in range(63):
        s.run_tray()
    box.down = False
    box.end_session()
    s.login(DEMO_OPERATOR_PHONE, DEMO_OPERATOR_PIN)
    assert s.state.phase is Phase.READY
    assert s.state.pending == []
    assert report_sizes(box) == [4, 500]


def test_exactly_one_report_of_kept_modules_is_sent_in_one_report(box):
    s = logged_in(box)
    box.down = True
    for _ in range(62):
        s.run_tray()
    box.down = False
    s.run_tray(4)                          # 496 kept + 4 = 500
    assert s.state.pending == []
    assert report_sizes(box) == [500]


def test_a_duplicate_address_is_rejected_and_the_line_stops_until_a_supervisor_clears_it(box):
    s = logged_in(box)
    first = s.run_tray()
    s.state.position -= 8                  # simulate a restored, stale position: addresses re-used
    s.run_tray()
    assert s.state.phase is Phase.ON_HOLD
    assert {r.reason for r in s.state.rejected} == {"duplicate"}
    assert s.run_tray() == []              # no new tray while on hold
    assert not s.clear_hold(DEMO_OPERATOR_PHONE, DEMO_OPERATOR_PIN)   # an operator cannot
    assert s.state.phase is Phase.ON_HOLD
    assert not s.clear_hold(DEMO_SUPERVISOR_PHONE, "000000")          # wrong PIN
    assert s.clear_hold(DEMO_SUPERVISOR_PHONE, DEMO_SUPERVISOR_PIN)
    assert s.state.phase is Phase.READY
    assert len(first) == 8


def test_the_hold_message_has_one_full_stop(box):
    s = logged_in(box)
    box.hold_station("Check the jig fixture.")
    s.run_tray()
    assert s.state.message == "Line stopped: Check the jig fixture. A supervisor must clear the hold."
    box.holds.clear()
    box.hold_station("Check the jig fixture")
    s.state.phase = Phase.READY
    s.run_tray()
    assert s.state.message == "Line stopped: Check the jig fixture. A supervisor must clear the hold."


def test_clearing_a_hold_does_not_start_a_stopped_station(box):
    s = logged_in(box)
    s.state.phase = Phase.STOPPED
    assert s.clear_hold(DEMO_SUPERVISOR_PHONE, DEMO_SUPERVISOR_PIN)
    assert s.state.phase is Phase.STOPPED


def test_a_supervisor_who_must_change_their_pin_is_told_so(box):
    s = logged_in(box)
    box.hold_station("Check the jig fixture")
    s.run_tray()
    box.people[DEMO_SUPERVISOR_PHONE]["must_change"] = True
    assert not s.clear_hold(DEMO_SUPERVISOR_PHONE, DEMO_SUPERVISOR_PIN)
    assert "new PIN" in s.state.message
    assert s.state.phase is Phase.ON_HOLD


def test_resending_modules_the_box_already_has_after_a_reprogram_does_not_stop_the_line(box):
    s = logged_in(box)
    tray = s.run_tray(failing=[0])
    again = s.reprogram(tray[0].qr)
    # After an outage the station resends what it kept, in a new report.
    result = s.client.report([tray[0], again])
    assert result.rejected == [] and not result.on_hold
    assert s.state.phase is Phase.READY


def test_a_console_hold_shows_on_the_next_report(box):
    s = logged_in(box)
    box.hold_station("Check the jig fixture")
    s.run_tray()
    assert s.state.phase is Phase.ON_HOLD
    assert s.state.hold_reason == "Check the jig fixture"


def test_reprogrammed_module_keeps_its_qr_with_a_new_address(box):
    s = logged_in(box)
    tray = s.run_tray()
    m = s.reprogram(tray[0].qr)
    assert m is not None and m.mac != tray[0].mac
    assert box.modules[int(tray[0].mac, 16)]["state"] == "unused"
    assert box.modules[int(m.mac, 16)]["qr"] == tray[0].qr
    assert any("Re-programmed" in line for line in s.state.log)


# ── blocks ─────────────────────────────────────────────────────────────────────
def test_login_asks_for_no_block(box):
    s = session(box)
    s.login(DEMO_OPERATOR_PHONE, DEMO_OPERATOR_PIN)
    assert s.state.current is None and box.blocks == []


def test_first_request_is_the_current_block_the_second_the_reserve(box):
    s = logged_in(box)
    assert s.state.current.size == 1000 and s.state.reserve is None
    s.request_block(2000)
    assert s.state.reserve.size == 2000
    assert [b["state"] for b in box.blocks] == ["open", "reserved"]
    assert any("request_block(2000" in line for line in s.state.log)


def test_a_third_request_shows_the_box_refusal(box):
    s = logged_in(box)
    s.request_block()
    current, reserve = s.state.current, s.state.reserve
    s.request_block()
    assert box.calls.count("/blocks/request") == 3          # the box was asked
    assert "already holds a current block" in s.state.message
    assert any("reserve_already_held" in line for line in s.state.log)
    assert (s.state.current, s.state.reserve) == (current, reserve)


def test_a_block_size_outside_1000_to_20000_is_not_sent(box):
    s = logged_in(box)
    for size in (999, 20001, 0):
        s.request_block(size)
        assert s.state.message == "Block size must be 1000 to 20000."
    assert box.calls.count("/blocks/request") == 1


def test_promote_makes_the_reserve_current(box):
    s = logged_in(box)
    s.run_tray()
    s.promote()
    assert s.state.message == "No reserve block to promote."
    s.request_block()
    reserve = s.state.reserve
    s.promote()
    assert s.state.current == reserve and s.state.reserve is None and s.state.position == 0
    assert [b["state"] for b in box.blocks] == ["closed", "open"]
    assert s.state.next_mac() == reserve.first_mac


def test_promote_with_the_box_down_shows_the_error_and_changes_nothing(box):
    s = logged_in(box)
    s.request_block()
    box.down = True
    s.promote()
    assert s.state.message == "The box is not answering."
    assert s.state.reserve is not None


def test_run_tray_with_no_addresses_left_says_what_to_do(box):
    s = session(box)
    s.login(DEMO_OPERATOR_PHONE, DEMO_OPERATOR_PIN)
    assert s.set_batch("S5A01")
    assert s.run_tray() == [] and s.state.message == NO_ADDRESSES
    s.request_block()
    s.state.position = 1000 - 7                              # 7 left: not a full tray
    assert s.run_tray() == [] and s.state.message == NO_ADDRESSES
    s.request_block(); s.promote()
    assert len(s.run_tray()) == 8


# ── the batch ID ──────────────────────────────────────────────────────────────
def test_no_tray_until_a_batch_id_is_typed(box):
    s = session(box)
    s.login(DEMO_OPERATOR_PHONE, DEMO_OPERATOR_PIN)
    s.request_block()
    assert s.run_tray() == [] and s.state.message == NO_BATCH
    assert s.set_batch("   ") is False and s.state.message == NO_BATCH
    assert s.set_batch("S5A\u00e901") is False and s.state.message == BAD_BATCH
    assert s.set_batch("  S5A01 ")
    tray = s.run_tray()
    assert len(tray) == 8 and {m.batch_id for m in tray} == {"S5A01"}
    assert {x["batch_id"] for x in box.modules.values()} == {"S5A01"}


def test_a_reprogrammed_module_takes_the_batch_of_its_report_at_the_box(box):
    # Every record takes the batch of the report that created it.
    s = logged_in(box)
    tray = s.run_tray()
    assert s.set_batch("S5A02")
    m = s.reprogram(tray[0].qr)
    assert m.batch_id == "S5A02" and m.repeated_qr == "reprogrammed"
    live = [x for x in box.modules.values() if x["qr"] == tray[0].qr and x["state"] != "unused"]
    assert [x["batch_id"] for x in live] == ["S5A02"]


def test_a_repeated_qr_is_kept_aside_and_the_supervisor_decides(box):
    # A QR already live on another address is not a reprogram by default.
    s = logged_in(box)
    tray = s.run_tray()
    dup = s.run_tray(1, qrs=[tray[0].qr])[0]
    assert s.state.phase is Phase.READY                          # no hold
    assert [(r.reason, r.original.mac) for r in s.state.rejected] == [("qr_already_used", tray[0].mac)]
    assert "Supervisor" in s.state.message
    assert box.modules[int(dup.mac, 16)]["state"] == "unused"   # kept aside
    assert box.modules[int(tray[0].mac, 16)]["state"] == "confirmed"
    # The supervisor says it was re-programmed: it becomes the live module.
    assert s.answer_repeated_qr(tray[0].qr, reprogrammed=True)
    assert s.state.rejected == []
    assert box.modules[int(dup.mac, 16)]["state"] == "confirmed"
    assert box.modules[int(tray[0].mac, 16)]["state"] == "unused"


def test_a_supplier_duplicate_answer_sends_nothing_more(box):
    s = logged_in(box)
    tray = s.run_tray()
    dup = s.run_tray(1, qrs=[tray[0].qr])[0]
    sent = len(box.calls)
    assert s.answer_repeated_qr(tray[0].qr, reprogrammed=False)
    assert len(box.calls) == sent and s.state.rejected == []
    assert box.modules[int(dup.mac, 16)]["state"] == "unused"
    assert not s.answer_repeated_qr("NO-SUCH-QR", reprogrammed=True)


def test_the_demo_box_refuses_the_batch_ids_the_real_box_refuses(box):
    # The stand-in box is as strict as the real box (no stripping, 1-64 printable ASCII).
    s = logged_in(box)
    mac = s.run_tray()[0].mac if s.set_batch("S5A01") else None
    def raw(batch_id):
        body = {"report_id": f"raw-{batch_id!r}", "modules": [{"qr": "RAW-1", "mac": mac, "passed": True, "batch_id": batch_id}]}
        return box._report({"X-Operator-Session": box.session}, body, {})[0]
    for bad in (" S5A01", "S5A01 ", "X" * 65, "S5Aé01", "S5\tA01", 5):
        assert raw(bad) == 400, bad
    assert raw(None) == 400 and raw("") == 400
