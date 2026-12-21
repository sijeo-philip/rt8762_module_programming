# Station App — Developer Guide

A map of the Station App source code: what each part does, how a tray moves
through the code from the first button press to the box report, and where to
look when something goes wrong.

**Companion document:** [developer_api_reference.md](developer_api_reference.md)
lists every module, class and function with its signature, docstring and a
link to its exact line. It is generated from the code
(`python scripts/gen_api_reference.py`), so it is always current. This guide
explains the *why* and the *flow*; the reference answers *"what is the exact
name and where is it"*.

---

## Contents

1. [How to read this guide](#1-how-to-read-this-guide)
2. [What the application does](#2-what-the-application-does)
3. [Technology and repository layout](#3-technology-and-repository-layout)
4. [Architecture: the layers and the rules between them](#4-architecture-the-layers-and-the-rules-between-them)
5. [Startup: from double-click to the login screen](#5-startup-from-double-click-to-the-login-screen)
6. [Configuration (.env)](#6-configuration-env)
7. [Threading model](#7-threading-model)
8. [The production workflow (the heart of the app)](#8-the-production-workflow-the-heart-of-the-app)
9. [Stage by stage: the algorithms](#9-stage-by-stage-the-algorithms)
10. [Retry, restart, abort](#10-retry-restart-abort)
11. [MAC addresses: lifecycle, box blocks, reservation](#11-mac-addresses-lifecycle-box-blocks-reservation)
12. [The box: logins, blocks, reports, holds](#12-the-box-logins-blocks-reports-holds)
13. [Golden Rig: binding, TLS, reconnect](#13-golden-rig-binding-tls-reconnect)
14. [Access control and production sessions](#14-access-control-and-production-sessions)
15. [The READY gate](#15-the-ready-gate)
16. [Persistence: database, events, outbox, recovery](#16-persistence-database-events-outbox-recovery)
17. [User interface map](#17-user-interface-map)
18. [Logs: what is written where](#18-logs-what-is-written-where)
19. [Troubleshooting map: symptom → code](#19-troubleshooting-map-symptom--code)
20. [Testing and simulation](#20-testing-and-simulation)
21. [Building and releasing](#21-building-and-releasing)
22. [Recipes: common changes](#22-recipes-common-changes)
23. [Glossary](#23-glossary)

---

## 1. How to read this guide

- **New to the code?** Read sections 2–8 in order, then skim 9. That is enough
  to find your way around.
- **Fixing a problem on the line?** Go straight to
  [section 19](#19-troubleshooting-map-symptom--code): it maps symptoms to the
  file, function and log line to check.
- **Changing behaviour?** Read the section for that area, then
  [section 22](#22-recipes-common-changes) and run the tests ([section 20](#20-testing-and-simulation)).

Conventions used below:

| Notation | Meaning |
|---|---|
| `ProductionController.advance()` | A method; find its line in the API reference. |
| [production.py](../src/stationapp/services/production.py) | A link to the file. |
| `STOCK_PROGRAMMING` | A state or enum value as written in the code. |
| **RUN RF TEST** | A button or text the operator sees. |
| *tray* = *batch* | One load of the jig (4 or 8 modules). The code says `Batch`; operators say tray. |
| *DUT* = *module* | Device under test: one BLE module in one jig slot. |

---

## 2. What the application does

Station App runs on the production PC beside a programming jig. For every
tray of BLE modules it:

1. programs **Stock firmware** with a MAC address (MPCLI over USB-serial),
2. reads the MAC back to verify it,
3. has the **Golden Rig** (a separate PC with a reference BLE module) check
   over the network that each module transmits with the right MAC (**RF test**),
4. in **Stock + Pricol** mode: programs **Pricol firmware** with the
   permanent MAC, reads it back, and runs the **PRICOLAPP / PRICOLDFU**
   functional tests over the module's UART,
5. binds each module's **QR code** to its MAC,
6. commits the tray with a **Batch Code** and reports it to the **box**
   (the site server) for traceability.

```
   Box (site server, LAN)                Station PC + jig                     Golden Rig (LAN/WiFi)
  ┌──────────────────────┐   HTTPS   ┌───────────────────────────┐  TLS    ┌──────────────────────┐
  │ users (phone + PIN)  │◄─────────►│ Station App (this code)   │◄───────►│ reference BLE module │
  │ MAC blocks           │  SDK      │  ├─ MPCLI.exe  ──USB──►   │ JSON    │ scans for each DUT's │
  │ module reports       │           │  │   jig slots 1..8 (COM) │ frames  │ MAC, reports RSSI    │
  │ holds                │           │  ├─ UART (functional test)│         └──────────────────────┘
  └──────────────────────┘           │  └─ USB QR scanner        │
                                     └───────────────────────────┘
```

Two programming modes exist (`ProgrammingMode` in
[batch.py](../src/stationapp/domain/batch.py)):

| Mode | Stock MAC | Final MAC reported to the box | Extra stages |
|---|---|---|---|
| `STOCK_ONLY` | from a box block | the Stock MAC | — |
| `STOCK_AND_PRICOL` | **temporary** per-slot MAC (never reported) | the Pricol MAC from a box block | Pricol programming, readback, APP test, DFU test |

---

## 3. Technology and repository layout

| Area | Technology |
|---|---|
| Language | Python 3.11+ (type hints, dataclasses, `Protocol`s) |
| UI | PyQt6 |
| Configuration | pydantic-settings (`.env` file) |
| Database | SQLite through SQLAlchemy 2.x, migrations by Alembic |
| Box client | `unisemble_client` SDK (version 8.0) |
| Programming tool | Realtek **MPCLI** (external `.exe`, run as a subprocess) |
| Serial / UART | pyserial |
| Golden Rig link | TCP + TLS 1.2+, length-prefixed JSON frames |
| Tests | pytest + pytest-qt |
| Packaging | PyInstaller + Inno Setup |

```
StationApp/
├─ src/stationapp/          the application (sections 4-17)
│  ├─ __main__.py           entry point: main()
│  ├─ bootstrap.py          builds and wires every service (AppContext)
│  ├─ config.py             Settings (.env)
│  ├─ logging_setup.py      log files
│  ├─ domain/               pure business rules - no I/O, no Qt
│  ├─ services/             use cases: production, readiness, box, access...
│  ├─ data/                 SQLAlchemy models + repositories
│  ├─ drivers/              MPCLI, serial, Pricol UART test, box SDK, QR scanner
│  ├─ infrastructure/       Golden Rig network transport (TLS, mDNS)
│  ├─ concurrency/          Qt worker threads, cancellation
│  ├─ ui/                   main window, panels, dialogs
│  ├─ bench/                engineering bench tool (separate window)
│  └─ tools/                Golden Rig certificate tool
├─ alembic/                 database migrations (versions/)
├─ tests/unit, tests/integration
├─ scripts/                 bench and diagnostic scripts (not shipped logic)
├─ packaging/               installer build (build_installer.ps1, .spec, .iss)
└─ docs/                    guides (operators, box, rig, this guide)
```

---

## 4. Architecture: the layers and the rules between them

```
          ┌──────────────────────────────────────────────────────────┐
          │ ui/            PyQt widgets: show snapshots, send commands │
          └───────────────┬──────────────────────────────────────────┘
                          │ calls (on worker threads for slow work)
          ┌───────────────▼──────────────────────────────────────────┐
          │ services/      ProductionController, readiness, access,  │
          │                box blocks/reports, Golden Rig service... │
          └──────┬───────────────────┬──────────────────────┬────────┘
                 │ mutates           │ persists             │ talks to hardware/network
          ┌──────▼──────┐     ┌──────▼──────┐      ┌────────▼─────────────────────┐
          │ domain/     │     │ data/       │      │ drivers/  +  infrastructure/ │
          │ Batch, Slot │     │ SQLAlchemy  │      │ MPCLI, serial, box SDK, TLS  │
          │ MAC rules   │     │ repositories│      └──────────────────────────────┘
          └─────────────┘     └─────────────┘
```

Rules that keep the code testable — keep to them when you change things:

1. **`domain/` never does I/O.** `Batch`, `JigSlot` and `AllocatedMac` only
   check rules and change state. An illegal step raises a `DomainError`
   (for example `InvalidBatchTransition`). This is why most rules can be
   unit tested without a jig.
2. **The UI never decides what may happen next.** It asks
   `ProductionController.snapshot()` what to show and calls `start_batch()`,
   `advance()`, `scan_qr()`, `retry_failed()`, `release_batch()`. Every rule
   is enforced again inside the controller, so a stale enabled button cannot
   skip a step.
3. **Services depend on `Protocol`s, not concrete classes.** For example
   `ProductionController` needs a `SlotProgrammer`, an `RfTester`, a
   `FunctionalTester` and a `ProductionStore`
   ([production.py](../src/stationapp/services/production.py), top of file).
   Real hardware and the simulators in
   [simulation.py](../src/stationapp/services/simulation.py) both satisfy them.
4. **`bootstrap.py` is the only place that wires concrete classes together.**
   There are no module-level globals holding state; everything travels in
   `AppContext`.

---

## 5. Startup: from double-click to the login screen

```
StationApp.exe / python -m stationapp
        │
        ▼
__main__.main()                                      src/stationapp/__main__.py
        │  bootstrap() BEFORE QApplication: a bad .env prints FATAL and exits 2
        ▼
bootstrap.bootstrap()                                 src/stationapp/bootstrap.py
  1. get_settings()               read + validate .env (pydantic)       config.py
  2. setup_logging()              stationapp.log + stationapp_timing.log logging_setup.py
  3. SlotBindingService           jig slot ↔ COM port file (serial_bindings.json)
  4. _prepare_database()
       ├─ upgrade_to_head()       Alembic migrations                    data/schema.py
       └─ RecoveryRepository.recover_uncertain_programming()
                                  MACs left in PROGRAMMING → HOLD (quarantine)
  5. _build_box()                 BoxGateway (real) or DemoBox; BoxBlockService;
                                  BoxReportService + BoxReportScheduler
  6. _build_access()              BoxAuthenticationService, StationAccessService,
                                  GoldenRigConfigurationService, JigConfigurationService
  7. _build_production_settings() Supervisor settings (mode, firmware, ranges, block size)
  8. _connect_box_blocks()        blocks read ranges/size from production settings
  9. BatchCodeService
 10. _build_production()          real or simulated programmer / rig / functional tester,
                                  StationReadinessService, ProductionController
 11. _wire_box_reports()          commit → report; login → report queued trays
        │  returns AppContext (frozen dataclass of every service)
        ▼
QApplication → MainWindow(context)                     ui/main_window.py
        ├─ builds tabs (Production, settings, configuration, records, status)
        ├─ ProductionPanel.check_station(top_up=True)  first READY check
        ├─ timers: health 30 s, serial topology 5 s, inactivity 15 s
        └─ shows the login page until someone logs in
```

**If the app does not start:** the reason is printed as `FATAL: ...` on the
console and written to `logs/stationapp.log`. Typical causes are a missing
`STATION_ID`/`JIG_ID`, an invalid value in `.env`, or a database migration
error.

---

## 6. Configuration (.env)

All settings are fields of `Settings` in [config.py](../src/stationapp/config.py).
The field name in upper case is the `.env` key. The installed station's
template is [packaging/station.env.template](../packaging/station.env.template).

| Key | Default | What it controls |
|---|---|---|
| `STATION_ID`, `JIG_ID` | — (required) | Identity written into every record. |
| `JIG_POSITIONS` | 8 | 4 or 8 slots. |
| `DATABASE_URL` | `sqlite:///./data/station.db` | Local database. |
| `LOG_DIR`, `LOG_LEVEL` | `./logs`, INFO | Log files. |
| `MPCLI_PATH` | — | `mpcli.exe`. |
| `MPCLI_SINGLE_SESSION` | true | One MPCLI command per module: `[-E] -P img -x MAC -I -r` (erase, flash, MAC, readback). |
| `MPCLI_TWO_STEP` | true | Only when single session is off: erase, flash, settle, write MAC as separate runs. |
| `MPCLI_MAX_PARALLEL` | 4 | At most this many MPCLI processes at once (all 8 together caused "module did not answer"). |
| `MPCLI_CHIP_ERASE` | full | `full` (-E) / `keep_first_4k` (-C) / `none`. The per-tray **Chip erase** box can switch it off. |
| `MPCLI_PROGRAMMING_TIMEOUT_SECONDS` | 90 | Kill MPCLI after this. |
| `PRICOL_UART_BAUDRATE`, `PRICOL_RESPONSE_TIMEOUT_SECONDS`, `PRICOL_RESET_WAIT_SECONDS`, `PRICOL_START_MESSAGE`, `PRICOL_UART_DTR/RTS` | | Functional test over UART. |
| `TEMP_STOCK_MAC_BASE` | built-in list | Temporary Stock MAC of slot N = base + N − 1 (Stock + Pricol mode). |
| `MAC_CACHE_THRESHOLD` | 64 | Fetch the reserve block when the current block has fewer left. |
| `QR_CODE_LENGTH`, `QR_HEX_ONLY`, `QR_DEBOUNCE_MS`, `QR_SCANNER_HID_POS`, `QR_PATTERN` | | QR scanner parsing. |
| `INACTIVITY_TIMEOUT_MINUTES` | 15 | Logins end after this long without input. |
| `BOX_URL`, `BOX_STATION_KEY` | — | Box connection. Both set = "stage two" (production). |
| `BOX_REPORT_RETRY_SECONDS` | 60 | Retry interval for unreported trays. |
| `AUTH_MODE` | server | `test` = in-memory demo box with demo users (never on a production station). |
| `GOLDEN_RIG_CA_CERTIFICATE`, `GOLDEN_RIG_INVENTORY`, `GOLDEN_RIG_CANDIDATES` | | Rig trust and discovery. |
| `SIMULATION_MODE`, `SIMULATION_FAILURES`, `SIMULATION_DELAY_SECONDS` | false | Replace all hardware by simulators ([section 20](#20-testing-and-simulation)). |

Settings a **Supervisor** changes in the UI (mode, firmware paths, enabled
slots, box master ranges, block size) are *not* in `.env`; they live in the
database (`ProductionSettingsService`,
[production_settings.py](../src/stationapp/services/production_settings.py)).

---

## 7. Threading model

The UI must never freeze while MPCLI or the rig works. Three levels of threads:

```
Qt GUI thread ─────────────────────────────────────────────────────────────►
   │ button press
   │ OperationManager.start(operation)            concurrency/manager.py
   ▼
Worker QThread  "production-advance"  ── ProductionController.advance() ──►
   │                                      (blocks for the whole stage)
   │ _parallel(slots, run)  ThreadPoolExecutor, one thread per slot
   ├─► slot-1  MpCliProcessRunner.run()  ── waits for a permit (MPCLI_MAX_PARALLEL)
   ├─► slot-2       │                         then Popen(mpcli.exe ...)
   ├─► ...          │                         2 reader threads drain stdout/stderr
   └─► slot-8       ▼
```

Key points:

- **One lock** (`ProductionController._lock`) guards every change of the
  `Batch`. Slot threads do the slow external call *outside* the lock and take
  it only to record the result. `snapshot()` takes the lock briefly, so the
  GUI always sees a consistent picture.
- **GUI updates are signals, not calls.** The controller calls its listeners
  from worker threads; `ProductionPanel` turns them into a *queued* Qt signal
  so `render()` runs on the GUI thread.
- **Cancellation** is cooperative: `CancellationToken`
  ([cancellation.py](../src/stationapp/concurrency/cancellation.py)) is checked
  by the process runner, the rig transport and the serial reader. Cancelling
  kills the MPCLI child process; it never kills a Python thread.
- **The Golden Rig lock** (`golden_rig_exchange` in
  [golden_rig_lock.py](../src/stationapp/services/golden_rig_lock.py)) allows
  one conversation with the rig at a time per station (RF test, RF retry or
  the READY probe).
- **The MPCLI limiter** is a `BoundedSemaphore` shared by every
  `MpCliProcessRunner` (created in `bootstrap._mpcli_programmer_factory`).

---

## 8. The production workflow (the heart of the app)

### 8.1 Who does what

| Piece | File | Responsibility |
|---|---|---|
| `Batch` | [domain/batch.py](../src/stationapp/domain/batch.py) | Tray state machine (`BatchState`), which slots take part, retry rules, final dispositions. |
| `JigSlot` | [domain/slot.py](../src/stationapp/domain/slot.py) | One module's state (`DeviceState`), its MAC records, QR, test results. |
| `AllocatedMac` | [domain/mac.py](../src/stationapp/domain/mac.py) | One MAC's lifecycle (`MacStatus`). |
| `ProductionController` | [services/production.py](../src/stationapp/services/production.py) | Runs stages, calls hardware, persists after every step. |
| `WorkflowService` | [services/workflow.py](../src/stationapp/services/workflow.py) | Turns a `BatchState` into the headline, instruction and button label the operator sees. |
| `ProductionPanel` | [ui/widgets/production_panel.py](../src/stationapp/ui/widgets/production_panel.py) | Shows the snapshot; the big button calls the controller. |

### 8.2 The one big button

```
ProductionPanel._on_primary()
   ├─ no batch yet ...................... _start_batch() → controller.start_batch(...)
   ├─ batch finished or aborted ......... _release_batch() → controller.release_batch()
   └─ otherwise ......................... _run_advance()  → worker thread:
                                                             controller.advance(token)
```

`advance()` does exactly two things:

1. **`_advance()`** performs the operator's confirmation for the current state
   (e.g. "modules are now in boot mode"), and
2. **`_run_automatic()`** runs automatic stages in a loop until the tray needs
   the operator again.

### 8.3 Batch state machine

States in `BatchState`. **[Op]** = waits for the operator's button press.
*Auto* = run by `_run_automatic()` without a press.

```
start_batch()
   CREATED → PORT_BINDING → PORTS_BOUND → STOCK_MACS_RESERVED [Op: PROGRAM STOCK FIRMWARE]
                                                     │ request_stock_program_mode()
                                                     ▼
                                     AWAITING_STOCK_PROGRAM_MODE [Op: confirm boot mode]
                                                     │ confirm_stock_program_mode()
                                                     ▼
   Auto  STOCK_PROGRAMMING ──_program_stage()──► STOCK_PROGRAMMED ──_readback_stage()──►
                                                     │
                                                     ▼
                                     STOCK_READBACK_VERIFIED [Op: RUN RF TEST]   ◄── RETRY FAILED (Stock) here
                                                     │ (AWAITING_STOCK_RF_MODE)
                                                     ▼
   Auto  STOCK_RF_TESTING ──_rf_stage()──► STOCK_RF_CONFIRMED ──_after_rf()──┐
                                                                             │
          ┌──────────── STOCK_ONLY ──────────────────────────────────────────┤
          │                                                                  │ STOCK_AND_PRICOL
          ▼                                                                  ▼
      QR_SCANNING                                   PRICOL_MACS_RESERVED [Op: PROGRAM PRICOL FIRMWARE]
                                                         ◄── RETRY FAILED (RF) here
                                                     │ (AWAITING_PRICOL_PROGRAM_MODE)
                                                     ▼
   Auto  PRICOL_PROGRAMMING ──► PRICOL_PROGRAMMED ──► PRICOL_READBACK_VERIFIED [Op: RUN APP TEST]
                                                         ◄── RETRY FAILED (Pricol) here
                                                     │ (AWAITING_FUNCTIONAL_TEST_MODE, AWAITING_PRICOLAPP_RESET)
                                                     ▼
   Auto  PRICOLAPP_TESTING ──_functional_stage(dfu=False)──► AWAITING_PRICOLDFU_RESET [Op: RUN DFU TEST]
                                                         ◄── RETRY FAILED (APP) here
                                                     ▼
   Auto  PRICOLDFU_TESTING ──_functional_stage(dfu=True)──► FUNCTIONAL_TEST_COMPLETE ──► QR_SCANNING
                                                                                          ◄── RETRY FAILED (DFU / RF in Stock only)
   QR_SCANNING  ──scan_qr() for each module, in slot order──►  QR_BOUND
                                                                    │ Auto (panel, after the last scan):
                                                                    │ _complete_tray() → advance() → _finalise()
                                                                    ▼  [Op: COMPLETE BATCH only to retry a failure]
                                   COMMITTED → UPLOAD_PENDING  (outbox row; box report sent at once)
                                                                    │ panel waits ≤ 25 s for the box's answer,
                                                                    │ then Auto release_batch()
                                                                    ▼
                                                               (no batch) → START

Any state ── abort_batch() ──► ABORTED        Any state ── restart_batch() ──► STOCK_MACS_RESERVED
```

If **every** module fails at a stage, the batch goes straight to
`QR_SCANNING` (`begin_qr_scanning_without_survivors()`): failed modules still
get their QR scanned so they are traceable.

### 8.4 Module (slot) states

`DeviceState` in [slot.py](../src/stationapp/domain/slot.py):

```
EMPTY → PORT_BOUND → STOCK_MAC_RESERVED → STOCK_PROGRAMMING → STOCK_PROGRAMMED
      → STOCK_READBACK_VERIFIED → STOCK_RF_CONFIRMED
      → PRICOL_MAC_RESERVED → PRICOL_PROGRAMMING → PRICOL_PROGRAMMED → PRICOL_MAC_CONFIRMED
      → FUNCTIONAL_TEST_PASSED / FUNCTIONAL_TEST_FAILED
      → QR_BOUND
any step that cannot be trusted → HOLD (with hold_reason)
```

At commit each occupied slot gets a `SlotDisposition`: `PASS`, `FAIL`,
`HOLD`, or `EMPTY` (`Batch.disposition_for()`).

---

## 9. Stage by stage: the algorithms

### 9.1 START — `ProductionController.start_batch()`

```
start_batch(occupied, ports, mode, firmware, chip_erase)
 1. refuse if a step is running or the previous tray is not finished
 2. require_production_access()    → (session_id, operator_id)   or refuse
 3. batch_codes.problem()          → refuse if no Batch Code entered
 4. occupied ⊆ Supervisor's enabled slots, each has a verified COM port
 5. readiness_gate(mode, occupied) → refuse with the NOT READY reasons
 6. programmer_factory(stock_fw, pricol_fw, chip_erase)  → ProgrammingService
 7. Batch(...) + configure_occupied_slots(); store.create()   [BATCH_CREATED event]
 8. bind_port() for each slot                                 [PORT_BOUND events]
 9. Stock MACs:
      STOCK_AND_PRICOL → _temporary_stock_macs()  (TEMP_STOCK_MAC_BASE + slot − 1)
      STOCK_ONLY       → store.reserve_macs(STOCK_RF_TEST)  (from the box block)
    failure → batch.abort(...), HOLD_PLACED event, ProductionError
10. accept_stock_reservations()                               [STOCK_MAC_RESERVED events]
```

### 9.2 Programming — `_program_stage()` → `_program_once()`

```
_program_stage(batch, purpose)
  slots = occupied slots in STOCK_PROGRAMMING (or PRICOL_PROGRAMMING)
  _parallel(slots, run):                         one thread per slot
     run(slot):
        _program_once()  ── programmer.program_stock/pricol(target)   (outside the lock)
                              │
                              ▼  ProgrammingService._program()           services/programming.py
                              single_session → MpCliDriver.program_single_session()
                              two_step       → program_sequenced()   (erase, flash, settle, set MAC)
                              otherwise      → program()             (erase, flash-with-MAC)
                              │
                              ▼  MpCliProcessRunner.run()                drivers/mpcli/process.py
                              wait for a limiter permit → Popen → drain pipes → poll
                              timeout/cancel → terminate → 2 s → kill
                              │
                              ▼  parse_programming_result()               drivers/mpcli/parsers.py
        with lock: _record_programming()   → slot state + MAC status + event
```

The single-session MPCLI command
(`build_program_session_command` in [commands.py](../src/stationapp/drivers/mpcli/commands.py)):

```
mpcli.exe -c COM7 -b 1000000 [-E | -C] -P <firmware.bin> -x AA:BB:CC:DD:EE:FF -I -r
          port     baud       erase      image             MAC                read  reboot
```

**How an MPCLI run is classified** (`parse_programming_result`):

| Process result | Classification | What happens to the slot |
|---|---|---|
| timed out / cancelled / killed | `UNCERTAIN` | HOLD; MAC goes to HOLD (it may have been written). |
| exit code ≠ 0 and output has *"Detect FW Fail"*, *"recv hci evt fail"* or *"Vendor Read Fail"* before *"Download FW success"* | `NOT_DETECTED` | The slot leaves the tray (no module, not seated, or not in boot mode). Its MAC returns to AVAILABLE. Can be retried. |
| exit code ≠ 0 otherwise | `FAILED` | HOLD; the error number is translated by [error_codes.py](../src/stationapp/drivers/mpcli/error_codes.py). |
| exit code 0 but output contains a failure word | `FAILED` | HOLD. |
| exit code 0, no failure text | `SUCCESS` | `STOCK_PROGRAMMED`; identity is still checked by the readback. |

On every non-success, `_log_programming_failure()` writes a WARNING to
`stationapp.log` with the exit code, process outcome, duration, reason and the
last 25 lines MPCLI printed.

### 9.3 Readback — `_readback_stage()` → `_readback_once()`

With single session, the MAC read back during the programming run
(`parse_session_readback`) is stored in `ProgrammingService._session_readbacks`
and **used once**, so no second MPCLI process starts. Otherwise MPCLI runs
`-c COMx -b 1000000 -I -r`.

`compare_readback(expected, readback)` decides:

- same MAC → `STOCK_READBACK_VERIFIED` (or `PRICOL_MAC_CONFIRMED`),
- different MAC → `VerificationMismatch` → HOLD,
- could not read → `record_*_readback_unverified` → HOLD.

### 9.4 RF test — `_rf_stage()` → `_run_rf()` → Golden Rig

```
_rf_stage(batch)
  targets = GoldenRigEligibilityService.build_targets(batch)   slots with verified Stock MAC
  _run_rf(targets, purpose="tray RF test")
     with golden_rig_exchange(purpose):           one rig conversation per station
        GoldenRigService.run_test()                              services/golden_rig_service.py
           GoldenRigRequest(request_id=uuid4, batch, station, jig, targets)
           transport = GoldenRigAuthorizationService.create_transport()
                       (only from the Supervisor-approved binding)
           GoldenRigJsonCodec.encode_request()                    infrastructure/golden_rig/codec.py
           SecureGoldenRigTransport.exchange(bytes)               infrastructure/golden_rig/secure_transport.py
              resolve host (IP / DNS / mDNS / last known address)   resolver.py
              TCP connect (up to 3 attempts, nothing sent yet)
              TLS handshake → check hostname → pin certificate SHA-256
              send frame [4-byte length][JSON] → read response frame
           decode_response() → validate: same request id, every slot answered,
                               approved rig id, expected MACs
           infrastructure error codes in a result → GoldenRigInfrastructureError
  GoldenRigResultProcessor.apply(batch, report)   per slot: record_golden_rf_evidence()
     pass → STOCK_RF_CONFIRMED ; fail → HOLD (retryable)
  events STOCK_RF_RESULT (+ STOCK_RF_CONFIRMED)
```

If the rig cannot be reached at all, **no slot changes**: the tray stays in
`STOCK_RF_TESTING` and the operator presses the button again once the rig is
back.

### 9.5 Pricol MAC reservation — `_after_rf()`

- `STOCK_ONLY`: straight to `QR_SCANNING`.
- `STOCK_AND_PRICOL`: for every RF-confirmed slot, reserve a Pricol MAC
  (`store.reserve_macs(PRICOL_PRODUCTION, slots)`). A restarted tray reuses its
  earlier Pricol MACs (`carried_pricol_macs`). If
  `accept_pricol_reservations()` refuses, the new reservations are released
  again, so a later RETRY cannot hit the database's one-MAC-per-slot rule.

### 9.6 Functional tests — `_functional_stage()` → `PricolFunctionalTester`

[drivers/pricol/functional.py](../src/stationapp/drivers/pricol/functional.py):

```
operator presses RUN APP TEST (or RUN DFU TEST)
  for each slot in parallel:
     open the slot's COM port (115200, DTR/RTS off)
     wait up to PRICOL_RESET_WAIT_SECONDS for the start-up line
        "### Uart demo interrupt read uart data ###"     ← operator resets the modules now
     send "PRICOLAPP\r\n"  (or "PRICOLDFU\r\n")
     expect the line "PRICOLAPP" (or "PRICOLDFU") within PRICOL_RESPONSE_TIMEOUT_SECONDS
  verdict: True = pass, False = fail, None = could not talk to the port → HOLD
```

### 9.7 QR scanning — `scan_qr()`

- Scanner input: keyboard-wedge `ScannerLineEdit` or HID POS
  (`drivers/pos_scanner.py`), parsed by `ScanFormat` in
  [qr_scanner.py](../src/stationapp/drivers/qr_scanner.py) (hex only, last
  `QR_CODE_LENGTH` characters, debounce).
- Each scan binds to the **next slot in ascending order** (`Batch.next_qr_slot()`).
- A QR already bound on this station → the station **holds itself**
  (`BoxReportService.hold_for_reused_qr`) until a Supervisor approves the
  re-worked module.
- The binding and its row in the QR registry are saved in one transaction
  (`SqlProductionStore.bind_module_qr`); the registry primary key makes a
  double binding impossible.

### 9.8 Completing the tray — `ProductionPanel._complete_tray()` → `_finalise()`

The operator presses neither COMPLETE BATCH nor PREPARE NEXT
BATCH. `ProductionPanel._on_scan_code()` sees `QR_BOUND` after the last scan
and calls `_complete_tray()`, which runs on the `production-advance` worker:

```
_complete_tray()                                     ui/widgets/production_panel.py
  worker: controller.advance()      → _finalise() (below); its commit listener asks for the TRAY report
          box_reports.wait_for_report(REPORT_WAIT_SECONDS = 25 s)
                                     → ReportRun, or None if the box has not answered yet
  GUI:    describe_tray_report()    → text + colour under the headline (tray_report_label)
          _release_batch()          → START screen, READY re-check (top-up of blocks)
  failure (e.g. Batch Code error) → tray stays QR_BOUND; COMPLETE BATCH retries it
```

The wait is the answer to "proceed only after the box answers": the box's
`accepted / reprogrammed / rejected / on_hold` comes back before START is shown.
If the box is unreachable (the SDK retries for about 20 s) the tray stays
queued, the background retry sends it later, and the next tray may start
(SDK guide 4.9: never stop the line for the network). A rejection or a box
hold stops the line through the hold screen.

`_finalise()`:

```
_finalise(batch)
  batch.can_commit?            every occupied module has its mandatory records
  _allocate_batch_codes()      PASS modules count toward the code's threshold;
                               a full code moves to the next (S5A01 → S5A02)
  batch.commit(); SLOT_DISPOSITION + BATCH_COMMITTED events
  batch.queue_upload()        UPLOAD_QUEUED event
  store.rework_notes()         slot → "Re-worked module; previously bound at …" (repeated QR, Supervisor-approved)
  build_batch_record()        self-contained JSON of the tray (MACs, QRs, results, Batch Codes, notes)
  store.save_and_enqueue()    ONE transaction: batch state + events + outbox row + Batch Code state
  timing.completed()          tray summary in stationapp_timing.log
  batch_codes.codes_completed() → printable MAC list (Excel) for each full code
  commit listeners            → BoxReportScheduler.on_batch_committed() (background report)
```

Batch Code rules are in [domain/batch_code.py](../src/stationapp/domain/batch_code.py)
(`BatchCodeState.allocate`, `next_batch_code`).

---

## 10. Retry, restart, abort

### 10.1 When may a slot be retried? — `Batch.retry_step(slot)`

A failed slot can be repeated **only while the rest of the tray waits at the
step right after the one it failed**. Once the operator moves the tray on,
the failure is final for this tray.

| Tray is waiting at | Slot condition | Step repeated (`RetryStep`) |
|---|---|---|
| `STOCK_READBACK_VERIFIED`, `AWAITING_STOCK_RF_MODE` | not detected, or held before RF | `STOCK` (program + readback) |
| `PRICOL_MACS_RESERVED`, `AWAITING_PRICOL_PROGRAM_MODE` | held after a failed RF test | `STOCK_RF` |
| `QR_SCANNING` (Stock only) | RF failed, QR not scanned yet | `STOCK_RF` |
| `PRICOL_READBACK_VERIFIED` … `AWAITING_PRICOLAPP_RESET` | Stock confirmed, Pricol not | `PRICOL` |
| `AWAITING_PRICOLDFU_RESET` | APP failed or unverified | `PRICOL_APP` |
| `QR_SCANNING` (Stock + Pricol) | DFU failed or unverified, QR not scanned | `PRICOL_DFU` |

### 10.2 RETRY FAILED — `retry_failed()` → `_retry()`

```
_retry(None)
  plan = {slot: (retry_step, retry_count)} for every retryable slot
  rf_slots = slots whose step is STOCK_RF
  jobs = other slots  +  one job "_RF_GROUP" (0) if rf_slots
  _parallel(jobs):
     slot job  → _run_slot_retry()   reopen_for_retry() then program/readback or functional test
     RF group  → _retry_rf()         ONE Golden Rig request for all RF slots:
                    reserve Pricol MACs first (Stock + Pricol), so a pass joins Pricol
                    _run_rf(purpose="RF retry of slot(s) ...")
                    validate_retries()  - nothing changes unless the whole report is valid
                    per slot: reopen_for_retry → record evidence → assign/release Pricol MAC
                    rig error → release the reserved MACs, slots unchanged, ProductionError
  STAGE_RETRY event per slot; timing "RETRY" lines
```

### 10.3 RESTART TRAY — `restart_batch()`

Supervisor-authorized. `Batch.restart()` sends the tray back to its first step
**keeping its MACs**: MACs are rewound to RESERVED (`rewind_for_restart`),
Pricol MACs are carried (`carried_pricol_macs`), and QRs scanned before the
restart are released (except an approved re-worked module).

### 10.4 Abort — `abort_batch()`

Supervisor disposition (`SupervisorAuthorizationDialog` in the panel). The
tray becomes `ABORTED` with a `HOLD_PLACED` event (`action=BATCH_ABORTED`) and
one `SLOT_DISPOSITION` event per slot. MAC records keep the status they had,
so a MAC that may have been written is never handed out again.
**PREPARE NEXT BATCH** then calls `release_batch()`.

### 10.5 Repeated QR or MAC: tracing the earlier module ("N modules back")

[data/sync_repository.py](../src/stationapp/data/sync_repository.py) — `trace_earlier_module()`,
`ModuleTrace`:

```
trace_earlier_module(session, qr=… | mac=…, exclude_qr, before_outbox_id, current_position)
  walk the committed tray records (outbox rows, newest first; only trays before the current one)
  each tray's modules (slots with a QR) from the last slot to the first:
     same QR, or same final MAC (Pricol MAC in Stock + Pricol, else Stock MAC) → ModuleTrace
     otherwise count it as "after"
  modules_back = modules after the earlier one + current_position (the current module's place
                 in its own tray: 1 = first)
```

| Where | Found by | Shown / sent |
|---|---|---|
| QR scanned again (`scan_qr` → `_qr_owner` → `module_qr_owner`) | QR, `current_position` = QRs already scanned in this tray + 1 | Hold message and hold screen: tray, slot, MAC, Batch Code, finished time, *N modules back*. After the Supervisor approves the re-worked module, the same text is the module's box **note** (`rework_notes()` → record `note` → `modules_of()`). |
| Box rejects a module as `duplicate` (`BoxReportService._record` → `_trace`) | final MAC, excluding the module's own QR | `RejectedModule.trace` → hold screen (`words`), `QR_CONFLICT_REPORTED` event (`earlier_qr`, `earlier_tray`, `earlier_slot`, `earlier_mac`, `earlier_batch_code`, `modules_back`), error log line. |

The box's answer to a module comes after its report, so a MAC duplicate's
trace cannot go into that module's note; it is kept on the station (hold
screen, event, log) for the Supervisor.

---

## 11. MAC addresses: lifecycle, box blocks, reservation

### 11.1 Lifecycle — `MacStatus` / `AllocatedMac` ([mac.py](../src/stationapp/domain/mac.py))

```
             reserve()           begin_programming()      mark_issued()      confirm()
AVAILABLE ───────────► RESERVED ──────────────────► PROGRAMMING ───────► ISSUED ───────► CONFIRMED
    ▲                     │  release_unused()            │ release_unused()   │
    └─────────────────────┴──────────────────────────────┘ (not detected)     │
                          any doubt (failed, uncertain, mismatch) ──────────► HOLD   (never reused)
```

- **CONFIRMED** = written and read back correctly; final.
- **HOLD** = may have been written; never handed out again.
- A MAC is saved as **PROGRAMMING before MPCLI starts**. If the PC crashes,
  `RecoveryRepository.recover_uncertain_programming()` puts it on HOLD at the
  next startup, so it can never end up on two modules.

### 11.2 Box blocks ([box_blocks.py](../src/stationapp/services/box_blocks.py), [box_block_repository.py](../src/stationapp/data/box_block_repository.py))

For each purpose (`STOCK_RF_TEST`, `PRICOL_PRODUCTION`) the station holds a
**current** block and, when it runs low, a **reserve** block:

```
BoxBlockService.ensure(purpose)                     (READY check with top_up, and top_up_in_use() after each report)
  _send_owed_promotes()     tell the box about earlier current → reserve switches
  _retire_other_ranges()    Supervisor changed the master range → close old blocks
  _top_up():
     no current block                         → request_block(size, master_range)
     no reserve and current ≤ low water mark  → request_block(...)
  box answers "reserve_already_held" → _recover(): promote the box's old pair, request again
  never raises for a box problem: production continues on the blocks it has
```

### 11.3 Reservation — `BatchRepository.reserve_macs()` ([repositories.py](../src/stationapp/data/repositories.py))

```
BEGIN IMMEDIATE                      take SQLite's write lock before reading
current_block_addresses(purpose, n)  lowest n AVAILABLE addresses of the CURRENT block
   current block too small and a reserve exists →
       current := CLOSED, reserve := CURRENT, promote recorded as "owed"
       (same transaction: saved with the reservation or not at all)
   a request is never split across two blocks
fewer than n → InsufficientMacAvailability, ROLLBACK (nothing consumed)
else mark RESERVED for (batch, slot), COMMIT
```

### 11.4 Temporary Stock MACs (Stock + Pricol mode)

Slot N always gets `TEMP_STOCK_MAC_BASE + N − 1` (or the built-in list in
[mac.py](../src/stationapp/domain/mac.py)). They are not cache rows
(`is_temporary()`), never reported to the box, and replaced by the Pricol MAC.

---

## 12. The box: logins, blocks, reports, holds

Everything goes through `BoxGateway` ([drivers/box/gateway.py](../src/stationapp/drivers/box/gateway.py)),
a thin wrapper of the `unisemble_client` SDK. With `AUTH_MODE=test` (or
simulation without a box) `DemoBox` ([demo.py](../src/stationapp/drivers/box/demo.py))
plays the box in memory. See also [box_integration.md](box_integration.md).

| Function | Code | Notes |
|---|---|---|
| Login (phone + 6-digit PIN) | `BoxAuthenticationService` ([box_auth.py](../src/stationapp/services/box_auth.py)) | `PinChangeRequired` → new PIN dialog. |
| MAC blocks | `BoxBlockService` | Section 11. |
| Report trays | `BoxReportService.report()` ([box_reporting.py](../src/stationapp/services/box_reporting.py)) | Up to 500 modules per report, from the outbox. |
| Background retry | `BoxReportScheduler` | Every `BOX_REPORT_RETRY_SECONDS` while modules wait; also on commit, login, logout, startup. A request that arrives while a report runs makes the same thread run once more (`_again`), so a tray committed mid-report is not left for the retry timer. `wait_for_report(timeout)` lets the panel wait for a finished tray's answer. |
| Hold | `BoxReportService.hold()`, `clear_hold()` | Box `on_hold`, re-used QR, or refused Batch Code. A Supervisor clears it with phone + PIN. |
| Repeated QR (SDK 8.0) | `clear_hold(decisions=)`, `reprogramming()`, `reuse_decision()`; `ProductionController._repeated_qr_flags` | Each repeated QR gets `repeated_qr`: a reprogramming session marks every module `reprogrammed`; otherwise the Supervisor's Reason / defect (`DEFECT_CHOICES`) gives `reprogrammed` (user defect) or `supplier_duplicate` (manufacturer defect; slot set aside). A box `qr_already_used` answer is a pending decision (`HoldState.decision_pending`) that does not stop the line. See [box_integration.md](box_integration.md#repeated-qr-codes-sdk-80-repeated_qr-guide-412). |

Report algorithm:

```
report(trigger)
  send owed promotes
  a Batch Code is waiting for correction → stay on hold
  _collect(): outbox rows → (QR, final MAC, passed, Batch Code) per module   modules_of()
  nobody holds a box session → wait for an operator login (login_required)
  gateway.report(modules)
     session expired      → log in again; trays stay queued
     InvalidBatchIdError  → hold the line until a Supervisor corrects the code
     other box error      → keep queued, retry later
  _record(): outbox rows UPLOADED, QR registry SYNCED / CONFLICT, UPLOAD_CONFIRMED events,
             save the box's on_hold flag and the rejected modules
  top up blocks in use
```

Reports **never stop the line** (except a hold): a tray is safe in the
outbox from the moment it is committed. The panel waits at most 25 s for a
finished tray's answer (9.8), then carries on.

**Where `client.report` is called:** only in `BoxGateway.report()`
([gateway.py](../src/stationapp/drivers/box/gateway.py)), whose only caller is
`BoxReportService._report()`. Triggers: `TRAY` (commit listener), `RETRY`,
`LOGIN`, `STARTUP`, `HOLD_CLEARED`, `LOGOUT` / `SESSION_CLOSE` (blocking), `MANUAL`.

---

## 13. Golden Rig: binding, TLS, reconnect

| Piece | File | Role |
|---|---|---|
| Binding (rig id, host, port, certificate SHA-256, approved by) | `GoldenRigBinding`, `SqliteGoldenRigBindingStore` | Supervisor approves once per station; audited. |
| Discover / request identity | `GoldenRigConfigurationService`, `GoldenRigIdentityProbe` | Station configuration → Golden Rig binding. |
| Step-by-step check | `GoldenRigConnectionCheck` ([golden_rig_check.py](../src/stationapp/services/golden_rig_check.py)) | Name → address → TCP → TLS → certificate. |
| Name resolution | `HostResolver` ([resolver.py](../src/stationapp/infrastructure/golden_rig/resolver.py)) | IP literal → system resolver → own mDNS query → **last known address**. |
| Transport | `SecureGoldenRigTransport` | 3 connect attempts, TLS 1.2+, hostname check, certificate pinning, 30 s deadline. |
| Protocol | `GoldenRigJsonCodec`, `domain/golden_rig.py` | Strict JSON v1, duplicate keys refused, frame ≤ `MAX_FRAME_SIZE`. |
| Lock | `golden_rig_exchange()` | One exchange per station at a time. |

**WiFi drops** (0.2.9): the READY probe tries 3 times; the RF connection is
retried before anything is sent (so a module is never tested twice); a `.local`
name that does not answer falls back to the last known address (still verified
by TLS); and the panel re-checks READY every 10 s while NOT READY. See
`approved_golden_rig_check()` in [readiness.py](../src/stationapp/services/readiness.py)
and `ProductionPanel._schedule_auto_recheck()`.

The rig side is a separate application: [golden_rig_application.md](golden_rig_application.md).
Certificates: [golden_rig_certificates.md](golden_rig_certificates.md) and
`tools/golden_rig_certs.py`.

---

## 14. Access control and production sessions

[services/access.py](../src/stationapp/services/access.py) — `StationAccessService`:

```
login(phone, PIN) ── BoxAuthenticationService.authenticate() ── box verifies
   role SUPERVISOR → supervisor login (tabs for settings, configuration, records)
   role OPERATOR   → operator login (Production tab only); needs an OPEN session
logout_current(); expire_if_idle() after INACTIVITY_TIMEOUT_MINUTES without input
   (running automatic steps count as activity: set_busy_probe)

Production session (Supervisor):
   start_session(confirmed configuration, Batch Code threshold)
      the configuration = jig slot ↔ COM bindings + approved rig id/fingerprint
      rig_verifier: the live rig must present the approved certificate
   reconfirm_configuration(), close_session()
require_production_access() → (session_id, operator_id)   checked at START and every advance
```

Each change by a Supervisor is written as an `AuditRecord`
([audit_repository.py](../src/stationapp/data/audit_repository.py)).

---

## 15. The READY gate

`StationReadinessService.evaluate(mode, occupied, top_up_macs)` in
[readiness.py](../src/stationapp/services/readiness.py) builds a list of
`HealthCheck(name, severity, detail)`; any `FAIL` makes the station NOT READY.

| Check | Fails when |
|---|---|
| Session | no open production session / no operator logged in |
| Station hold | the box or the station is on hold |
| Jig / Loaded slots | a loaded slot's COM port is unbound, missing or moved (`SerialTopologyService`, `SlotEligibilityService`) |
| MPCLI, firmware files | file missing |
| Stock / Pricol MACs | fewer box-block addresses than loaded slots (`ensure()` tops up first) |
| Golden Rig | no approved binding, CA file missing, or rig unreachable after 3 probes |
| Box | `BOX_URL`/`BOX_STATION_KEY` missing or invalid |
| Box reports | warning only (never blocks) |

It runs on a worker thread (`ProductionPanel.check_station`), at startup, on
login/logout, setup changes, tray release, the **Check station** button, and
automatically every 10 s while NOT READY and idle. The controller calls
`gate()` again inside `start_batch()`.

---

## 16. Persistence: database, events, outbox, recovery

SQLite file `data/station.db`, models in [data/models.py](../src/stationapp/data/models.py),
schema changes only through Alembic (`alembic/versions/`).

| Table (model) | Holds |
|---|---|
| `allocations`, `allocated_macs` | Every MAC the station received and its status. `UNIQUE(batch_id, slot_number, purpose)`. |
| `box_blocks` | Box blocks: CURRENT / RESERVE / CLOSED, owed promotes. |
| `batches`, `batch_slots` | Current state snapshot of each tray and slot. |
| `manufacturing_events` | **Append-only** history: every step of every module (`EventType`). |
| `programming_events`, `verification_events` | Older per-attempt evidence tables. |
| `outbox` | Committed trays waiting for / reported to the box. |
| `module_qr_registry` | Every QR bound here; primary key prevents double binding. |
| `audit_records` | Supervisor changes (bindings, sessions, holds, settings). |
| `sync_runs`, `sync_state` | Each box report run (trigger, result); sync cursors. |
| `production_sessions`, `station_settings`, `users`, `operation_logs` | Sessions; Supervisor settings, Batch Code state and hold flags (key/value); users; runtime activity. |
| Golden Rig binding tables | Created by `SqliteGoldenRigBindingStore` (binding + audit). |

Write path: `SqlProductionStore.save(batch, events)`
([production_repository.py](../src/stationapp/data/production_repository.py))
opens a `UnitOfWork`, syncs the batch/slot/MAC rows
(`ProductionStateRepository.sync_batch`) and appends the events — **in one
transaction**. The controller saves before and after every external call.

Reading history for one module: `DeviceHistoryService.for_module_qr()` /
`for_batch_slot()` ([history.py](../src/stationapp/services/history.py)); the
Supervisor's **Production records** tab uses `ProductionRecordService`.

---

## 17. User interface map

| What you see | Widget | File |
|---|---|---|
| Main window, tabs, timers, login/role switching | `MainWindow` | [ui/main_window.py](../src/stationapp/ui/main_window.py) |
| Login page | `LoginPage` | [ui/widgets/login_page.py](../src/stationapp/ui/widgets/login_page.py) |
| Top bar (who is logged in, box sync, error codes) | `SessionBar` | [ui/widgets/session_bar.py](../src/stationapp/ui/widgets/session_bar.py) |
| **Production** tab: headline, big button, RETRY FAILED, QR input, READY table | `ProductionPanel` | [ui/widgets/production_panel.py](../src/stationapp/ui/widgets/production_panel.py) |
| Slot cards (colour, MAC, state) | `JigSlotGrid` + `JigStatusProjection` | [jig_slot_grid.py](../src/stationapp/ui/widgets/jig_slot_grid.py), [jig_status_projection.py](../src/stationapp/services/jig_status_projection.py) |
| **Production settings** (Supervisor) | `ProductionSettingsPage` | [production_settings_page.py](../src/stationapp/ui/widgets/production_settings_page.py) |
| **Station configuration**: Session, Jig slot binding, Golden Rig binding, Users, Box | `StationConfigurationWidget` pages | [station_configuration.py](../src/stationapp/ui/widgets/station_configuration.py) |
| **Production records** search / CSV export | `ProductionRecordsPage` | [production_records_page.py](../src/stationapp/ui/widgets/production_records_page.py) |
| Dialogs: supervisor authorization, hold clearing, PIN change, batch complete, MPCLI error codes | | [ui/dialogs/](../src/stationapp/ui/dialogs/) |

How the Production panel refreshes:

```
controller listener (any thread) ─emit─► _controller_changed (queued) ─► _schedule_render()
                                                                          └─► render():
   snapshot = controller.snapshot()         (consistent copy under the lock)
   workflow = snapshot.workflow             headline / instruction / button label
   jig grid update, RETRY FAILED (n) visibility, error text
```

---

## 18. Logs: what is written where

All under `LOG_DIR` (default `logs/`), set up in
[logging_setup.py](../src/stationapp/logging_setup.py).

| File | Content | Typical use |
|---|---|---|
| `stationapp.log` | Everything at `LOG_LEVEL`: startup, batches, rig requests, box reports, warnings with tracebacks. | First place to look. |
| `stationapp_timing.log` | One line per process per slot and per tray (`STOCK PROGRAM`, `STOCK READBACK`, `RF TEST`, `PRICOL PROGRAM`, `PRICOL READBACK`, `APP TEST`, `DFU TEST`, `QR SCAN`, `RETRY`) and a tray summary. Written by `ProcessTiming`. | Cycle-time analysis. |
| Database `manufacturing_events` | The legal traceability record. | "What happened to this module?" |

Useful log lines to search for:

| Search for | Meaning |
|---|---|
| `Batch started` | START pressed: batch id, mode, slots, chip erase. |
| `MPCLI Stock programming FAIL` / `MPCLI Pricol programming` | Failed run with exit code and MPCLI's last lines. |
| `Golden Rig request` | Each rig request (tray test or retry, slots). |
| `Golden Rig probe` / `Golden Rig connection attempt` | WiFi / reachability retries. |
| `Cannot resolve ... last known address` | mDNS name failed; last address used. |
| `Batch committed and queued` | The tray was completed (automatically after the last QR scan). |
| `Tray finished \| …` | The box's answer to the tray, as shown to the operator. |
| `Box rejected module \| … earlier=…` | A rejected module, with the earlier module on this station for a duplicate MAC. |
| `Box report` / `Box report not sent` | Report result or the reason it waits. |
| `Box block received` / `Box block top-up failed` | MAC block traffic. |
| `Startup recovery quarantined` | MACs found in PROGRAMMING after a crash. |
| `Production step refused/failed` | The error shown to the operator. |

---

## 19. Troubleshooting map: symptom → code

| Symptom on the station | Look first at | Code to read |
|---|---|---|
| App closes at start, `FATAL` | console / `stationapp.log` | `config.Settings` validators; `data/schema.upgrade_to_head` |
| **NOT READY – Jig** / slot greyed out | READY table detail | `SerialTopologyService.resolve`, `SlotEligibilityService._evaluate_slot`; binding file `data/serial_bindings.json` |
| **NOT READY – Pricol/Stock MACs** | READY detail, `Box block` log lines | `BoxBlockService.ensure`, `describe_box_error`; Supervisor's master range in Production settings |
| **NOT READY – Golden Rig unreachable** | `Golden Rig probe` lines | `approved_golden_rig_check`, `HostResolver.lookup`; rig PC power/WiFi; Station configuration → Golden Rig → check |
| START refused: "Batch Code" | headline | `BatchCodeService.problem` |
| Slot shows **NOT DETECTED - skipped** | `MPCLI ... FAIL` with *Detect FW Fail* | `parsers.module_not_detected`; module seating / boot mode |
| Programming FAIL with an ERR number | `MPCLI ... FAIL` block (exit code + tail) | `drivers/mpcli/error_codes.py`; **Error codes** button in the top bar |
| Many slots fail together, "did not answer" | timing log, number of parallel runs | `MPCLI_MAX_PARALLEL`; `MpCliProcessRunner` (pipe draining) |
| Readback mismatch → HOLD | `STOCK_MAC_READBACK...` events | `compare_readback`, `parse_session_readback` |
| RF test "could not run" | `Golden Rig RF test failed` traceback | `SecureGoldenRigTransport.exchange`, `GoldenRigJsonCodec.decode_response` |
| RF FAIL for a good module | `STOCK_RF_RESULT` event detail (RSSI, error code) | `GoldenRigSlotResult.outcome`; rig placement |
| APP/DFU test FAIL or HOLD | `PRICOLAPP_RESULT` event (response, start message) | `PricolFunctionalTester`; DTR/RTS settings; was the module reset in time? `scripts/uart_monitor.py` |
| RETRY FAILED missing / disabled | which state the tray is in | `Batch.retry_step` (table in 10.1) |
| "Pricol MAC reservation failed" | headline + log | `_after_rf`, `reserve_macs`, Pricol block in Station status |
| Duplicate QR → station on hold | hold screen | `BoxReportService.hold_for_reused_qr`, `clear_hold` |
| Trays not reaching the box | Station status → Box reports; `Box report not sent` | `BoxReportService._report`; operator login (box session) |
| Box says on hold | hold screen reason | `HoldState`, `clear_hold` |
| Logged out unexpectedly | `INACTIVITY_TIMEOUT_MINUTES` | `StationAccessService.expire_if_idle` |
| UI frozen | should never happen: slow work belongs on a worker | `OperationManager.start`; check for a direct blocking call in a widget |
| Need the full story of one module | — | `DeviceHistoryService.for_module_qr`; Production records tab |

Diagnostic scripts in [scripts/](../scripts/) work without the UI:
`list_serial_ports.py`, `check_serial_topology.py`, `test_real_mpcli.py`,
`program_one_real_dut.py`, `test_pricol_functional.py`, `uart_monitor.py`,
`benchmark_mpcli.py`, `verify_env.py`.

---

## 20. Testing and simulation

```
python -m pytest -q                       # everything (about 6 minutes)
python -m pytest -q tests/unit            # fast unit tests
python -m pytest -q -k rf_retry           # by name
```

- `tests/unit/` — domain rules, parsers, UI widgets (pytest-qt `qtbot`).
- `tests/integration/` — real SQLite, TLS test server
  (`GoldenRigTlsTestServer`), migrations, full production flows with
  simulators.
- Simulators ([simulation.py](../src/stationapp/services/simulation.py)):
  `SimulatedProgrammer`, `SimulatedGoldenRig`, `SimulatedFunctionalTester`,
  `SimulatedMacAllocationGateway`.

**Run the whole app without hardware:** in `.env` set

```
SIMULATION_MODE=true
AUTH_MODE=test                      # demo box: Operator 9000000001 / 123456, Supervisor 9000000003 / 246810
SIMULATION_FAILURES=stock_program:2,rf:4   # optional: make slot 2 fail programming, slot 4 fail RF
SIMULATION_DELAY_SECONDS=1
```

Failure keys are `stage:slot` (see `parse_failures`).

---

## 21. Building and releasing

1. Bump the version in **three** places: `pyproject.toml`,
   `src/stationapp/__init__.py` (`__version__`), `packaging/StationApp.iss`
   (`#define AppVersion` and the comment line).
2. Run the tests.
3. `powershell -ExecutionPolicy Bypass -File packaging\build_installer.ps1`
   — PyInstaller (`stationapp.spec`), a fresh empty database
   (`build_support.py fresh-db`), the docs as HTML (`build_support.py docs-html`),
   VC++ runtimes, then Inno Setup.
4. Output: `dist\installer\StationApp-Setup-<version>.exe`.

Installed stations keep their `.env`, database and logs across upgrades;
migrations run automatically at startup.

---

## 22. Recipes: common changes

| I want to… | Change | And also |
|---|---|---|
| add a `.env` setting | a field in `Settings` | `station.env.template`, section 6 of this guide |
| add a workflow state | `BatchState` + transitions in `Batch` | `_advance` / `_run_automatic`, `WorkflowService.describe`, `JigStatusProjection`, tests |
| change what MPCLI is called with | `drivers/mpcli/commands.py` | parser expectations in `parsers.py`; bench with `scripts/test_real_mpcli.py` |
| change pass/fail rules of MPCLI output | `parse_programming_result` | the parser tests under `tests/unit/drivers/` |
| add a database column/table | model in `data/models.py` | a new Alembic revision in `alembic/versions/` |
| record something new for traceability | a new `EventType` and `self._event(...)` | `ProductionRecordService._facts` if it should be searchable |
| add a READY check | `StationReadinessService.evaluate` | it must return a `HealthCheck`; never raise |
| change the rig protocol | `domain/golden_rig.py` + `codec.py` | the rig application ([golden_rig_application.md](golden_rig_application.md)) |
| regenerate the API reference | `python scripts/gen_api_reference.py` | commit `docs/developer_api_reference.md` |

---

## 23. Glossary

| Term | Meaning |
|---|---|
| Tray / batch | One load of the jig; `Batch`. |
| Slot | One jig position (1..8); `JigSlot`. |
| DUT | Device under test (one BLE module). |
| Stock firmware | Realtek test firmware used for programming checks and the RF test. |
| Pricol firmware | Customer production firmware with the permanent MAC. |
| Temporary Stock MAC | Per-slot MAC used before the Pricol MAC (Stock + Pricol mode). |
| MPCLI | Realtek command-line programmer (`mpcli.exe`). |
| Single session | One MPCLI run that erases, flashes, writes and reads back the MAC. |
| Readback | Reading the MAC from the module to verify it. |
| Golden Rig | Networked reference BLE PC that confirms each module's RF and MAC. |
| Box | Site server: users, MAC blocks, reports, holds (UnisemBLE SDK). |
| Block / master range | A run of MAC addresses issued by the box from a named range. |
| Promote | Telling the box the station moved from its current block to the reserve. |
| Outbox | Committed trays waiting to be reported to the box. |
| Batch Code | Production batch id (e.g. `S5A01`) reported with each module; advances after a threshold of passed modules. |
| HOLD | A module/MAC/station state that needs a person: never silently reused. |
| READY | All checks pass; START is allowed. |
| Production session | Supervisor-confirmed configuration under which operators may run trays. |
