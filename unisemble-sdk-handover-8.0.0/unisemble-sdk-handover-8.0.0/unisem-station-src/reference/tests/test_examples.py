"""The guide's walkthrough script (examples/jig_cycle.py) and the smoke script run green on the demo box."""
import pytest

from examples import jig_cycle
from reference import smoke
from reference.demo_server import (
    DEFAULT_MASTER_RANGE,
    DEMO_OPERATOR_PHONE,
    DEMO_OPERATOR_PIN,
    DEMO_SUPERVISOR_PHONE,
    DEMO_SUPERVISOR_PIN,
    DemoBox,
    build_client,
)


@pytest.fixture(autouse=True)
def quiet(monkeypatch):
    monkeypatch.setattr(jig_cycle, "show", lambda m: None)
    jig_cycle.FAILING.clear()


def run(box, **kw):
    return jig_cycle.run(build_client(box), DEMO_OPERATOR_PHONE, DEMO_OPERATOR_PIN, DEFAULT_MASTER_RANGE, **kw)


def test_main_demo_runs_green():
    assert jig_cycle.main(["--demo", "--trays", "2"]) == 0


def test_short_tray_then_switch_and_promote():
    box = DemoBox()
    results = run(box, trays=3, block_size=12, low_water=8)
    assert [len(r.accepted) for r in results] == [8, 4, 8]   # a tray never spans two blocks
    assert [b["state"] for b in box.blocks] == ["closed", "open", "reserved"]
    assert "/operator/logout" in box.calls


def test_a_failed_module_is_reported_failed_not_held():
    box = DemoBox()
    jig_cycle.FAILING.add("U00010003")
    [result] = run(box, trays=1)
    assert len(result.accepted) == 8 and not result.on_hold
    assert box.modules[min(box.modules) + 2]["passed"] is False


def test_hold_stops_the_line_unless_a_supervisor_clears_it():
    box = DemoBox()
    box.hold_station("Check the jig fixture")
    assert len(run(box, trays=3)) == 1                       # stopped after the first report
    box = DemoBox()
    box.hold_station("Check the jig fixture")
    assert len(run(box, trays=3, supervisor=(DEMO_SUPERVISOR_PHONE, DEMO_SUPERVISOR_PIN))) == 3


def test_more_than_one_report_of_kept_modules_is_sent_in_several_reports():
    # A report holds at most 500 modules.
    from unisemble_client import Module
    box = DemoBox()
    client = build_client(box)
    assert jig_cycle.login(client, DEMO_OPERATOR_PHONE, DEMO_OPERATOR_PIN)
    state = jig_cycle.StationState()
    jig_cycle.first_block(client, state, 1000, DEFAULT_MASTER_RANGE)
    state.pending = [Module(qr=f"U{i:08d}", mac=mac, passed=True, batch_id="S5A01")
                     for i, mac in enumerate(jig_cycle.take_addresses(state, 504))]
    results = jig_cycle.send_pending(client, state)
    assert state.pending == []
    assert [len(r.accepted) for r in results] == [500, 4]


def test_forced_pin_change(monkeypatch):
    from reference.demo_server import DEMO_FORCE_CHANGE_PHONE, DEMO_FORCE_CHANGE_PIN
    monkeypatch.setattr(jig_cycle, "ask_pin", lambda prompt: "778899")
    box = DemoBox()
    results = jig_cycle.run(build_client(box), DEMO_FORCE_CHANGE_PHONE, DEMO_FORCE_CHANGE_PIN, DEFAULT_MASTER_RANGE, trays=1)
    assert len(results) == 1


def test_smoke_passes():
    assert smoke.main() == 0


def test_gui_module_imports_without_a_display():
    from reference import app
    assert callable(app.main)
