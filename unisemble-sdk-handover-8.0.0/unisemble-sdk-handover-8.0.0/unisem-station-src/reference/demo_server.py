"""An in-memory demo box behind the SDK's FakeTransport.

It answers the station calls the way the real box does, closely enough to walk the
whole flow with no backend: login and PIN change, blocks and promote, reports (with
duplicates, re-programming and holds), and a supervisor clearing a hold. It is a
demo aid, not a second implementation of the box.

    client = build_client()                    # demo box
    client = UnisembleClient(url, key)         # the real box: nothing else changes
"""
from __future__ import annotations

import datetime as _dt
import uuid
from typing import Dict, List, Optional, Tuple

from unisemble_client import InvalidBatchIdError, UnisembleClient, int_to_mac, mac_to_int, normalize_batch_id
from unisemble_client.transport import FakeTransport

DEFAULT_KEY = "reference-station-key"
DEFAULT_MASTER_RANGE = "UNISEM-A"

DEMO_OPERATOR_PHONE = "+919000000001"
DEMO_OPERATOR_PIN = "123456"
DEMO_SUPERVISOR_PHONE = "+919000000003"
DEMO_SUPERVISOR_PIN = "246810"
# This phone's first login asks for a new PIN.
DEMO_FORCE_CHANGE_PHONE = "+919000000002"
DEMO_FORCE_CHANGE_PIN = "000000"

_RANGE_START = mac_to_int("70B3D5A00000")
_RANGE_SIZE = 200_000
_ERR = "https://unisem.local/errors/"

Reply = Tuple


def _problem(status: int, slug: str, detail: str, **extra) -> Reply:
    return status, {"type": _ERR + slug, "title": slug, "status": status, "detail": detail, **extra}


