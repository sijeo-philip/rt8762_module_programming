# Site Test Plan: Box, Golden Rig and Jig

Tests to run once the Box, the Golden Rig and the DUTs (modules) are connected to a station. The automated tests cover the station logic against an in-memory demo Box; these tests check what only the real system can show.

**How to report back.** For every test, send:
- the test number and **PASS / FAIL / BLOCKED**;
- what you saw if it differed from *Expected* (a photo of the screen is fine);
- the station log for the day: `logs\` in the StationApp folder (`LOG_DIR`);
- for Box tests, what the Box console shows for the station (Stations, Blocks, Modules, Holds).

Write down the date, `STATION_ID`, the Box software version and the StationApp git commit at the top of your report.

## 0. Before you start

| # | Check |
|---|---|
| 0.1 | `.env`: `AUTH_MODE=server`, `SIMULATION_MODE=false`, `BOX_URL`, `BOX_STATION_KEY` set; `TEMP_STOCK_MAC_BASE` empty. Use a **fresh** `DATABASE_URL` file for the first run of this plan. |
| 0.2 | `pip install -r requirements.txt` done; `python scripts/verify_env.py` reports `unisemble_client` 8.0.0. The Box runs software **8.0** (an 8.0 station does not work with an older Box). Before upgrading a station that already ran trays, report every waiting tray (top bar **Box: 0 modules to report**). |
| 0.3 | `alembic upgrade head` (or the app's start-up migration) ran without errors. |
| 0.4 | On the Box console: the station exists, both master ranges exist, and test people exist: one **user** (Operator), one **supervisor**, one **admin**, and one user whose PIN must be changed at first login. |
| 0.5 | Golden Rig bound and approved ([guide C4](operator_supervisor_guide.md#c4-bind-the-golden-rig--first-time-supervisor)); jig slots bound ([C3](operator_supervisor_guide.md#c3-bind-jig-slots-to-com-ports-supervisor)). |

## 1. Box connection and login

| # | Steps | Expected |
|---|---|---|
| 1.1 | Start the app. Look at the footer and the login screen. | Footer shows `Box: <BOX_URL>`. No **DEMO BOX** text. |
| 1.2 | Set `BOX_URL=box-host:3001` (no `http://`), restart. Then restore it. | The app starts; **Check station** shows **Box** red: *must look like http://…*. Nobody can log in. |
| 1.3 | Log in as the Operator. | Operator screen (no configuration tabs). |
| 1.4 | Log out; log in as Supervisor, then as Admin. | Full screen with all tabs, for both. |
| 1.5 | Log in as the must-change-PIN user. | *New PIN* fields appear; after setting a new 6-digit PIN the user is logged in. Logging in again with the old PIN fails. |
| 1.5a | On the Box console reset the Supervisor's PIN so it must be changed. Operator logged in, start a tray, press **Restart** (Supervisor pop-up) and type the Supervisor's phone and the reset PIN. | The pop-up shows *New PIN* / *Repeat new PIN*. After a new 6-digit PIN the restart is approved; the Operator must log in again (the box keeps one person per station). The Supervisor's old PIN is refused afterwards, the new one works. |
| 1.6 | Type a wrong PIN repeatedly. | *Phone number or PIN not recognised*, then *Too many wrong PINs. Try again in N minutes*. |
| 1.7 | Pull the station's network cable, try to log in. Reconnect. | Within about 20 s: *the box is not answering*. Logging in works again after reconnecting. |
| 1.8 | Operator logged in; Supervisor presses **Supervisor** and logs in, then logs out. | Warning that the Operator must log in again; afterwards the login screen. The Box console shows the Operator's session ended. |

## 2. MAC blocks

