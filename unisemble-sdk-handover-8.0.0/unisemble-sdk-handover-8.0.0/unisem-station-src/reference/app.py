"""Tkinter screen for the reference station app: a thin renderer over station_core.

    python -m reference.app          (from unisem-station-src/)

It collects input (box URL and key, phone and PIN, the block size and the Request
block / Promote buttons, the tray buttons, the supervisor's phone and PIN on the
hold screen) and shows whatever StationState the
flow hands back. It makes no decision of its own. An empty URL or "demo" runs
against the in-memory demo box.
"""
from __future__ import annotations

import json
import urllib.request
from typing import Optional

from unisemble_client import UnisembleClient

from .demo_server import (
    DEFAULT_KEY,
    DEFAULT_MASTER_RANGE,
    DEMO_OPERATOR_PHONE,
    DEMO_OPERATOR_PIN,
    DEMO_SUPERVISOR_PHONE,
    DemoBox,
    build_client,
)
from .station_core import DEFAULT_BLOCK_SIZE, Phase, StationSession, StationState

DEFAULT_BOX_URL = "demo"

BOX_VIEW_UNAVAILABLE = "Box view: unavailable"

BAD_URL_MESSAGE = "That address isn't valid. Use http://<box-address>:<port>"
NOT_CONFIGURED = "Not connected to a box. Fix the box URL and press Configure."


# Internal reference-app helper; not part of the supported API; may change.
# Asks the box what it holds for this station (GET /station/status) so the screen
# can show it next to the app's own blocks. Display only: the app never programs
# from a block it did not request and save itself.
def fetch_box_view(box_url: str, key: str, *, timeout: float = 3.0, opener=urllib.request.urlopen) -> Optional[dict]:
    """The box's status reply as a dict, or None if it could not be read."""
    req = urllib.request.Request(box_url.rstrip("/") + "/api/v1/station/status",
                                 headers={"Authorization": f"Bearer {key}", "Accept": "application/json"})
    try:
        with opener(req, timeout=timeout) as resp:
            view = json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None
    return view if isinstance(view, dict) else None


def box_view_text(view: Optional[dict]) -> str:
    """One read-only line: the box's current block, reserve block and active holds."""
    if view is None:
        return BOX_VIEW_UNAVAILABLE
    o, r = view.get("open_block"), view.get("reserve_block")
    cur = (f"current {o['block_id']}   {o['range_start']} \u2013 {o['range_end']}   {o.get('remaining')} left"
           if o else "current none")
    res = f"reserve {r['block_id']}   {r['range_start']} \u2013 {r['range_end']}" if r else "reserve none"
    return f"Box view (read-only): {cur}   |   {res}   |   active holds {view.get('active_holds', 0)}"


_NOT_CONFIGURED_COLOUR = "#475569"

_PHASE_COLOUR = {
    Phase.LOGGED_OUT: "#334155",
    Phase.CHANGE_PIN: "#7c5e10",
    Phase.READY: "#166534",
    Phase.ON_HOLD: "#7f1d1d",
    Phase.STOPPED: "#7f1d1d",
}


