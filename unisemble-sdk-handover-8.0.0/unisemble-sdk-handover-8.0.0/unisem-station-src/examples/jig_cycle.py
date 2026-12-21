"""A station's shift with the unisemble_client SDK, end to end.

This is the step-by-step walkthrough in DEVELOPER-GUIDE.md as a program you can run:

    python jig_cycle.py --demo                    # in-memory demo box, no hardware
    python jig_cycle.py --url http://<box-host>:3001 --key <station-key> \
        --phone +91... --pin 123456 --master-range <name>

It logs in, gets a block, runs a few trays (program and test are simulated),
reports each finished tray once, fetches a reserve block when the current one runs
low, switches to it when the current one is used up, and logs out.

WHAT IS YOURS TO WRITE
  * program() and test(): your jig. Here every module is programmed and passes,
    except the ones you name in --fail.
  * save_state(): a durable, crash-safe write of StationState. Here it is kept in
    memory only, which is NOT enough for production.
  * The screens. Here show() prints and ask_pin() reads from the keyboard.
"""
from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional, Tuple

from unisemble_client import Block, Module, ReportResult, UnisembleClient, errors, int_to_mac, mac_to_int
from unisemble_client.client import MAX_MODULES_PER_REPORT

TRAY = 8          # modules per tray
LOW_WATER = 200   # fetch the reserve when this few addresses are left


# ── YOURS: the jig ─────────────────────────────────────────────────────────────
def scan_qr(position: int, tray_no: int) -> str:
    return f"U{tray_no:04d}{position:04d}"


def program(qr: str, mac: str) -> None:
    """Program `mac` into the module labelled `qr`."""


def test(qr: str) -> Tuple[bool, Optional[str]]:
    """Run the station's own tests. Returns (passed, note)."""
    return (qr not in FAILING), (None if qr not in FAILING else "AT test: no RF")


FAILING: set = set()


# ── YOURS: saved state and screens ─────────────────────────────────────────────
@dataclass
class StationState:
    current: Optional[Block] = None
    reserve: Optional[Block] = None
    position: int = 0                                  # addresses of `current` already used
    owed_promote: Optional[Tuple[int, int]] = None
    pending: List[Module] = field(default_factory=list)  # finished, not yet reported


def save_state(state: StationState) -> None:
    """Write `state` to disk durably before returning (write a temp file, flush, rename)."""


def show(message: str) -> None:
    print(message)


def ask_pin(prompt: str) -> str:
    return input(prompt)


def remaining(state: StationState) -> int:
    return state.current.size - state.position if state.current else 0


# ── the walkthrough ────────────────────────────────────────────────────────────
def login(client: UnisembleClient, phone: str, pin: str) -> bool:
    try:
        client.login(phone, pin)
    except errors.PinChangeRequired:
        new_pin = ask_pin("Choose a new 6-digit PIN: ")
        client.change_pin(pin, new_pin)      # also logs the operator in
    except errors.WrongPin:
        show("Phone number or PIN not recognised.")
        return False
    except errors.AccountLocked as e:
        show(f"Too many wrong PINs. Try again in {e.retry_after_seconds // 60 + 1} minutes.")
        return False
    return True


def first_block(client: UnisembleClient, state: StationState, size: int, master_range: str) -> None:
    """Section 4.11: with no saved state, take a fresh block and close whatever the box thinks we hold."""
    try:
        state.current = client.request_block(size, master_range)
    except errors.Refused as e:
        if e.reason != "reserve_already_held":
            raise
        client.promote_block(e.open_block_id, e.reserve_block_id)   # closes the old current block
        state.current = client.request_block(size, master_range)
    state.position, state.reserve = 0, None
    save_state(state)


def send_owed_promote(client: UnisembleClient, state: StationState) -> bool:
    if state.owed_promote is None:
        return True
    try:
        client.promote_block(*state.owed_promote)
    except (errors.BoxUnreachable, errors.ClientBusy):
        return False
    state.owed_promote = None
    save_state(state)
    return True


def switch_to_reserve(client: UnisembleClient, state: StationState) -> None:
    old, new = state.current, state.reserve
    state.current, state.reserve, state.position = new, None, 0
    state.owed_promote = (old.block_id, new.block_id)
    save_state(state)                                  # switched at once, in the same write
    send_owed_promote(client, state)                   # if the box does not answer, it stays owed


def take_addresses(state: StationState, n: int) -> List[str]:
    first = mac_to_int(state.current.first_mac) + state.position
    state.position += n
    save_state(state)                                  # saved BEFORE the first module is programmed
    return [int_to_mac(first + i) for i in range(n)]