| # | Steps | Expected |
|---|---|---|
| 2.0 | Supervisor, **Production settings → Box MAC blocks**: type both range names exactly as on the Box console (**Pools**), **Block size** `5000`, save. Then type a wrong Stock + Pricol range name, save, and press **Check station**; put the correct name back. | Saving without the range of the selected mode is refused (*Enter the box master range …*). The wrong name shows *the box has no master range of that name - a Supervisor corrects it in Production settings*; no block is drawn. |
| 2.1 | Production settings: **Stock + Pricol**. Operator: **Check station**. | **Pricol MACs**: *5000 Pricol MACs in box blocks (block N: 5000 left; no reserve yet)*. **Temporary Stock MACs**: *built-in list, slot 1 = 0A:FF:00:00:00:01*. Box console: one block for this station in the Pricol range. |
| 2.2 | Restart the app, **Check station** again. | Same block, no new block on the Box console. |
| 2.3 | Set **Block size** `100` in Production settings → Box MAC blocks and `MAC_CACHE_THRESHOLD=8` in `.env` on a test station; run batches until fewer than 8 addresses are left in the block, then **Check station**. | A second block (reserve) appears on the console. When the current block cannot fill a batch, the next batch takes all its MACs from the reserve (never split across blocks), and the console then shows the old block closed (promote sent). |
| 2.4 | **Mode change.** Switch to **Stock only**, **Check station**. | **Stock MACs** now shows a block from the Stock range; no *call support* message. Console: the Pricol pair is closed, the new Stock block is open or reserved. *This is the cross-range promote: the most important Box test.* |
| 2.5 | Run one Stock only batch; then let the Stock block reach low water (as in 2.3) and **Check station**. | A Stock reserve is drawn without errors. Console: never more than two open blocks for this station. |
| 2.6 | Switch back to **Stock + Pricol**, **Check station**, run one batch. | A new Pricol block; the batch's Pricol MACs come from it. |
| 2.7 | With the network cable pulled, switch mode and press **Check station**. Reconnect and check again. | While disconnected: *the box is not answering*, the old mode's blocks are kept. After reconnecting: the new block arrives. |
| 2.8 | **Range change** (needs a second Pricol pool on the Box, e.g. a small test pool). In Stock + Pricol, with a Pricol block held, change the **Stock + Pricol range** to the second pool, save, **Check station**, run one batch. | Right after saving, **Pricol MACs** shows no block from the old range. After **Check station**: a block from the new pool; the batch's Pricol MACs come from it. Console: the old pool's block(s) closed; never more than two open blocks for this station. |

## 3. Production flow on the real jig

Use modules with fresh QR labels. Note each module's QR and the MACs shown on screen.

| # | Steps | Expected |
|---|---|---|
| 3.1 | **Stock + Pricol**, full jig (4 or 8 modules). Run the batch to **BATCH COMPLETE**. | Stock stages use the temporary MACs: slot N = `0A:FF:00:00:00:0N`; the RF test passes with them. The Pricol MAC written and read back is from the Box block. |
| 3.2 | Read a finished module's MAC with a phone BLE scanner. | The **Pricol MAC**, not the temporary one. |
| 3.3 | Run a second Stock + Pricol batch. | The same temporary MACs again; new Pricol MACs. |
| 3.4 | Two stations in Stock + Pricol at the same time, near the same Golden Rig (if available). | Both pass the RF test even though both use the same temporary MACs. **Report any RF failure here: it decides whether each station needs its own temporary list (`TEMP_STOCK_MAC_BASE`).** |
| 3.5 | **Stock only**, partial jig (e.g. slots 1, 3). | Only those slots run; their Stock MACs are from the Stock block. |
| 3.6 | A batch with one empty slot ticked. | That slot shows **NOT DETECTED - skipped**; its MAC is reused in the next batch. |
| 3.7 | A batch where one module fails (e.g. not reset before the RF test). | The failed module is still scanned and appears on the Box console as not passed. |

## 4. Reports

| # | Steps | Expected |
|---|---|---|
| 4.1 | After 3.1: wait a few seconds; check the top bar and the Box console. | Top bar *Box: 0 modules to report*. Console lists every module of the batch with its QR, final MAC and pass/fail. |
| 4.2 | Pull the network cable; complete two batches; reconnect. | During the outage the line keeps running and the top bar shows modules queued. Within `BOX_REPORT_RETRY_SECONDS` (60 s) of reconnecting, all of them reach the console. |
| 4.3 | End the Operator's session on the Box console (or wait for the idle timeout); complete a batch. | Operator is logged out with *Your session has ended*; after logging in again, the batch is reported. |
| 4.4 | Operator logs out with batches waiting. | The waiting batches are reported before logout (console shows them). |

## 5. Holds

