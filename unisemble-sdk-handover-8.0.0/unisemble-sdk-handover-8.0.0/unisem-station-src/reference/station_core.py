"""The reference station's flow, with no GUI: everything the screens do, driven
through the SDK. The GUI (app.py) only renders ``StationState`` and passes button
presses in.

What it shows, in the order a shift runs:

  log in (and the forced PIN change) -> Request block (the current block, then
  the reserve) -> type the Batch ID -> for each tray: take addresses from the current block, saving the
  position BEFORE programming -> program and test (simulated) -> report the
  finished tray once -> handle rejected modules and holds (a repeated QR: the
  supervisor says whether it was re-programmed or is a supplier duplicate) -> Promote (the reserve
  becomes the current block) -> a supervisor clears a hold -> log out.

Blocks move only when the operator presses Request block or Promote; the flow never
asks for or switches blocks on its own.

Finished modules that could not be reported yet (box unreachable, client busy,
session ended) are kept and sent with the next report.
"""
from __future__ import annotations

import enum
import json
import os
from dataclasses import asdict, dataclass, field, replace
from typing import Callable, Iterable, List, Optional

from unisemble_client import (
    Block,
    InvalidBatchIdError,
    Module,
    Rejected,
    UnisembleClient,
    errors,
    int_to_mac,
    mac_to_int,
    normalize_batch_id,
)
from unisemble_client.client import MAX_MODULES_PER_REPORT

TRAY_SIZE = 8
DEFAULT_BLOCK_SIZE = 1000
MIN_BLOCK_SIZE, MAX_BLOCK_SIZE = 1000, 20000
NO_ADDRESSES = "No addresses left \u2014 request a block or promote the reserve."
NO_BATCH = "Type the Batch ID first (for example S5A01)."
BAD_BATCH = "The Batch ID must be 1 to 64 letters, digits, spaces or punctuation (for example S5A01)."

REJECT_WORDS = {
    "duplicate": "This address is already on another module. Two modules must never share an address. "
                 "Take this module out and keep it apart.",
    "not_this_station": "This address was never given to this station. Take this module out and keep it apart.",
    "qr_already_used": "This QR is already on another module. The module is kept aside. "
                       "Supervisor: was it re-programmed, or is it a supplier duplicate?",
}


class Phase(enum.Enum):
    LOGGED_OUT = "logged out"
    CHANGE_PIN = "change PIN"
    READY = "ready"
    ON_HOLD = "on hold"
    STOPPED = "stopped"


@dataclass
class StationState:
    phase: Phase = Phase.LOGGED_OUT
    message: str = "Log in to start."
    operator: Optional[str] = None
    batch_id: Optional[str] = None                      # every module reported carries it
    current: Optional[Block] = None
    reserve: Optional[Block] = None
    position: int = 0                                   # addresses of `current` already used
    pending: List[Module] = field(default_factory=list)  # finished, not yet reported
    rejected: List[Rejected] = field(default_factory=list)
    hold_reason: Optional[str] = None
    trays_done: int = 0
    log: List[str] = field(default_factory=list)

    def remaining(self) -> int:
        return self.current.size - self.position if self.current else 0

    def next_mac(self) -> Optional[str]:
        return int_to_mac(mac_to_int(self.current.first_mac) + self.position) if self.remaining() else None