class DemoBox:
    """In-memory box for one station."""

    def __init__(self, master_range: str = DEFAULT_MASTER_RANGE) -> None:
        self.master_range = master_range
        self.people: Dict[str, dict] = {
            DEMO_OPERATOR_PHONE: {"id": "1", "pin": DEMO_OPERATOR_PIN, "role": "user", "name": "Demo Operator", "must_change": False},
            DEMO_SUPERVISOR_PHONE: {"id": "2", "pin": DEMO_SUPERVISOR_PIN, "role": "supervisor", "name": "Demo Supervisor", "must_change": False},
            DEMO_FORCE_CHANGE_PHONE: {"id": "3", "pin": DEMO_FORCE_CHANGE_PIN, "role": "user", "name": "New Operator", "must_change": True},
        }
        self.session: Optional[str] = None
        self.session_owner: Optional[str] = None
        self.next_start = _RANGE_START
        self.blocks: List[dict] = []         # {id, start, end, state}
        self.modules: Dict[int, dict] = {}   # mac -> {qr, passed, state}
        self.holds: List[dict] = []          # {mac, reason}
        self.reports: Dict[str, Tuple[str, dict]] = {}  # report_id -> (body key, answer)
        self.down = False                    # True: every call gets no answer
        self.calls: List[str] = []

    # ── people ──────────────────────────────────────────────────────────────
    def _login(self, h, b, q) -> Reply:
        p = self.people.get(b.get("phone"))
        if p is None or p["pin"] != b.get("pin"):
            return _problem(401, "invalid-credentials", "Login failed")
        if p["must_change"]:
            return _problem(409, "must-change-pin", "This PIN must be changed before the operator can log in.")
        self.session, self.session_owner = uuid.uuid4().hex, b["phone"]
        return 201, {"operator_session_token": self.session,
                     "operator": {"identity_user_id": p["id"], "phone": b["phone"],
                                  "display_name": p["name"], "role": p["role"]}}

    def _change_pin(self, h, b, q) -> Reply:
        p = self.people.get(b.get("phone"))
        if p is None or p["pin"] != b.get("current_pin"):
            return _problem(401, "invalid-credentials", "Login failed")
        new = str(b.get("new_pin", ""))
        if len(new) != 6 or not new.isdigit() or new == p["pin"]:
            return _problem(400, "invalid-request", "new_pin must be 6 digits and differ from the current PIN")
        p["pin"], p["must_change"] = new, False
        return 200, {"ok": True}

    def _logout(self, h, b, q) -> Reply:
        if h.get("X-Operator-Session") == self.session:
            self.session = self.session_owner = None
        return 200, {"clock_out_at": None, "session_duration_s": 0}

    def end_session(self) -> None:
        """Demo control: the box ends the operator's session (idle, shift end)."""
        self.session = self.session_owner = None

    # ── blocks ──────────────────────────────────────────────────────────────
    def _block(self, state: str) -> Optional[dict]:
        return next((x for x in self.blocks if x["state"] == state), None)

    def _request_block(self, h, b, q) -> Reply:
        if b.get("master_range") != self.master_range:
            return _problem(404, "not-found", f"No master range named {b.get('master_range')!r}")
        size = int(b.get("requested_size", 0))
        if size <= 0:
            return _problem(422, "unprocessable", "requested_size must be > 0")
        opened, reserved = self._block("open"), self._block("reserved")
        if opened and reserved:
            return _problem(409, "reserve-already-held", "This station already holds a current and a reserve block.",
                            open_block_id=opened["id"], reserved_block_id=reserved["id"])
        if self.next_start + size > _RANGE_START + _RANGE_SIZE:
            return _problem(409, "pool-exhausted", "Every address in this master range has been handed out.")
        blk = {"id": len(self.blocks) + 1, "start": self.next_start, "end": self.next_start + size - 1,
               "state": "reserved" if opened else "open"}
        self.next_start += size
        self.blocks.append(blk)
        return 201, {"block_id": blk["id"], "state": blk["state"], "range_start": int_to_mac(blk["start"]),
                     "range_end": int_to_mac(blk["end"]), "size": size}

    def _promote(self, h, b, q) -> Reply:
        old = next((x for x in self.blocks if x["id"] == b.get("old_block_id")), None)
        new = next((x for x in self.blocks if x["id"] == b.get("new_block_id")), None)
        if old is None or new is None:
            return _problem(404, "not-found", "Block not found for this station")
        if new["state"] == "open" and old["state"] == "closed":
            return 200, {"outcome": "SATISFIED"}
        old["state"], new["state"] = "closed", "open"
        return 200, {"outcome": "SATISFIED"}

    # ── reports and holds ───────────────────────────────────────────────────
    def _owner(self, mac: int) -> Optional[dict]:
        return next((x for x in self.blocks if x["start"] <= mac <= x["end"]), None)

    def _hold(self, mac: Optional[int], reason: str) -> None:
        if mac is None or not any(h["mac"] == mac for h in self.holds):
            self.holds.append({"mac": mac, "reason": reason})

    def hold_station(self, reason: str) -> None:
        """Demo control: a supervisor puts the station on hold from the console."""
        self._hold(None, reason)

    def _report(self, h, b, q) -> Reply:
        key = repr(b["modules"])
        stored = self.reports.get(b["report_id"])
        if stored is not None:
            return (200, stored[1]) if stored[0] == key else _problem(409, "idempotency-conflict", "report_id reused")
        if self.session is None or h.get("X-Operator-Session") != self.session:
            return _problem(401, "operator-session-expired", "No operator is logged in, or the session has ended.")
        for i, m in enumerate(b["modules"]):  # like the box: every module carries a valid batch ID, as sent
            v = m.get("batch_id")
            if v is None or v == "":
                return _problem(400, "invalid-request", f"modules.{i}.batch_id: batch_id is required")
            try:
                ok = normalize_batch_id(m.get("qr"), v) == v  # the box is strict: no stripping
            except InvalidBatchIdError:
                ok = False
            if not ok:
                return _problem(400, "invalid-request",
                                f"modules.{i}.batch_id: batch_id must be 1 to 64 printable ASCII characters, no surrounding spaces")
            if m.get("repeated_qr") not in (None, "reprogrammed", "supplier_duplicate"):
                return _problem(400, "invalid-request", f"modules.{i}.repeated_qr: invalid value")
        results = []
        for m in b["modules"]:
            results.append({"qr": m["qr"], "mac": m["mac"], **self._record(m)})
        answer = {"report_id": b["report_id"], "results": results, "on_hold": bool(self.holds),
                  "hold_reason": self.holds[0]["reason"] if self.holds else None}
        self.reports[b["report_id"]] = (key, answer)
        return 200, answer

    def _record(self, m: dict) -> dict:
        """The box's decision table for one module, in short."""
        mac, qr, flag = mac_to_int(m["mac"]), m["qr"], m.get("repeated_qr")
        if self._owner(mac) is None:
            self._hold(mac, f"Address {m['mac']} was never given to this station.")
            return {"outcome": "rejected", "reason": "not_this_station"}
        have = self.modules.get(mac)
        if have is not None and have["qr"] != qr:
            have["state"] = "quarantined" if have["state"] != "unused" else "unused"
            self._hold(mac, f"Address {m['mac']} is already on module {have['qr']}.")
            return {"outcome": "rejected", "reason": "duplicate"}
        state = "confirmed" if m["passed"] else "quarantined"
        live_mac = next((k for k, x in self.modules.items() if x["qr"] == qr and x["state"] != "unused"), None)
        live = self.modules.get(live_mac) if live_mac is not None else None
        if have is not None and have["state"] != "unused":          # a re-test
            have.update(passed=m["passed"], state=state)
            return {"outcome": "reprogrammed" if flag == "reprogrammed" else "accepted"}
        if have is not None:                                         # unused: set aside, or replaced
            if not have.get("set_aside"):
                return {"outcome": {None: "accepted", "reprogrammed": "reprogrammed"}.get(flag, "set_aside")}
            if flag == "reprogrammed":                               # revive the set-aside module
                if live is not None:
                    live["state"] = "unused"
                have.update(passed=m["passed"], state=state, set_aside=False)
                return {"outcome": "reprogrammed" if live is not None else "accepted"}
            if flag == "supplier_duplicate" or live is None:
                return {"outcome": "set_aside"}
            return self._qr_already_used(live_mac, live)
        new = {"qr": qr, "passed": m["passed"], "state": state, "batch_id": m["batch_id"],
               "first_reported_at": _dt.datetime.now().astimezone().isoformat(timespec="seconds")}
        if live is None and flag != "supplier_duplicate":
            self.modules[mac] = new
            return {"outcome": "accepted"}
        if live is not None and flag == "reprogrammed":
            live["state"] = "unused"                                 # the new record takes this report's batch
            self.modules[mac] = new
            return {"outcome": "reprogrammed"}
        self.modules[mac] = {**new, "state": "unused", "set_aside": True}   # kept aside, counted in no batch
        if flag == "supplier_duplicate":
            return {"outcome": "set_aside"}
        return self._qr_already_used(live_mac, live)

    @staticmethod
    def _qr_already_used(live_mac: int, live: dict) -> dict:
        return {"outcome": "rejected", "reason": "qr_already_used", "original": {
            "mac": int_to_mac(live_mac), "station": "DEMO", "first_reported_at": live.get("first_reported_at"),
            "batch_id": live.get("batch_id"), "state": live["state"]}}

    def _clear_hold(self, h, b, q) -> Reply:
        p = self.people.get(b.get("phone"))
        if p is None or p["pin"] != b.get("pin"):
            return _problem(401, "invalid-credentials", "Login failed")
        if p["role"] not in ("supervisor", "admin") or p["must_change"]:
            return 200, {"cleared": False}
        self.holds.clear()
        return 200, {"cleared": True, "cleared_by": p["name"]}

    # ── wiring ──────────────────────────────────────────────────────────────
    def handlers(self) -> Dict[str, object]:
        return {
            "/operator/login": self._login,
            "/operator/change-pin": self._change_pin,
            "/operator/logout": self._logout,
            "/blocks/request": self._request_block,
            "/blocks/promote": self._promote,
            "/reports": self._report,
            "/station/hold/clear": self._clear_hold,
        }


class _DemoTransport(FakeTransport):
    """FakeTransport that can simulate a box that does not answer."""

    def __init__(self, box: DemoBox) -> None:
        super().__init__()
        self._box = box

    def request(self, method, url, headers, body, timeout):
        self._box.calls.append(url.rsplit("/api/v1", 1)[-1])
        if self._box.down:
            from unisemble_client.errors import TransportError
            raise TransportError("demo box switched off")
        return super().request(method, url, headers, body, timeout)


def build_transport(box: Optional[DemoBox] = None) -> FakeTransport:
    box = box or DemoBox()
    t = _DemoTransport(box)
    for path, fn in box.handlers().items():
        t.handle("POST", "/api/v1" + path, fn)
    return t


def build_client(box: Optional[DemoBox] = None, *, url: str = "http://demo.local", key: str = DEFAULT_KEY) -> UnisembleClient:
    """A client backed by the in-memory demo box."""
    return UnisembleClient(url, key, transport=build_transport(box or DemoBox()))