| # | Steps | Expected |
|---|---|---|
| 5.1 | **QR scanned again.** Put a module from an earlier batch (already reported) back in the jig, run a batch, scan its old QR. | *STATION ON HOLD: QR … is already bound at …*; further scans refused; red **LINE STOPPED - Clear hold**; **Check station** fails on **Station hold**. |
| 5.2 | Restart the app during the hold of 5.1. | The hold is still there. |
| 5.3 | Try to clear with the Operator's phone and PIN. | *This person cannot clear holds*. The hold stays. |
| 5.3a | On the hold screen, leave **Reason / defect** at *choose…* and clear with the Supervisor's phone and PIN. | Refused: a reason is needed for every repeated QR. The hold stays. |
| 5.4 | Choose **User defect**, clear with the **Admin** (or Supervisor) phone and PIN; scan the same QR again; finish the batch. | The QR is accepted. Console: the module now has the new MAC, the old MAC is marked unused / re-programmed. The Operator stayed logged in. |
| 5.4a | Repeat 5.1, but choose **Manufacturer defect**; clear; scan the same QR again; finish the batch. | After the scan the slot shows **HOLD** and *supplier duplicate … set it aside*. Console: the module is recorded as a supplier duplicate and kept aside (`set_aside`); the first module keeps its QR and MAC. |
| 5.4b | **Reprogramming session.** Close the session; start a new one with **Reprogramming session** ticked (confirm **Yes**). Run a batch of already-reported modules and scan their old QRs. | No hold; every QR is accepted. Console: every module of the batch recorded as re-programmed, with the new MACs and the current Batch Code. A new session without the tick behaves as 5.1 again. |
| 5.4c | **QR used at another station.** Scan, at this station, a QR already reported by another station (or put a module of another station in the jig). Finish the batch. | After the report: amber screen *QR already used on another module - Supervisor decision needed*, naming the other module (MAC, station, Batch Code, state). **START** stays enabled (the line does not stop); **Later** closes the screen; the top bar shows amber **QR decision needed**. |
| 5.4d | From 5.4c, choose **User defect** for one module and **Manufacturer defect** for another; type the Supervisor's phone and PIN; **Record decision**. | The amber button disappears. Console: the first module is re-sent and recorded as re-programmed; the second stays kept aside. |
| 5.5 | Box hold: put the station on hold from the Box console (or report a module whose MAC is already on another module), then complete a batch. | After the report the hold screen opens by itself (no Cancel, cannot be closed); title *Line stopped by the box*, listing rejected modules if any; **START** is disabled. Clearing with a Supervisor PIN closes it and clears it on the console too. |
| 5.5a | Batch Code not accepted: with the app stopped, blank one slot's `batch_code` in a queued (not yet reported) outbox row, start the app and log in. | Hold screen *Line stopped: Batch Code not accepted* lists the module; nothing is reported; no new tray starts. A blank or non-ASCII correction is refused; an Operator PIN is refused. A valid code plus Supervisor PIN clears the hold and the queued trays are reported with the corrected code. |
| 5.6 | Clear a hold with the network cable pulled. | *Hold not cleared: the box is not answering*. Reconnect and clear. |
| 5.7 | Abort a batch after programming but before the QR scan (Supervisor abort), then run normal batches. | No hold: the Box does not look for unreported addresses. |

## 6. Power cut (requirement R3)

| # | Steps | Expected |
|---|---|---|
| 6.1 | Switch the station PC off at the wall during **PROGRAMMING MODULES**. Restart. | The app starts; the interrupted batch's addresses are quarantined (never reused); a new batch gets new addresses. |
| 6.2 | Switch off just after **BATCH COMPLETE**, before the report could be sent (cable pulled first). Restart, reconnect, log in. | The batch is reported after the login. |
| 6.3 | Switch off right after a block switch (2.3) before reconnecting. Restart. | The promote is sent before any new block request (console shows the old block closed). |

## 7. Restart the tray

Note each slot's MAC on screen before and after every restart.

| # | Steps | Expected |
|---|---|---|
| 7.1 | **Stock + Pricol**, 4 modules. Run to **SCAN MODULE QR**, scan slot 1, then cover slot 2's label (unreadable). Press **RESTART TRAY**, uncover or replace the label, run the batch to **BATCH COMPLETE**. | After the restart the headline is **PREPARE FOR STOCK PROGRAMMING** and the instruction says *Tray restarted 1x*. Same temporary MACs, and each slot gets the **same Pricol MAC** as in the first run. Slot 1's QR is accepted again without a hold. Box console: 4 modules with those Pricol MACs; the Pricol block shows only 4 addresses used. |
| 7.2 | **Stock only**, press **RESTART TRAY** during **PROGRAMMING MODULES**. | **STOPPING...**, then the batch is back at the first step within a few seconds; the MPCLI processes have ended (Task Manager). Running again programs the same Stock MACs; all modules pass. |
| 7.3 | Restart during **TESTING MODULES** (RF test) and during **RESET ALL MODULES NOW** (APP test). | Both stop and restart cleanly; the Golden Rig accepts the next RF test of the same tray. |
| 7.4 | Stock + Pricol: on purpose, press **RUN APP TEST** without switching to application mode, so the modules fail. Then **RESTART TRAY** and do it right. | The second run passes; the report carries only the second run's results. |
| 7.5 | Leave slot 2 unseated (**NOT DETECTED - skipped**), seat it, **RESTART TRAY**. | Slot 2 runs in the restarted batch with a MAC address; the other slots keep theirs. |
| 7.6 | Close the app (or switch the PC off) after a restart during the Pricol steps; start again. | No crash. The unfinished tray is not resumed; addresses left mid-programming are quarantined, as in 6.1. |

## 8. Batch Code (SDK 7.0)

Use a threshold of **3** so the code changes within a few batches. On the Box console, look at each module's **batch ID** (trace screens / Modules).