def handle(result: ReportResult) -> bool:
    """Show what the box said. Returns False when the line must stop (on hold)."""
    for r in result.rejected:
        show(f"REJECTED {r.module.qr} ({r.module.mac}): {r.reason}. Take this module out and keep it apart.")
        if r.reason == "qr_already_used" and r.original is not None:
            # The QR is live on another address. A supervisor decides: re-programmed (send the
            # module again with repeated_qr="reprogrammed") or a supplier duplicate (kept aside).
            show(f"  QR already on {r.original.mac} (station {r.original.station}, "
                 f"first reported {r.original.first_reported_at}, {r.original.state}).")
    for module in result.reprogrammed:
        show(f"{module.qr} re-programmed with {module.mac}.")
    for module in result.set_aside:
        show(f"{module.qr} ({module.mac}) kept aside: a supplier duplicate.")
    if result.on_hold:
        show(f"LINE STOPPED: {result.hold_reason}")
        return False
    return True


def send_pending(client: UnisembleClient, state: StationState) -> List[ReportResult]:
    results: List[ReportResult] = []
    if not send_owed_promote(client, state):
        return results
    while state.pending:                               # finished, not yet reported
        batch = state.pending[:MAX_MODULES_PER_REPORT]  # a report holds at most 500 modules
        try:
            result = client.report(batch)
        except (errors.ClientBusy, errors.BoxUnreachable):
            break                                      # keep the rest; try again after the next tray
        state.pending = state.pending[len(batch):]
        save_state(state)
        results.append(result)
        if result.on_hold:
            break                                      # the line stops; the rest go with the next report
    return results


def hold_screen(client: UnisembleClient, sup_phone: str, sup_pin: str) -> bool:
    try:
        if client.clear_hold(sup_phone, sup_pin):
            show("Hold cleared.")
            return True
        show("This person cannot clear holds: not a supervisor, or they must set a new PIN first.")
    except errors.WrongPin:
        show("Phone number or PIN not recognised.")
    return False


def run(client: UnisembleClient, phone: str, pin: str, master_range: str, *, trays: int = 3,
        block_size: int = 1000, low_water: int = LOW_WATER,
        supervisor: Optional[Tuple[str, str]] = None, batch_id: str = "S5A01") -> List[ReportResult]:
    """Log in, run `trays` trays of production batch `batch_id`, log out. Returns the report results."""
    state = StationState()
    results: List[ReportResult] = []
    if not login(client, phone, pin):
        return results
    first_block(client, state, block_size, master_range)
    for tray_no in range(1, trays + 1):
        if remaining(state) == 0:
            if state.reserve is None:
                state.reserve = client.request_block(block_size, master_range)
                save_state(state)
            switch_to_reserve(client, state)
        n = min(TRAY, remaining(state))                # a tray never spans two blocks
        macs = take_addresses(state, n)
        for position, mac in enumerate(macs, 1):
            qr = scan_qr(position, tray_no)
            program(qr, mac)
            passed, note = test(qr)
            state.pending.append(Module(qr=qr, mac=mac, passed=passed, note=note, batch_id=batch_id))
        save_state(state)
        sent = send_pending(client, state)
        results.extend(sent)
        line_ok = True
        for result in sent:                            # show every answer, even after a hold
            if not handle(result):
                line_ok = False
        if not line_ok:
            if supervisor is None or not hold_screen(client, *supervisor):
                break
        if remaining(state) <= low_water and state.reserve is None and send_owed_promote(client, state):
            state.reserve = client.request_block(block_size, master_range)
            save_state(state)
    client.logout()
    return results


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--demo", action="store_true", help="use the in-memory demo box")
    p.add_argument("--url")
    p.add_argument("--key")
    p.add_argument("--phone", default="+919000000001")
    p.add_argument("--pin", default="123456")
    p.add_argument("--master-range", default="UNISEM-A")
    p.add_argument("--batch", default="S5A01", help="the production batch every module belongs to")
    p.add_argument("--trays", type=int, default=3)
    p.add_argument("--block-size", type=int, default=1000)
    p.add_argument("--fail", nargs="*", default=[], help="QR labels that fail their test")
    a = p.parse_args(argv)
    FAILING.update(a.fail)
    if a.demo:
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
        from reference.demo_server import build_client
        client = build_client()
    elif a.url and a.key:
        client = UnisembleClient(a.url, a.key)
    else:
        p.error("give --demo, or --url and --key")
    try:
        results = run(client, a.phone, a.pin, a.master_range, trays=a.trays, block_size=a.block_size, batch_id=a.batch)
    except errors.UnisembleError as e:
        show(f"STOPPED: {type(e).__name__}: {e}")
        return 1
    for i, r in enumerate(results, 1):
        show(f"report {i}: {len(r.accepted)} accepted, {len(r.reprogrammed)} re-programmed, "
             f"{len(r.set_aside)} kept aside, {len(r.rejected)} rejected")
    return 0 if results else 1


if __name__ == "__main__":
    sys.exit(main())