class StationApp:
    def __init__(self, root) -> None:
        import tkinter as tk

        self.tk = tk
        self.root = root
        root.title("UnisemBLE reference station (demo)")
        self.session: Optional[StationSession] = None
        self.demo_box: Optional[DemoBox] = None

        cfg = tk.Frame(root, padx=8, pady=6)
        cfg.pack(fill="x")
        self.url = self._entry(cfg, "Box URL", DEFAULT_BOX_URL, 0)
        # The URL error sits directly under the URL field and wraps to the field's
        # width, so a long message never widens the window. Hidden when there is none.
        self.url_error_row = tk.Frame(cfg)
        self.url_error_row.grid(row=1, column=1, sticky="w")
        self.url_error = tk.Label(self.url_error_row, text="", fg="#b91c1c", anchor="w", justify="left",
                                  wraplength=260)
        self.url_error.pack(anchor="w")
        self.url_error_detail = tk.Label(self.url_error_row, text="", fg="#64748b", anchor="w", justify="left",
                                         wraplength=260, font=("Helvetica", 9))
        self.url_error_detail.pack(anchor="w")
        self.url_error_row.grid_remove()
        self.key = self._entry(cfg, "Station key", DEFAULT_KEY, 2)
        self.master = self._entry(cfg, "Master range", DEFAULT_MASTER_RANGE, 3)
        tk.Button(cfg, text="Configure", command=self._configure).grid(row=0, column=2, rowspan=4, padx=6)

        self.banner = tk.Label(root, text="", fg="white", font=("Helvetica", 14, "bold"), pady=8)
        self.banner.pack(fill="x")

        who = tk.LabelFrame(root, text="Operator", padx=8, pady=6)
        who.pack(fill="x", padx=8)
        self.phone = self._entry(who, "Phone", DEMO_OPERATOR_PHONE, 0)
        self.pin = self._entry(who, "PIN", DEMO_OPERATOR_PIN, 1, show="*")
        self.new_pin = self._entry(who, "New PIN", "", 2, show="*")
        row = tk.Frame(who)
        row.grid(row=3, column=0, columnspan=3, sticky="w")
        for text, cmd in (("Log in", self._login), ("Change PIN", self._change_pin), ("Log out", self._logout)):
            tk.Button(row, text=text, command=cmd).pack(side="left", padx=2)

        blocks = tk.LabelFrame(root, text="Blocks", padx=8, pady=6)
        blocks.pack(fill="x", padx=8, pady=4)
        self.block_size = self._entry(blocks, "Block size", str(DEFAULT_BLOCK_SIZE), 0)
        tk.Button(blocks, text="Request block", command=self._request_block).grid(row=0, column=2, padx=2)
        self.promote = tk.Button(blocks, text="Promote", command=self._promote)
        self.promote.grid(row=0, column=3, padx=2)
        self.current = tk.Label(blocks, justify="left", anchor="w")
        self.current.grid(row=1, column=0, columnspan=4, sticky="w")
        self.reserve = tk.Label(blocks, justify="left", anchor="w")
        self.reserve.grid(row=2, column=0, columnspan=4, sticky="w")
        self.box_view = tk.Label(blocks, justify="left", anchor="w", fg="#475569", text=BOX_VIEW_UNAVAILABLE)
        self.box_view.grid(row=3, column=0, columnspan=4, sticky="w")

        line = tk.LabelFrame(root, text="Line", padx=8, pady=6)
        line.pack(fill="x", padx=8, pady=4)
        tk.Label(line, text="Batch ID").pack(side="left")
        self.batch = tk.Entry(line, width=10)
        self.batch.pack(side="left", padx=4)
        self.fail_one = tk.BooleanVar(value=False)
        tk.Checkbutton(line, text="Slot 1 fails its test", variable=self.fail_one).pack(side="left")
        tk.Button(line, text="Run tray", command=self._run_tray).pack(side="left", padx=4)
        self.reprog_qr = tk.Entry(line, width=14)
        self.reprog_qr.pack(side="left", padx=4)
        tk.Button(line, text="Re-program QR", command=self._reprogram).pack(side="left")

        rep = tk.LabelFrame(root, text="Repeated QR (supervisor)", padx=8, pady=6)
        rep.pack(fill="x", padx=8)
        tk.Label(rep, text="QR").pack(side="left")
        self.repeated_qr = tk.Entry(rep, width=14)
        self.repeated_qr.pack(side="left", padx=4)
        tk.Button(rep, text="Was re-programmed", command=lambda: self._answer_repeated(True)).pack(side="left", padx=2)
        tk.Button(rep, text="Supplier duplicate", command=lambda: self._answer_repeated(False)).pack(side="left", padx=2)

        hold = tk.LabelFrame(root, text="Hold (supervisor)", padx=8, pady=6)
        hold.pack(fill="x", padx=8)
        self.sup_phone = self._entry(hold, "Phone", DEMO_SUPERVISOR_PHONE, 0)
        self.sup_pin = self._entry(hold, "PIN", "", 1, show="*")
        tk.Button(hold, text="Clear hold", command=self._clear_hold).grid(row=0, column=2, rowspan=2, padx=6)

        self.status = tk.Label(root, text="", justify="left", anchor="w", padx=8)
        self.status.pack(fill="x")
        self.log = tk.Text(root, height=14, width=100, state="disabled")
        self.log.pack(fill="both", expand=True, padx=8, pady=6)
        self._configure()

    def _entry(self, parent, label: str, value: str, row: int, show: str = ""):
        self.tk.Label(parent, text=label).grid(row=row, column=0, sticky="w")
        e = self.tk.Entry(parent, width=32, show=show)
        e.insert(0, value)
        e.grid(row=row, column=1, sticky="w")
        return e

    def _configure(self) -> None:
        url = self.url.get().strip()
        if url.lower() in ("", "demo"):
            self.demo_box = DemoBox(self.master.get().strip())
            client = build_client(self.demo_box, key=self.key.get().strip())
        else:
            try:
                client = UnisembleClient(url, self.key.get().strip())
            except ValueError as e:  # a mistyped box URL: say so under the field
                self._show_url_error(str(e))
                # Drop the previous box too: the screen must not keep working against
                # box A while the field shows a bad address for box B.
                self.session = None
                self.demo_box = None
                self._render_not_configured()
                return
            self.demo_box = None
        self._show_url_error(None)
        self.session = StationSession(client, self.master.get().strip(), on_change=self._render)
        self._render(self.session.state)
        self._refresh_box_view()

    def _show_url_error(self, detail: Optional[str]) -> None:
        """Plain message under the URL field, the SDK's wording in small text below it."""
        self.url_error.config(text=BAD_URL_MESSAGE if detail else "")
        self.url_error_detail.config(text=detail or "")
        if detail:
            self.url_error_row.grid()
        else:
            self.url_error_row.grid_remove()

    def _render_not_configured(self) -> None:
        self.banner.config(text=f"NOT CONFIGURED: {NOT_CONFIGURED}", bg=_NOT_CONFIGURED_COLOUR)
        self.current.config(text="Current block: none")
        self.reserve.config(text="Reserve block: none")
        self.promote.config(state="disabled")
        self.box_view.config(text=BOX_VIEW_UNAVAILABLE)
        self.status.config(text="")

    def _configured(self) -> bool:
        """False (and say so) when no box is configured; every action button checks this."""
        if self.session is None:
            self._render_not_configured()
            return False
        return True

    def _refresh_box_view(self) -> None:
        """Re-read the box's view (a real box only; the demo box has none)."""
        view = None if self.demo_box else fetch_box_view(self.url.get().strip(), self.key.get().strip())
        self.box_view.config(text=box_view_text(view))

    def _login(self) -> None:
        if not self._configured():
            return
        self.session.login(self.phone.get().strip(), self.pin.get().strip())
        self._refresh_box_view()

    def _change_pin(self) -> None:
        if not self._configured():
            return
        current = None if self.session.state.phase is Phase.CHANGE_PIN else self.pin.get().strip()
        self.session.change_pin(self.new_pin.get().strip(), current)

    def _logout(self) -> None:
        if not self._configured():
            return
        self.session.logout()

    def _request_block(self) -> None:
        if not self._configured():
            return
        size = self.block_size.get().strip()
        self.session.request_block(int(size) if size.isdigit() else 0)
        self._refresh_box_view()

    def _promote(self) -> None:
        if not self._configured():
            return
        self.session.promote()
        self._refresh_box_view()

    def _run_tray(self) -> None:
        if not self._configured():
            return
        if not self.session.set_batch(self.batch.get()):
            return self._render(self.session.state)
        self.session.run_tray(failing=[0] if self.fail_one.get() else [])
        self._render(self.session.state)
        self._refresh_box_view()

    def _reprogram(self) -> None:
        if not self._configured():
            return
        if not self.session.set_batch(self.batch.get()):
            return self._render(self.session.state)
        self.session.reprogram(self.reprog_qr.get().strip())
        self._render(self.session.state)

    def _answer_repeated(self, reprogrammed: bool) -> None:
        if not self._configured():
            return
        self.session.answer_repeated_qr(self.repeated_qr.get().strip(), reprogrammed)
        self._render(self.session.state)

    def _clear_hold(self) -> None:
        if not self._configured():
            return
        self.session.clear_hold(self.sup_phone.get().strip(), self.sup_pin.get().strip())
        self.sup_pin.delete(0, "end")

    def _render(self, s: StationState) -> None:
        self.banner.config(text=f"{s.phase.value.upper()}: {s.message}", bg=_PHASE_COLOUR[s.phase])
        c, r = s.current, s.reserve
        self.current.config(text=f"Current block: {c.block_id}   {c.first_mac} \u2013 {c.last_mac}   "
                                 f"next {s.next_mac() or '-'}   {s.remaining()} addresses left" if c else "Current block: none")
        self.reserve.config(text=f"Reserve block: {r.block_id}   {r.first_mac} \u2013 {r.last_mac}" if r else "Reserve block: none")
        self.promote.config(state="normal" if r else "disabled")
        self.status.config(text=f"Operator: {s.operator or '-'}   waiting to report: {len(s.pending)}   trays: {s.trays_done}")
        self.log.config(state="normal")
        self.log.delete("1.0", "end")
        self.log.insert("end", "\n".join(s.log[-200:]))
        self.log.see("end")
        self.log.config(state="disabled")


def main() -> None:
    import tkinter as tk

    root = tk.Tk()
    StationApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