| # | Steps | Expected |
|---|---|---|
| 8.1 | Supervisor: **Session** → threshold `3` → **Start production session**. Operator logs in. | Headline **ENTER BATCH CODE**; **START** disabled. Line shows *Batch Code: not entered · 3 passed modules per code*. |
| 8.2 | Press **ENTER BATCH CODE**, type `S5A` (no number). Then type `S5A01`. | First: *The Batch Code must end in a number…*. Second: *Batch Code: S5A01 · 0 of 3 passed*. |
| 8.3 | Stock only, 4 modules, all pass. **COMPLETE BATCH**; wait for the report. | *S5A02 · 1 of 3 passed*. Console: slots 1–3 batch ID `S5A01`, slot 4 `S5A02`. |
| 8.4 | 4 modules, make slot 2 fail (e.g. unplug the antenna for the RF test). Complete it. | Console: slot 1 `S5A02`, failed slot 2 `S5A02`, slot 3 `S5A02`, slot 4 `S5A03`. Station: *S5A03 · 1 of 3*. |
| 8.5 | Start a batch, Supervisor **aborts** it after the RF test. Then **RESTART TRAY** a batch twice and complete it. | The aborted batch changes nothing; the restarted batch counts its passed modules once. |
| 8.6 | Operator 1 logs out, Operator 2 logs in. | No **ENTER BATCH CODE**: the running code and count carry on. |
| 8.7 | Operator presses **Change Batch Code (Supervisor)**; cancel the Supervisor dialog. Then do it with the Supervisor's phone/PIN, reason `test`, code `S6B01`. | Cancel: nothing changes. Afterwards *S6B01 · 0 of 3*. |
| 8.8 | Close the session, start a new one with threshold `5`. | **ENTER BATCH CODE** again; the old code is gone. |
| 8.9 | Power cut right after **COMPLETE BATCH** (cable pulled first, as 6.2). Restart, reconnect, log in. | The count shown includes that batch exactly once; the batch is reported with the codes shown before the power cut. |
| 8.10 | Re-worked module (as 5.4) in a later Batch Code. | Console: the module takes the batch ID of the report that carried it as re-programmed (Box rule from 8.0). |
| 8.11 | Threshold `3`: complete batches until a code is full (8.3). | Pop-up **Batch/Lot S5A01 is complete** right after that batch; it appears once per code, not again for later failures on the full code. |
| 8.12 | Press **PRINT BATCH**. | Excel opens one A4 landscape page: Batch/Lot No `S5A01`, this week's Week No, Quantity `3`, the 3 final MACs (Pricol MAC in Stock + Pricol mode) matching the Box console. Print preview shows **1 page**. |
| 8.13 | Clear the Week No cell, type `48`, print. Close the pop-up; as Supervisor, **Production records** → Batch Code `S5A01` → **Print Batch MAC list**. | Edited header prints. The list opens again (new file in `dataatch_lists`). |
| 8.14 | Threshold `1000`, a full Batch/Lot (or bench simulation). Print. | All 1000 MACs on a single A4 landscape sheet and readable. |

## 8B. Programming reliability and RETRY FAILED (0.2.5)

| # | Steps | Expected |
|---|---|---|
| 8B.1 | 8 modules, Stock + Pricol, `MPCLI_MAX_PARALLEL=4` (default). Run 10 trays; note failures per tray at Stock and Pricol programming. | Fewer failures than 0.2.4 (was ~2 of 8 per tray). Screens unchanged; slots show *Programming firmware* while waiting their turn. |
| 8B.2 | Note the time from **PROGRAM STOCK FIRMWARE** to **RESET MODULES FOR RF TEST** for a full tray. | Write it down; compare with 0.2.4. If failures are gone and time matters, try `MPCLI_MAX_PARALLEL=6` in `.env`, restart, repeat 8B.1. If failures remain, try `2`. |
| 8B.3 | Make slots 2 and 5 fail Stock programming (lift them or leave them out of boot mode). | At **RESET MODULES FOR RF TEST**: amber **RETRY FAILED (2)**; no RETRY on the slot cards. |
| 8B.4 | Re-seat 2 and 5, press **RETRY FAILED**, answer **Yes**. | The question lists *SLOT 2, 5*. Both run at the same time (*Retry 1: ...*); slots 1, 3, 4, 6–8 are not touched. Button disappears when both pass. |
| 8B.5 | Repeat 8B.3 but re-seat only slot 2. | After the retry: **RETRY FAILED (1)** for slot 5. Press again after re-seating: *Retry 2* on slot 5 only. |
| 8B.6 | Two modules fail the APP test; press **RETRY FAILED** and reset both when their slots say *Reset this module now*. | Both re-tested together. |

## 9. Known items to watch

- The bench tool's automated tests pass, but their test process does not exit on its own (a thread left running; this predates the Box work). On the real jig, check that the bench tool closes cleanly after **RESTART WORKFLOW** during programming (guide F3), and report it if the window closes but the process stays in Task Manager.
