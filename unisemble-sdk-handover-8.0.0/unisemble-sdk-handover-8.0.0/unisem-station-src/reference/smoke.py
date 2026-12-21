"""Scripted walk of the reference flow against the demo box: no GUI, no pytest.

    python -m reference.smoke        (from unisem-station-src/)
"""
from __future__ import annotations

from reference.demo_server import (
    DEFAULT_MASTER_RANGE,
    DEMO_OPERATOR_PHONE,
    DEMO_OPERATOR_PIN,
    DEMO_SUPERVISOR_PHONE,
    DEMO_SUPERVISOR_PIN,
    DemoBox,
    build_client,
)
from reference.station_core import Phase, StationSession


def main() -> int:
    box = DemoBox()
    s = StationSession(build_client(box), DEFAULT_MASTER_RANGE, on_change=lambda st: print(f"  -> {st.phase.value:<20} {st.message}"))
    s.login(DEMO_OPERATOR_PHONE, DEMO_OPERATOR_PIN)
    s.request_block()                          # the current block
    s.set_batch("S5A01")                       # the production batch of the next trays
    s.run_tray()
    s.run_tray(failing=[2])
    first = s.run_tray()
    s.request_block()                          # the reserve
    s.promote()                                # the reserve becomes the current block
    s.reprogram(first[0].qr)                   # same QR, new address
    box.hold_station("Check the jig fixture")  # a supervisor holds the line on the console
    s.run_tray()
    held = s.state.phase is Phase.ON_HOLD
    cleared = s.clear_hold(DEMO_SUPERVISOR_PHONE, DEMO_SUPERVISOR_PIN)
    s.logout()
    ok = held and cleared and not s.state.pending and s.state.phase is Phase.LOGGED_OUT
    print(f"\nSMOKE {'PASS' if ok else 'FAIL'}: trays={s.state.trays_done}, held={held}, cleared={cleared}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
