# UnisemBLE: Reference Station App (DEMO)

> **This is a reference / demo, not the production station app.** The production
> Windows station application is Unisem's deliverable. This reference exists so the
> system can be walked end to end, and so Unisem has a working example of driving the
> box through the `unisemble_client` SDK. Do not deploy it on a production floor.

It runs a station's shift through the SDK: log in (including the forced PIN change),
ask for blocks with the **Request block** and **Promote** buttons, run trays
(programming and testing are simulated), **report each finished tray once**, handle
rejected modules and holds, have a supervisor clear a hold at the station, and log
out. It talks to an in-memory demo
box by default, so it needs no backend and no hardware.

## Layout

| File | Role |
|---|---|
| `reference/station_core.py` | The flow, with no GUI, driven through the SDK. |
| `reference/demo_server.py`  | An in-memory demo box behind the SDK's test transport. |
| `reference/app.py`          | A thin Tkinter screen over the flow. |
| `reference/smoke.py`        | A scripted walk of the flow (no GUI, no pytest). |
| `reference/tests/`          | pytest suite: the flow, the example script, the smoke walk. |
| `examples/jig_cycle.py`     | The developer guide's step-by-step walkthrough as a script. `python examples/jig_cycle.py --demo`. |

## What the demo leaves out

- **Durable saved state.** The reference can write its state to a JSON file
  (`StationSession(..., state_file=...)`); `examples/jig_cycle.py` keeps it in memory.
  A production station saves the block position to disk before programming each tray.
- **A worker thread for `report()`.** The demo reports on the main thread, so the
  client is never busy when the next tray starts. A production station usually reports
  on a worker thread and keeps finished modules while the client is busy.
- **Automatic blocks.** Blocks move only when the operator presses a button. The
  first **Request block** gives the current block, the second the reserve; with both
  held the box is still asked and its refusal is shown. **Promote** makes the reserve
  the current block; if the box does not answer, the error is shown and the operator
  presses it again. A production station requests the reserve and promotes on its own
  (see the developer guide).
- **Real hardware.** `program()` and `test()` are simulations.

## Python version

Python 3.9 or newer. On a Mac, use `python3.11` (or newer): the system `python3` ships
a Tk that does not render the GUI.

## Run the tests (headless, no hardware)

```bash
cd unisemble-sdk-handover-<version>
python3.11 -m venv .venv && . .venv/bin/activate   # off a Mac: any python3 >= 3.9
pip install pytest
cd unisem-station-src
pytest reference/tests/ -v
```

`reference/tests/conftest.py` puts this package and the SDK `src/` on the path, so
neither needs installing.

## Run the scripted walk (no GUI)

```bash
cd unisemble-sdk-handover-<version>/unisem-station-src
PYTHONPATH=.:../client-python/src python -m reference.smoke
PYTHONPATH=.:../client-python/src python examples/jig_cycle.py --demo
```

## Run the GUI

On a desktop session, with the virtual environment from the tests step active:

```bash
cd unisemble-sdk-handover-<version>/unisem-station-src
PYTHONPATH=.:../client-python/src python -m reference.app
```

The demo logins are pre-filled. **Log in** → **Request block** (size 1000 to 20000,
default 1000) → type the **Batch ID** (e.g. `S5A01`; every module reported carries it) → **Run tray** (tick "Slot 1 fails its
test" to report a failed module) → type a QR from the log and press **Re-program QR**
to see a re-programmed module. The Blocks panel shows the current block (id, first
to last address, next address, addresses left) and the reserve (id, first to last
address). When the current block has no addresses left for a tray, press **Request
block** for a reserve, then **Promote**. The supervisor's phone is pre-filled on the hold panel;
the demo supervisor PIN is `246810`.

## Pointing at the real box

Type the box URL and station key in the top panel and press **Configure**. The URL is
the "Workstation app (SDK base_url)" line on the box installer's finish page; the
station key is issued on the box console. In code, only the client changes:

```python
from unisemble_client import UnisembleClient
client = UnisembleClient("http://<box-host>:3001", "<station-key>")
```

The rules a production station application keeps are in
[STATION-APP-REQUIREMENTS.md](../docs/STATION-APP-REQUIREMENTS.md).