class StationSession:
    def __init__(
        self,
        client: UnisembleClient,
        master_range: str,
        *,
        state_file: Optional[str] = None,
        on_change: Optional[Callable[[StationState], None]] = None,
    ) -> None:
        self.client = client
        self.master_range = master_range
        self.state_file = state_file
        self.on_change = on_change
        self.state = StationState()
        self._typed_phone: Optional[str] = None
        self._typed_pin: Optional[str] = None
        self._next_qr = 1

    # ── people ──────────────────────────────────────────────────────────────
    def login(self, phone: str, pin: str) -> None:
        self._typed_phone = phone
        try:
            self.client.login(phone, pin)
        except errors.PinChangeRequired:
            self._typed_pin = pin
            return self._to(Phase.CHANGE_PIN, "This PIN must be changed. Type a new 6-digit PIN.")
        except errors.WrongPin:
            return self._to(Phase.LOGGED_OUT, "Phone number or PIN not recognised.")
        except errors.AccountLocked as e:
            return self._to(Phase.LOGGED_OUT, f"Too many wrong PINs. Try again in {e.retry_after_seconds // 60 + 1} minutes.")
        except errors.UnisembleError as e:
            return self._to(Phase.LOGGED_OUT, _problem_words(e))
        self._logged_in(phone)

    def change_pin(self, new_pin: str, current_pin: Optional[str] = None) -> None:
        """Forced change (after login asked for it) or a voluntary one (give the current PIN)."""
        current = current_pin if current_pin is not None else self._typed_pin
        try:
            self.client.change_pin(current or "", new_pin)
        except errors.WrongPin:
            return self._say("The current PIN is not right.")
        except errors.Refused as e:
            return self._say("The new PIN must be 6 digits and different from the current one." if e.reason == "bad_request" else _problem_words(e))
        except errors.UnisembleError as e:
            return self._say(_problem_words(e))
        if self.state.phase is Phase.CHANGE_PIN:
            self._typed_pin = None
            self._logged_in(self._typed_phone or "")  # the SDK has logged in with the new PIN
        else:
            self._say("PIN changed.")

    def logout(self) -> None:
        """Report what is finished, then log out."""
        if self.state.pending:
            self.send_pending()
        try:
            self.client.logout()
        except errors.UnisembleError:
            pass  # the client has forgotten the session either way
        self.state.operator = None
        self._to(Phase.LOGGED_OUT, "Logged out." + (f" {len(self.state.pending)} finished modules wait for the next login." if self.state.pending else ""))

    def clear_hold(self, phone: str, pin: str) -> bool:
        try:
            cleared = self.client.clear_hold(phone, pin)
        except errors.WrongPin:
            self._say("Phone number or PIN not recognised.")
            return False
        except errors.UnisembleError as e:
            self._say(_problem_words(e))
            return False
        if not cleared:
            self._say("This person cannot clear holds: not a supervisor, or they must set a new PIN first.")
            return False
        self.state.hold_reason = None
        self.state.rejected = []
        if self.state.phase is Phase.ON_HOLD:
            self._to(Phase.READY, "Hold cleared. The line can start again.")
        else:
            self._say("Hold cleared.")  # a stopped station stays stopped: clearing a hold gives it no block
        return True

    # ── a tray ──────────────────────────────────────────────────────────────
    def set_batch(self, batch_id: str) -> bool:
        """The production batch the next trays belong to. Every module must carry one;
        the SDK refuses a report with a missing or malformed Batch ID."""
        b = (batch_id or "").strip()
        if not b:
            self._say(NO_BATCH)
            return False
        try:
            b = normalize_batch_id("(tray)", b)  # the SDK's rule, so the app and the SDK never disagree
        except InvalidBatchIdError:
            self._say(BAD_BATCH)
            return False
        self.state.batch_id = b
        return True

    def run_tray(self, n: int = TRAY_SIZE, *, failing: Iterable[int] = (), qrs: Optional[List[str]] = None) -> List[Module]:
        """Program and test one tray of `n` modules (simulated), then report it.
        `failing` lists the positions (0-based) that fail the station's tests."""
        if self.state.phase is not Phase.READY:
            self._say(f"Cannot start a tray: {self.state.phase.value}.")
            return []
        if not self.state.batch_id:
            self._say(NO_BATCH)
            return []
        macs = self._take_addresses(n)
        if macs is None:
            return []
        failing = set(failing)
        qrs = qrs or [self._new_qr() for _ in range(n)]
        tray = [Module(qr=q, mac=m, passed=i not in failing, note="AT test: no RF" if i in failing else None,
                       batch_id=self.state.batch_id)
                for i, (q, m) in enumerate(zip(qrs, macs))]
        # program(...) and test(...) would run on the jig here.
        self.state.pending.extend(tray)
        self.state.trays_done += 1
        self._save()
        self.send_pending()
        return tray

    def reprogram(self, qr: str) -> Optional[Module]:
        """A module re-programmed after a fault: same QR, the next free address."""
        if self.state.phase is not Phase.READY:
            self._say(f"Cannot re-program: {self.state.phase.value}.")
            return None
        if not self.state.batch_id:
            self._say(NO_BATCH)
            return None
        macs = self._take_addresses(1)
        if macs is None:
            return None
        m = Module(qr=qr, mac=macs[0], passed=True, note="re-programmed", batch_id=self.state.batch_id,
                   repeated_qr="reprogrammed")
        self.state.pending.append(m)
        self._save()
        self.send_pending()
        return m

    def answer_repeated_qr(self, qr: str, reprogrammed: bool) -> bool:
        """The supervisor's answer to a ``qr_already_used`` refusal. Re-programmed: the
        module is sent again saying so, and becomes the live one. Supplier duplicate: the
        box has already kept it aside; nothing more is sent."""
        r = next((x for x in self.state.rejected if x.reason == "qr_already_used" and x.module.qr == qr), None)
        if r is None:
            self._say(f"No repeated QR {qr} waiting for an answer.")
            return False
        self.state.rejected.remove(r)
        if not reprogrammed:
            self._say(f"{qr} {r.module.mac}: supplier duplicate, kept aside.")
            self._save()
            return True
        self.state.pending.append(replace(r.module, repeated_qr="reprogrammed"))
        self._save()
        self.send_pending()
        return True

    def send_pending(self) -> None:
        """Send every finished module not yet reported, at most MAX_MODULES_PER_REPORT
        in each report()."""
        if not self.state.pending:
            return
        asked = False
        while self.state.pending:
            batch = self.state.pending[:MAX_MODULES_PER_REPORT]
            try:
                result = self.client.report(batch)
            except (errors.ClientBusy, errors.BoxUnreachable):
                self._log(f"Box not answering: {len(self.state.pending)} modules kept for the next report.")
                if self.state.phase is Phase.READY:
                    self._say("Box not answering. Working on our own addresses; finished modules are kept.")
                return
            except (errors.SessionExpired, errors.NotLoggedIn):
                self.state.operator = None
                return self._to(Phase.LOGGED_OUT, "Your session has ended. Log in again; finished modules will be sent.")
            except errors.UnisembleError as e:
                return self._to(Phase.STOPPED, _problem_words(e))
            self.state.pending = self.state.pending[len(batch):]
            self._save()
            self.state.rejected.extend(result.rejected)
            for r in result.rejected:
                self._log(f"REJECTED {r.module.qr} {r.module.mac}: {REJECT_WORDS.get(r.reason, r.reason)}")
                if r.original is not None:
                    o = r.original
                    self._log(f"  The QR is on {o.mac} (station {o.station}, first reported {o.first_reported_at}, "
                              f"batch {o.batch_id or '-'}, {o.state}).")
            for m in result.reprogrammed:
                self._log(f"Re-programmed {m.qr}: now {m.mac}; the old address is recorded as unused.")
            for m in result.set_aside:
                self._log(f"Kept aside {m.qr} {m.mac}: a supplier duplicate, counted in no batch.")
            self._log(f"Reported {len(batch)}: {len(result.accepted)} accepted, {len(result.reprogrammed)} re-programmed, "
                      f"{len(result.set_aside)} kept aside, {len(result.rejected)} rejected.")
            repeated = [r.module.qr for r in result.rejected if r.reason == "qr_already_used"]
            if repeated and not result.on_hold:
                asked = True
                self._say(f"QR {', '.join(repeated)} already used. Supervisor: re-programmed, or supplier duplicate?")
            if result.on_hold:  # the rest stay kept and go with the next report
                self.state.hold_reason = result.hold_reason
                reason = (result.hold_reason or "").rstrip(".")
                return self._to(Phase.ON_HOLD, f"Line stopped: {reason}. A supervisor must clear the hold.")
        if self.state.phase is Phase.READY and not asked:
            self._say(f"Tray reported. {self.state.remaining()} addresses left in this block.")

    # ── blocks (only on the operator's button) ──────────────────────────────
    def request_block(self, size: int = DEFAULT_BLOCK_SIZE) -> None:
        """Request block: the first becomes the current block, the next the reserve.
        With both held the box is still asked; its refusal is shown as given."""
        if not MIN_BLOCK_SIZE <= size <= MAX_BLOCK_SIZE:
            return self._say(f"Block size must be {MIN_BLOCK_SIZE} to {MAX_BLOCK_SIZE}.")
        s = self.state
        self._log(f"request_block({size}, {self.master_range!r})")
        try:
            block = self.client.request_block(size, self.master_range)
        except errors.UnisembleError as e:
            return self._box_said(e)
        self._log(f"  box: block {block.block_id}, {block.first_mac}..{block.last_mac}")
        if s.current is None:
            s.current, s.position = block, 0
            self._say(f"Block {block.block_id} is the current block.")
        else:
            s.reserve = block
            self._say(f"Block {block.block_id} is the reserve block.")
        self._save()

    def promote(self) -> None:
        """Promote: tell the box to close the current block and open the reserve."""
        s = self.state
        if s.reserve is None:
            return self._say("No reserve block to promote.")
        self._log(f"promote_block({s.current.block_id}, {s.reserve.block_id})")
        try:
            self.client.promote_block(s.current.block_id, s.reserve.block_id)
        except errors.UnisembleError as e:
            return self._box_said(e)
        self._log("  box: done")
        s.current, s.reserve, s.position = s.reserve, None, 0
        self._save()
        self._say(f"Block {s.current.block_id} is now the current block.")

    def _box_said(self, e: errors.UnisembleError) -> None:
        self._log(f"  box: {type(e).__name__}: {e}")
        if isinstance(e, (errors.SessionExpired, errors.NotLoggedIn)):
            self.state.operator = None
            return self._to(Phase.LOGGED_OUT, "Your session has ended. Log in again.")
        self._say(_problem_words(e))

    def _take_addresses(self, n: int) -> Optional[List[str]]:
        """n consecutive addresses from the current block; the new position is saved
        BEFORE anything is programmed. A tray never spans two blocks."""
        s = self.state
        if s.remaining() < n:
            self._say(NO_ADDRESSES)
            return None
        first = mac_to_int(s.current.first_mac) + s.position
        s.position += n
        self._save()
        return [int_to_mac(first + i) for i in range(n)]

    # ── bookkeeping ─────────────────────────────────────────────────────────
    def _logged_in(self, phone: str) -> None:
        self.state.operator = phone
        self._to(Phase.READY, f"Logged in: {phone}.")
        if self.state.pending:
            self.send_pending()

    def _new_qr(self) -> str:
        qr = f"U{self.state.trays_done:04d}{self._next_qr:04d}"
        self._next_qr += 1
        return qr

    def _save(self) -> None:
        if not self.state_file:
            return
        data = asdict(self.state)
        data["phase"] = self.state.phase.value
        tmp = self.state_file + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp, self.state_file)

    def _log(self, line: str) -> None:
        self.state.log.append(line)

    def _say(self, message: str) -> None:
        self.state.message = message
        self._log(message)
        self._emit()

    def _to(self, phase: Phase, message: str) -> None:
        self.state.phase = phase
        self._say(message)

    def _emit(self) -> None:
        if self.on_change:
            self.on_change(self.state)


def _problem_words(e: errors.UnisembleError) -> str:
    if isinstance(e, errors.Refused):
        return {
            "master_range_unknown": "No master range of that name on this box. Check the configuration.",
            "master_range_used_up": "Every address in this master range has been handed out. Head office must add capacity.",
            "station_key_rejected": "The station key was not accepted. Call support.",
            "not_allowed": "This account cannot operate a station. Call support.",
            "reserve_already_held": f"The box refused: this station already holds a current block ({e.open_block_id}) "
                                    f"and a reserve block ({e.reserve_block_id}). Promote the reserve first.",
            "block_not_found": f"The box refused: block not found. {e.detail}".strip(),
        }.get(e.reason, f"The box refused: {e.reason}. Call support.")
    if isinstance(e, errors.BoxUnreachable):
        return "The box is not answering."
    return str(e) or type(e).__name__
