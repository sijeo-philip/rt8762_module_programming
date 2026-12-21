SDK version 8.0.0

# Station Application Developer Guide

**Reader:** a Python developer at Unisem building the station application, who has not seen this system before.
**SDK:** `unisemble_client` 8.0.0, for the 8.0 box. A station on an older SDK does not work with an 8.0 box, and an 8.0 station does not work with an older box: upgrade the box and every station together.
**Status:** describes the SDK and box as built.

Contents:

1. Overview
2. Before you start
3. Class diagram
4. How a station uses the SDK, step by step
5. Class reference
6. Errors
7. Appendix: HTTP wire format (for non-Python clients)
8. Appendix: Changes from 5.x
9. Appendix: What changed in 7.0
10. Appendix: What changed in 8.0

The rules a production station application keeps (for design reviews and acceptance testing) are in [STATION-APP-REQUIREMENTS.md](STATION-APP-REQUIREMENTS.md).

---

## 1. Overview

**The box** is the local server on the site. It owns the site's BLE MAC addresses, hands each station its own blocks of them, and keeps the record of which address is on which module. It is paired with a head-office server; the station application never talks to head office.

**The station application** runs on one production PC with one jig. It programs MAC addresses into modules, using only addresses the box gave it. Its process (detect, program, test, re-test, whatever Unisem needs) is its own; the box does not know or care about the steps.

**The SDK** (`unisemble_client`) is a Python package with one class, `UnisembleClient`, and four small data classes. It makes the HTTP calls, the request ids and the retries. It never talks to the hardware.

```
+-----------------------+        +-------------------+      HTTP / JSON      +-------+
|  Station application  | -----> |  UnisembleClient  | --------------------> |  Box  |
|  (jig, screens,       |  calls |                   |  station key on       |       |
|   saved state)        | <----- |                   |  every request        |       |
+-----------------------+ results+-------------------+ <-------------------- +-------+
```

The station talks to the box at only a few moments:

- when someone logs in, changes their PIN, or logs out;
- when it needs a new block of addresses, and when it switches from one block to the next;
- **once per finished tray**, to say which module got which address and whether it passed;
- when a supervisor clears a hold at the station.

### Words used in this guide

| Word | Meaning |
|---|---|
| Station key | A secret issued for one station on the box console. It names the site and the station. The SDK sends it on every call. |
| Master range | A named pool of addresses on the box for one product family. A module gets its address from the master range it is built for. |
| Block | A run of consecutive addresses, from `first_mac` to `last_mac` (both included), given to this station from one master range. The station owns it and uses it from the bottom up. |
| Current block | The block the station is programming from. |
| Reserve block | The next block, fetched before the current one runs out, so the line never waits for the box. |
| Promote | Telling the box the station has moved from one block to the next. The old block is closed and its unused addresses are never handed out again. |
| Report | The message sent once a tray is fully finished: for each module, its QR label, the MAC programmed into it, and whether it passed. |
| Hold | The box's signal that the line must stop until a supervisor has looked. A rejected module puts the station on hold; a supervisor can also put it on hold from the box console. |

---

## 2. Before you start

| You need | Where it comes from |
|---|---|
| The box URL | The "Workstation app (SDK base_url)" line on the box installer's finish page, e.g. `http://<box-host>:3001`. |
| A station key | Box console → **Stations**. Creating a station shows its key once. **Rotate key** issues a new one and the old one stops working at once. |
| Operator and supervisor phone numbers and PINs | Registered at head office; they reach the box from there. A PIN is 6 digits. |
| The master-range name for each product | Box console → **Pools**. |

```bash
pip install unisemble_client-8.0.0-py3-none-any.whl
python unisem-station-src/examples/jig_cycle.py --demo     # runs against an in-memory demo box
```

---

## 3. Class diagram

The application creates a `UnisembleClient`, passes `Module` objects in, and gets `User`, `Block` and `ReportResult` objects back. Every error is a `UnisembleError`.

![Class diagram](images/class-diagram.png)

<details><summary>Mermaid source</summary>

```mermaid
classDiagram
    direction LR
    class Module {
        +str qr
        +str mac
        +bool passed
        +str note
        +str batch_id
        +str repeated_qr
    }
    class UnisembleClient {
        +UnisembleClient(box_url, station_key)
        +login(phone, pin) User
        +change_pin(current_pin, new_pin) User or None
        +request_block(size, master_range) Block
        +promote_block(old_block_id, new_block_id)
        +report(modules) ReportResult
        +clear_hold(phone, pin) bool
        +logout()
    }
    class Block {
        +int block_id
        +str first_mac
        +str last_mac
        +int size
        +str master_range
    }
    class User {
        +str user_id
        +str name
        +str phone
        +str role
    }
    class ReportResult {
        +list accepted
        +list reprogrammed
        +list set_aside
        +list rejected
        +bool on_hold
        +str hold_reason
    }
    class Rejected {
        +Module module
        +str reason
        +OriginalRecord original
    }
    class UnisembleError
    class ClientBusy
    class BoxUnreachable {
        +str detail
    }
    class PinChangeRequired
    class WrongPin
    class AccountLocked {
        +int retry_after_seconds
    }
    class NotLoggedIn
    class SessionExpired
    class Refused {
        +str reason
        +str detail
        +int open_block_id
        +int reserve_block_id
    }
    Module ..> UnisembleClient : you pass in
    UnisembleClient ..> User : you get back
    UnisembleClient ..> Block : you get back
    UnisembleClient ..> ReportResult : you get back
    ReportResult o-- Module : your modules, sorted
    ReportResult o-- Rejected
    UnisembleClient ..> UnisembleError : raises
    UnisembleError <|-- ClientBusy
    UnisembleError <|-- BoxUnreachable
    UnisembleError <|-- PinChangeRequired
    UnisembleError <|-- WrongPin
    UnisembleError <|-- AccountLocked
    UnisembleError <|-- NotLoggedIn
    UnisembleError <|-- SessionExpired
    UnisembleError <|-- Refused
```

</details>

---

## 4. How a station uses the SDK, step by step

This section follows one station through a shift. The snippets follow `unisem-station-src/examples/jig_cycle.py`; names such as `save_state()`, `program()`, `show()` and `ask_pin()` stand for the application's own code.

### 4.1 Start-up

The application creates one client for the life of the program. Nothing is sent yet.

```python
from unisemble_client import UnisembleClient, Module, errors

client = UnisembleClient("http://<box-host>:3001", "<station-key>")
```

It then loads its saved state (section 4.4): the current block, the reserve block if it has one, the position reached in the current block, any promote it still owes the box, and any finished modules not yet reported.

### 4.2 Login

The operator types their phone number and PIN. The client keeps the session for later calls; `login()` returns the `User` who is now logged in (5.5), so the application can show the screens for their `role`. A client holds one person: `login()` first logs out whoever was logged in on it, whatever the outcome of the new login.

```python
try:
    user = client.login(phone, pin)
except errors.PinChangeRequired:
    new_pin = ask_new_pin()
    user = client.change_pin(pin, new_pin)   # also logs the operator in, and returns the User
except errors.WrongPin:
    show("Phone number or PIN not recognised.")
except errors.AccountLocked as e:
    show(f"Too many wrong PINs. Try again in {e.retry_after_seconds // 60 + 1} minutes.")
```

A login at a station that already has someone logged in ends the earlier session.

### 4.3 Changing a PIN

There is one call for both cases. The person always gives their current PIN.

- **Forced.** The first login with a PIN issued at head office raises `PinChangeRequired`. The application asks for a new PIN and calls `change_pin(pin_just_typed, new_pin)`. Once the change succeeds the client logs the operator in with the new PIN and `change_pin()` returns the `User`, so the application carries on as after a normal login.
- **Voluntary.** An operator who thinks their PIN has been seen can change it at any time while logged in: `client.change_pin(current_pin, new_pin)`. The session carries on and `change_pin()` returns `None`.

`change_pin()` changes the PIN of the person of the last `login()`: logged in, or refused with `PinChangeRequired`. A wrong current PIN raises `WrongPin` and counts towards the same lock-out as a wrong login. `change_pin()` with no one logged in (before any `login()`, after `logout()` or after `SessionExpired`) raises `NotLoggedIn`, because the client does not know whose PIN to change.

### 4.4 Getting a block and saving the position

The application asks for a block for the master range of the product being built. It chooses the size: a larger block means fewer trips to the box (1,000 to 20,000 is normal).

```python
block = client.request_block(5000, "UNISEM-A")
state.current = block
state.position = 0                 # how many addresses of the block are used
save_state(state)
```

From here the block is the application's. It hands out addresses itself, from `first_mac` upwards, and **saves the new position to disk before programming** each tray:

```python
from unisemble_client import mac_to_int, int_to_mac

n = len(tray)                                        # up to 8
first = mac_to_int(state.current.first_mac) + state.position
state.position += n
save_state(state)                                    # saved BEFORE the first module is programmed
macs = [int_to_mac(first + i) for i in range(n)]
```

Saving first means a crash or power cut can only leave some addresses unused; it can never hand the same address to two modules. That is the one rule that keeps addresses unique, and the box cannot enforce it for the application.

Addresses skipped in the middle of the current block (for example after a crash) are noticed by the box: when a report jumps past addresses that were never reported, the box puts the station on hold so a supervisor can look. Leaving the unused tail of a block behind when switching blocks does not do this.

### 4.5 Fetching the reserve and switching blocks

When the current block runs low (the threshold is the application's choice), it calls `request_block()` again with the same master range. The box gives it a second block, the reserve.

```python
if remaining(state) <= LOW_WATER and state.reserve is None:
    state.reserve = client.request_block(5000, "UNISEM-A")
    save_state(state)
```

The box refuses a third block while an un-switched reserve is held (`Refused`, reason `reserve_already_held`).

When the current block is used up, the application moves to the reserve **at once**, in the same saved write, and then tells the box:

```python
old, new = state.current, state.reserve
state.current, state.reserve, state.position = new, None, 0
state.owed_promote = (old.block_id, new.block_id)
save_state(state)

client.promote_block(*state.owed_promote)
state.owed_promote = None
save_state(state)
```

If the box cannot be reached, the promote stays owed in the saved state and is sent once the box answers, before any new `request_block()`. The line does not wait for it: the box accepts reports of addresses from the station's reserve block before the promote arrives. A tray never spans two blocks; a short last tray, or leaving the last few addresses of a block unused, are both fine.

### 4.6 Reporting a finished tray

When the station's own process for a tray is completely finished, whatever steps it ran, the application reports it once:

```python
result = client.report([
    Module(qr="U2610300001", mac="70B3D5A00001", passed=True, batch_id="S5A01"),
    Module(qr="U2610300002", mac="70B3D5A00002", passed=False, note="AT test: no RF", batch_id="S5A01"),
])
```

Every module that had an address programmed into it goes in, passed or failed. `note` is free text for a person reading the record later. A report may hold modules from several trays, up to 500 modules (see 4.9).

Every module carries its **batch ID**: the production batch it belongs to, e.g. `"S5A01"` (station S5A, batch 01). It is required. It is free text, 1 to 64 printable ASCII characters (letters, digits, spaces, punctuation); surrounding spaces are removed. A module with no batch ID, or one that breaks that rule, raises `InvalidBatchIdError` before anything is sent, naming the module's QR; nothing is reported and the client is ready for the next call. Pass it by name (`batch_id="S5A01"`). The batch ID shows on every trace screen and report, beside the module's week (WWYY, the week of the year it was first reported).

A module keeps the batch ID and week of its **first** report. A re-test reported later in another batch keeps the module's first batch ID (the re-test's batch is still recorded with that report). A re-programmed module (same QR, new address) is a new record: it takes the batch ID and week of the report that carries it.

**A QR the box already has on another address.** A module whose QR may already be in use carries `repeated_qr`: `None` (nothing to say), `"reprogrammed"` or `"supplier_duplicate"`. Section 4.12 explains when each applies, with the box's answer for every case.

The client gives each `report()` call an id and re-sends it if the answer is lost. Sending the same report again returns the same answer.

### 4.7 Handling the result

The result sorts the application's own `Module` objects into four lists:

| List                  | Meaning                                                                                                                                               | What the application usually does                                                                 |
| --------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------- |
| `result.accepted`     | The box recorded the module with this address. A failed module is recorded too, as failed.                                                            | Nothing more.                                                                                     |
| `result.reprogrammed` | Sent with `repeated_qr="reprogrammed"`: the box recorded the new address and marked the old one as unused.                                            | Nothing more; normal when a module is re-programmed after a fault.                                |
| `result.set_aside`    | The module is recorded as kept aside: a supplier duplicate, counted in no batch. The original is untouched.                                            | Keeps the module apart. No hold.                                                                  |
| `result.rejected`     | `Rejected(module, reason, original)`. `"duplicate"`: the address is already on another module. `"not_this_station"`: the address was never given to this station. `"qr_already_used"`: the QR is live on another address (`original` gives its `mac`, `station`, `first_reported_at`, `batch_id`, `state`); the module is already kept aside. | `duplicate` / `not_this_station`: shows the operator which module, and keeps it apart; the box has already put the station on hold. `qr_already_used`: asks the supervisor (no hold): re-programmed → send the module again with `repeated_qr="reprogrammed"`; supplier duplicate → nothing more (4.12). |

```python
for r in result.rejected:
    if r.reason == "qr_already_used":
        ask_supervisor(r.module, r.original)   # re-programmed, or supplier duplicate?
    else:
        show_rejected(r.module.qr, r.module.mac, r.reason)
if result.on_hold:
    open_hold_screen(result.hold_reason)
```

`result.on_hold` is true while the station has any open hold, whether from this report, an earlier one, or a supervisor on the box console. `hold_reason` says why in words: when this report caused the hold, it explains this report's rejection; otherwise it gives the oldest open hold.

| Reason | Words for the operator |
|---|---|
| `duplicate` | "This address is already on another module. Two modules must never share an address. Take this module out and keep it apart." |
| `not_this_station` | "This address was never given to this station. Take this module out and keep it apart." |
| `qr_already_used` | "This QR is already on another module. The module is kept aside. Supervisor: was it re-programmed, or is it a supplier duplicate?" |

### 4.8 The hold screen and `clear_hold`

While on hold the application stops starting new trays. Trays already in progress may finish and be reported; the box still records them.

The hold screen shows the reason and a button for the supervisor. The supervisor types their own phone number and PIN on the station:

```python
try:
    if client.clear_hold(sup_phone, sup_pin):
        close_hold_screen()
    else:
        show("This person cannot clear holds: not a supervisor, or they must set a new PIN first.")
except errors.WrongPin:
    show("Phone number or PIN not recognised.")
```

`True` means every hold on this station is cleared (or there was none). The box records who cleared it and when. `False` means the person may not clear holds, and nothing changed: they are not a supervisor, or they are a supervisor who must set a new PIN before doing anything else. A wrong PIN locks that phone out exactly as a wrong login would. The operator stays logged in throughout; the supervisor is never logged in to the station.

Clearing the hold at the station does not decide what happens to a rejected module; that is done on the box console.

### 4.9 When the box cannot be reached, and `ClientBusy`

The SDK retries a call that gets no answer for about 20 seconds, then raises `BoxUnreachable`. During that time the client is **busy**: any other call on it raises `ClientBusy` at once, without sending anything.

This is why the application normally runs `report()` on a worker thread and does not wait for it. The jig keeps going. Modules finished while the client is busy, or while the box is unreachable, are kept by the application and sent once the box answers. A report holds at most 500 modules (`MAX_MODULES_PER_REPORT`); a longer outage can leave more than that, so the application sends them in several reports of up to 500 each. A `report()` with more than 500 raises `Refused("bad_request")` before anything is sent.

```python
from unisemble_client.client import MAX_MODULES_PER_REPORT   # 500

def send_pending():
    while state.pending:                            # finished, not yet reported
        batch = state.pending[:MAX_MODULES_PER_REPORT]
        try:
            result = client.report(batch)
        except (errors.ClientBusy, errors.BoxUnreachable):
            return                                  # keep the rest; try again after the next tray
        except errors.SessionExpired:
            ask_operator_to_log_in()                # keep the rest; they are sent after the next login
            return
        state.pending = state.pending[len(batch):]
        save_state(state)
        handle(result)
        if result.on_hold:
            return                                  # the rest are sent once the hold is cleared
```

After `BoxUnreachable` the box may or may not have recorded those modules. Sending them again is safe: a module the box already has comes back `accepted`.

A report is only recorded against a logged-in operator. If the box has ended the operator's session (idle for 2 hours, the 12-hour limit or a shift boundary, the account disabled, or another login at this station), `report()` raises `SessionExpired` and nothing is recorded. The operator logs in again and the application sends the same modules. Report finished modules before `logout()`.

The line keeps running while the box is unreachable, for as long as the application has addresses: to the end of the current block, then through the reserve (switching at once, 4.5). When both are used up, the application stops and tells the operator it is waiting for the box. It never invents an address.

### 4.10 Logout

```python
client.logout()
```

The box records the logout time. The client forgets the session whatever the answer, and does nothing if no one is logged in.

### 4.11 Lost saved state

If the saved state is lost, damaged, restored from a backup or copied from another PC, the application does **not** try to rebuild its position: it could re-use addresses already programmed. It asks for a fresh block and closes whatever the box thinks it holds:

```python
try:
    state.current = client.request_block(5000, "UNISEM-A")
except errors.Refused as e:
    if e.reason != "reserve_already_held":
        raise
    client.promote_block(e.open_block_id, e.reserve_block_id)   # closes the old current block
    state.current = client.request_block(5000, "UNISEM-A")
state.position, state.reserve = 0, None
save_state(state)
```

The block it gets may be one the box files as a reserve; the application can program from it straight away. The next time it asks for a reserve, the box answers `reserve_already_held` again; the application promotes as above and asks once more. The old blocks' unused addresses are lost, which is acceptable; re-using any is not.

### 4.12 A repeated QR code

**Why a QR can repeat.** The box treats a module's QR label as the module's identity, so it expects to see each QR on one MAC address. On a real floor a QR comes back in three ways. The label supplier printed the same QR twice, so two different modules carry it. A module that was already programmed is put on the jig again by mistake and gets a second MAC address. Or a whole batch is programmed again, for example for another client.

**What the box does if the application says nothing.** The application reads the QR after programming, so by the time a repeated QR is noticed the new MAC address is already used and must still be reported. If the QR is in use on another address and the module is reported with nothing said, the box does not guess. It records the new module as **kept aside**: not counted in any batch or as production, and the original module is not touched. It returns the module in `result.rejected` with the reason `"qr_already_used"` and the original's details, so a supervisor can decide. The station is not put on hold.

**The one field.** When the application knows what happened, it says so in the module's `repeated_qr`: `"reprogrammed"` (the same module, programmed again; the new address replaces the old one) or `"supplier_duplicate"` (a second module with a QR already used; keep it aside). Usually the application knows when its own records show the QR was already programmed at this station, and the operator says which it is. When the original was programmed at another station, the application usually does not know; it sends nothing, and the `"qr_already_used"` answer brings the question to the supervisor.

#### The eight cases

Every example below was run against a box with two stations, STN-03 and STN-04, and the output under each is what the box returned. `show()` only prints the result.

```python
from unisemble_client import UnisembleClient, Module

client = UnisembleClient("http://<box-host>:3001", "<STN-03 station key>")         # station STN-03
other_station = UnisembleClient("http://<box-host>:3001", "<STN-04 station key>")  # station STN-04
client.login("+919899900001", "135246")
other_station.login("+919899900001", "135246")
print(client.request_block(200, "PRICOL-8762C"))
print(other_station.request_block(200, "PRICOL-8762C"))

def show(result):
    for name in ("accepted", "reprogrammed", "set_aside"):
        for m in getattr(result, name):
            print(f"{name:<13} {m.qr} {m.mac}")
    for r in result.rejected:
        print(f"{'rejected':<13} {r.module.qr} {r.module.mac} {r.reason}")
        if r.original:
            print(f"{'':<13} {r.original}")
    print("on_hold:", result.on_hold, result.hold_reason or "")
```
```
Block(block_id=1, first_mac='F05ECD000000', last_mac='F05ECD0000C7', size=200, master_range='PRICOL-8762C')
Block(block_id=2, first_mac='F05ECD0000C8', last_mac='F05ECD00018F', size=200, master_range='PRICOL-8762C')
```

**Case 1: a new module.**

- *On the floor:* a module with a QR the box has never seen is programmed and passes.
- *The application sends* a plain report:
  ```python
  result = client.report([
      Module(qr="U2651700001", mac="F05ECD000000", passed=True, batch_id="S03-01"),
  ])
  show(result)
  ```
- *The box returns:*
  ```
  accepted      U2651700001 F05ECD000000
  on_hold: False
  ```
- *Next:* nothing.

**Case 2: a re-test.**

- *On the floor:* a module fails, is tested again on the jig with the same address, and passes.
- *The application sends* the same QR and the same MAC again. `repeated_qr` is not needed: same QR on the same address is a re-test.
  ```python
  result = client.report([
      Module(qr="U2651700002", mac="F05ECD000001", passed=False, note="RF low", batch_id="S03-01"),
  ])
  show(result)
  # ... the module is re-tested on the jig, same address, and passes:
  result = client.report([
      Module(qr="U2651700002", mac="F05ECD000001", passed=True, batch_id="S03-01"),
  ])
  show(result)
  ```
- *The box returns:*
  ```
  accepted      U2651700002 F05ECD000001
  on_hold: False
  accepted      U2651700002 F05ECD000001
  on_hold: False
  ```
- *Next:* nothing. The module's record now shows the passing result.

**Case 3: a supplier duplicate, the original made at this station.**

- *On the floor:* the operator scans a QR this station has already programmed, and the first module is still there. Two modules, one label.
- *The application sends* the second module with `repeated_qr="supplier_duplicate"`:
  ```python
  result = client.report([
      Module(qr="U2651700003", mac="F05ECD000002", passed=True, batch_id="S03-01"),
  ])
  show(result)
  # ... a second module with the same printed QR is programmed at this station:
  result = client.report([
      Module(qr="U2651700003", mac="F05ECD000003", passed=True, batch_id="S03-01",
             repeated_qr="supplier_duplicate"),
  ])
  show(result)
  ```
- *The box returns:*
  ```
  accepted      U2651700003 F05ECD000002
  on_hold: False
  set_aside     U2651700003 F05ECD000003
  on_hold: False
  ```
- *Next:* keep the second module apart. It is not shipped under this QR. It may later get a new label and be programmed again (case 8). The first module is untouched.

**Case 4: a supplier duplicate, the original made at another station.**

- *On the floor:* STN-04 programmed a module. A second module with the same printed QR reaches STN-03, which has no record of that QR.
- *The application sends* a plain report; it has nothing to say:
  ```python
  result = other_station.report([
      Module(qr="U2651700004", mac="F05ECD0000C8", passed=True, batch_id="S04-01"),
  ])
  show(result)
  # ... a second module with the same printed QR is programmed at STN-03,
  #     which has never seen this QR:
  result = client.report([
      Module(qr="U2651700004", mac="F05ECD000004", passed=True, batch_id="S03-01"),
  ])
  show(result)
  ```
- *The box returns* a refusal with the original's details. The new module is already recorded as kept aside. No hold.
  ```
  accepted      U2651700004 F05ECD0000C8
  on_hold: False
  rejected      U2651700004 F05ECD000004 qr_already_used
                OriginalRecord(mac='F05ECD0000C8', station='STN-04', first_reported_at='2026-12-17T23:51:26+05:30', batch_id='S04-01', state='confirmed')
  on_hold: False
  ```
- *Next:* show the supervisor the original: its address, station, when it was first reported, its batch and its state. If the supervisor says **supplier duplicate**, there is nothing more to send; keep the module apart. Sending it again, with or without `repeated_qr="supplier_duplicate"`, is harmless:
  ```python
  result = client.report([
      Module(qr="U2651700004", mac="F05ECD000004", passed=True, batch_id="S03-01"),
  ])
  show(result)
  result = client.report([
      Module(qr="U2651700004", mac="F05ECD000004", passed=True, batch_id="S03-01",
             repeated_qr="supplier_duplicate"),
  ])
  show(result)
  ```
  ```
  rejected      U2651700004 F05ECD000004 qr_already_used
                OriginalRecord(mac='F05ECD0000C8', station='STN-04', first_reported_at='2026-12-17T23:51:26+05:30', batch_id='S04-01', state='confirmed')
  on_hold: False
  set_aside     U2651700004 F05ECD000004
  on_hold: False
  ```
  If the supervisor says it is **the same module, programmed again**, see case 6.

**Case 5: a module programmed again by mistake, at the same station.**

- *On the floor:* a module this station already programmed is put on the jig again and gets a new address. The application sees the QR in its own records and the operator confirms it is the same module.
- *The application sends* it with `repeated_qr="reprogrammed"`:
  ```python
  result = client.report([
      Module(qr="U2651700005", mac="F05ECD000005", passed=True, batch_id="S03-01"),
  ])
  show(result)
  # ... the same module is put on the jig again by mistake and gets a new address:
  result = client.report([
      Module(qr="U2651700005", mac="F05ECD000006", passed=True, batch_id="S03-02",
             repeated_qr="reprogrammed"),
  ])
  show(result)
  ```
- *The box returns:*
  ```
  accepted      U2651700005 F05ECD000005
  on_hold: False
  reprogrammed  U2651700005 F05ECD000006
  on_hold: False
  ```
- *Next:* nothing. The new address is now the module's. The old address is marked not in use and is never handed out again. The module now belongs to the batch of this report (`S03-02`); the old record keeps its own.

**Case 6: a module programmed again by mistake, the original made at another station.**

- *On the floor:* a module programmed at STN-04 is programmed again at STN-03, which has no record of it.
- *The application sends* a plain report, gets `"qr_already_used"`, asks the supervisor, and on "the same module" sends the **same** module again with `repeated_qr="reprogrammed"`:
  ```python
  result = other_station.report([
      Module(qr="U2651700006", mac="F05ECD0000C9", passed=True, batch_id="S04-01"),
  ])
  show(result)
  # ... the same module is programmed again at STN-03, which knows nothing of it:
  module = Module(qr="U2651700006", mac="F05ECD000007", passed=True, batch_id="S03-02")
  result = client.report([module])
  show(result)
  # ... the supervisor looks at the original and says: the same module, programmed again.
  import dataclasses
  result = client.report([dataclasses.replace(module, repeated_qr="reprogrammed")])
  show(result)
  ```
- *The box returns:*
  ```
  accepted      U2651700006 F05ECD0000C9
  on_hold: False
  rejected      U2651700006 F05ECD000007 qr_already_used
                OriginalRecord(mac='F05ECD0000C9', station='STN-04', first_reported_at='2026-12-17T23:51:27+05:30', batch_id='S04-01', state='confirmed')
  on_hold: False
  reprogrammed  U2651700006 F05ECD000007
  on_hold: False
  ```
- *Next:* nothing. The module that was kept aside at the first report is now the live one; the address at STN-04 is marked not in use. Keep the module's batch ID unchanged when sending it again.

**Case 7: a whole batch programmed again for another client.**

- *On the floor:* batch `S04-07`, made at STN-04, is programmed again at STN-03 with new addresses and a new batch ID for another client.
- *The application sends* every module with `repeated_qr="reprogrammed"` and the new batch ID:
  ```python
  result = other_station.report([
      Module(qr="U2651700701", mac="F05ECD0000CA", passed=True, batch_id="S04-07"),
      Module(qr="U2651700702", mac="F05ECD0000CB", passed=True, batch_id="S04-07"),
      Module(qr="U2651700703", mac="F05ECD0000CC", passed=False, note="AT test: no RF", batch_id="S04-07"),
  ])
  show(result)
  # ... the whole batch is reprogrammed at STN-03 for another client:
  result = client.report([
      Module(qr="U2651700701", mac="F05ECD000008", passed=True, batch_id="S03-CLIENTB",
             repeated_qr="reprogrammed"),
      Module(qr="U2651700702", mac="F05ECD000009", passed=True, batch_id="S03-CLIENTB",
             repeated_qr="reprogrammed"),
      Module(qr="U2651700703", mac="F05ECD00000A", passed=True, batch_id="S03-CLIENTB",
             repeated_qr="reprogrammed"),
  ])
  show(result)
  ```
- *The box returns:*
  ```
  accepted      U2651700701 F05ECD0000CA
  accepted      U2651700702 F05ECD0000CB
  accepted      U2651700703 F05ECD0000CC
  on_hold: False
  reprogrammed  U2651700701 F05ECD000008
  reprogrammed  U2651700702 F05ECD000009
  reprogrammed  U2651700703 F05ECD00000A
  on_hold: False
  ```
- *Next:* nothing. On the box console's batch report, `S03-CLIENTB` now shows 3 modules, 3 passed, and `S04-07` stays listed with 0 modules: its old records are not in use.

**Case 8: a kept-aside module gets a new label.**

- *On the floor:* the module kept aside in case 3 gets a new QR label and is programmed again with a new address.
- *The application sends* a plain report. To the box it is a new module:
  ```python
  # The module kept aside in case 3 (U2651700003 on F05ECD000003) gets a new
  # QR label and is programmed again with a new address:
  result = client.report([
      Module(qr="U2651700801", mac="F05ECD00000B", passed=True, batch_id="S03-02"),
  ])
  show(result)
  ```
- *The box returns:*
  ```
  accepted      U2651700801 F05ECD00000B
  on_hold: False
  ```
- *Next:* nothing. The kept-aside record on the old address stays as it was.

  The module must get a **new address** with its new label. Reporting the new label on the old address makes two QRs share one address, which is an address problem, not a repeated QR, and stops the line until a supervisor clears it:
  ```python
  # Wrong: the new label reported on the old address, without programming a new one.
  result = client.report([
      Module(qr="U2651700802", mac="F05ECD000003", passed=True, batch_id="S03-02"),
  ])
  show(result)
  # ... the supervisor takes the module out and clears the hold at the station:
  print(client.clear_hold("+919899900002", "135246"))
  ```
  ```
  rejected      U2651700802 F05ECD000003 duplicate
  on_hold: True Address F05ECD000003 is already on module U2651700003; it was reported again on module U2651700802 (batch S03-02). Two modules must never share an address.
  True
  ```

#### Reference

**`Module.repeated_qr`**

| Value | Use it when | If the QR is in use on another address | If the box has never seen the QR |
|---|---|---|---|
| `None` (default) | Nothing to say. | Kept aside; `rejected` with `"qr_already_used"` and `original`. | `accepted`, a new module. |
| `"reprogrammed"` | The same module, programmed again with a new address. | `reprogrammed`: the new address replaces the old one; the old one is marked not in use. | `accepted`, a new module. |
| `"supplier_duplicate"` | A second module printed with a QR already used. | `set_aside`: kept aside; the original is untouched. | `set_aside`: kept aside anyway. |

Any other value (including `"Reprogrammed"`) raises `ValueError` before anything is sent:

```python
try:
    client.report([Module(qr="U2651700009", mac="F05ECD00000C", passed=True,
                           batch_id="S03-02", repeated_qr="Reprogrammed")])
except ValueError as e:
    print("ValueError:", e)
```
```
ValueError: Module U2651700009: repeated_qr must be None, 'reprogrammed' or 'supplier_duplicate', got 'Reprogrammed'
```

The two "never seen" cases, as run:

```python
result = client.report([
    Module(qr="U2651700010", mac="F05ECD00000C", passed=True, batch_id="S03-02",
           repeated_qr="reprogrammed"),
])
show(result)
result = client.report([
    Module(qr="U2651700011", mac="F05ECD00000D", passed=True, batch_id="S03-02",
           repeated_qr="supplier_duplicate"),
])
show(result)
```
```
accepted      U2651700010 F05ECD00000C
on_hold: False
set_aside     U2651700011 F05ECD00000D
on_hold: False
```

**`result.set_aside`.** Modules the box recorded as kept aside: the address is accounted for, the module is not counted in any batch or as production, and the original is untouched. No hold. The application keeps the module apart.

**The `"qr_already_used"` refusal.** `result.rejected` holds a `Rejected(module, reason, original)`. For this reason the new module is **already** recorded as kept aside; nothing has to be sent to keep it so. `original` is an `OriginalRecord` describing the module that holds the QR now:

| Field | Meaning |
|---|---|
| `mac` | Its address, 12 upper-case hex digits. |
| `station` | The station that reported it, e.g. `"STN-04"`. |
| `first_reported_at` | When it was first reported, ISO 8601 with the site's offset, e.g. `"2026-12-17T23:51:26+05:30"`. |
| `batch_id` | Its batch ID; `None` for a module reported before batch IDs existed. |
| `state` | `"confirmed"` (passed), `"quarantined"` (failed, or held for a supervisor), `"scrapped"` (scrapped on the box console) or `"issued"` (recorded with no result yet). |

For the other refusals, `"duplicate"` and `"not_this_station"`, `original` is `None`.

**Two modules with the same QR in one report.** The box takes the modules in the order sent. The first becomes the original; the second is decided against it exactly as if it came in a later report:

```python
result = client.report([
    Module(qr="U2651700012", mac="F05ECD00000E", passed=True, batch_id="S03-02"),
    Module(qr="U2651700012", mac="F05ECD00000F", passed=True, batch_id="S03-02"),
])
show(result)
```
```
accepted      U2651700012 F05ECD00000E
rejected      U2651700012 F05ECD00000F qr_already_used
              OriginalRecord(mac='F05ECD00000E', station='STN-03', first_reported_at='2026-12-17T23:52:17+05:30', batch_id='S03-02', state='confirmed')
on_hold: False
```

**Sending again is safe.** A report sent again gets the same answer, and a kept-aside module is not recorded twice.

**A repeated QR never stops the station.** None of the cases above puts the station on hold. Only an address problem does: an address already on another QR (`"duplicate"`, case 8), an address never given to this station (`"not_this_station"`), or a report that skips addresses (4.4). A supervisor can also hold the station from the box console.

**What a supervisor sees on the box console.** On the **Trace** page, a kept-aside module, searched by its address, shows as NOT IN USE with its reason, e.g. `Supplier duplicate of U2651700003 (live address F05ECD000002)`. The old address of a re-programmed module also shows NOT IN USE, e.g. `Reprogrammed: replaced by F05ECD000007`. Searching by the QR shows the module that holds it now.

**On the wire** (for clients not written in Python), case 4's second report:

```json
{
  "report_id": "43e8b06c-dc0e-489d-a46c-45a7f5f24911",
  "finished_at": "2026-12-17T18:21:26.987Z",
  "modules": [
    { "qr": "U2651700004", "mac": "F05ECD000004", "passed": true, "batch_id": "S03-01" }
  ]
}
```
```json
{
  "report_id": "43e8b06c-dc0e-489d-a46c-45a7f5f24911",
  "results": [
    {
      "qr": "U2651700004",
      "mac": "F05ECD000004",
      "outcome": "rejected",
      "reason": "qr_already_used",
      "original": {
        "mac": "F05ECD0000C8",
        "station": "STN-04",
        "first_reported_at": "2026-12-17T23:51:26+05:30",
        "batch_id": "S04-01",
        "state": "confirmed"
      }
    }
  ],
  "on_hold": false,
  "hold_reason": null
}
```

A module carries `"repeated_qr": "reprogrammed"` or `"supplier_duplicate"` only when it has something to say; leave the field out otherwise.

---

## 5. Class reference

Everything is importable from `unisemble_client`; the errors are also in `unisemble_client.errors`.

### 5.1 `UnisembleClient`

```python
UnisembleClient(box_url: str, station_key: str)
```

The connection to one box for one station. It holds the station key for its whole life and the operator session while someone is logged in. One call runs at a time.

A malformed `box_url` (not `http://` or `https://`, no host, or a port that is not a number) raises `ValueError` at once, when the client is created.

| Method | Returns | Can raise |
|---|---|---|
| `login(phone: str, pin: str)` | `User` | `PinChangeRequired`, `WrongPin`, `AccountLocked`, `Refused` (`not_allowed`: this account cannot operate a station) |
| `change_pin(current_pin: str, new_pin: str)` | `User` after a forced change (it logs the person in), otherwise `None` | `WrongPin`, `AccountLocked`, `NotLoggedIn`, `Refused` (`bad_request`: new PIN not 6 digits) |
| `request_block(size: int, master_range: str)` | `Block` | `Refused` (`master_range_unknown`, `master_range_used_up`, `reserve_already_held`, `bad_request`) |
| `promote_block(old_block_id: int, new_block_id: int)` | `None` | `Refused` (`block_not_found`) |
| `report(modules: list[Module])` | `ReportResult` | `SessionExpired`, `NotLoggedIn`, `Refused` (`bad_request`), `InvalidMacError`, `InvalidBatchIdError`, `ValueError` (bad `repeated_qr`) |
| `clear_hold(phone: str, pin: str)` | `bool` | `WrongPin`, `AccountLocked` |
| `logout()` | `None` | — |

Every method can also raise `ClientBusy`, `BoxUnreachable` and `Refused` (`station_key_rejected`).

`request_block`, `promote_block` and `report` retry when there is no answer; `login`, `change_pin`, `clear_hold` and `logout` try once, because a PIN is never sent twice.

### 5.2 `Module`

```python
Module(qr: str, mac: str, passed: bool, note: str | None = None, batch_id: str | None = None,
       repeated_qr: str | None = None)
```

One finished module, as passed to `report()`. Frozen. `batch_id` is required; it comes last, with a `None` default, only so that `Module(qr, mac, passed, note)` keeps putting the note in `note`. Always pass it by name.

| Attribute | Meaning |
|---|---|
| `qr` | The module's QR label. The box treats it as the module's identity. |
| `mac` | The address programmed into it: 12 hex digits. Lower case and a leading `0x` are accepted; colons are not. |
| `passed` | Whether the module passed the station's own process. |
| `note` | Optional free text, up to 500 characters. |
| `batch_id` | **Required.** The production batch, e.g. `"S5A01"`. 1 to 64 printable ASCII characters; surrounding spaces are removed. Missing or malformed: `report()` raises `InvalidBatchIdError`. |
| `repeated_qr` | `None` (default), `"reprogrammed"` or `"supplier_duplicate"` (4.12). Any other value: `report()` raises `ValueError`. |

### 5.3 `Block`

A block of addresses owned by this station. Returned by `request_block()`. Frozen.

| Attribute | Meaning |
|---|---|
| `block_id` | The id used in `promote_block()`. |
| `first_mac`, `last_mac` | First and last address, 12 upper-case hex digits, both included. |
| `size` | Number of addresses. |
| `master_range` | The master range it came from. |

### 5.4 `ReportResult`

The box's answer to `report()`.

| Attribute | Meaning |
|---|---|
| `accepted` | `list[Module]` — recorded. |
| `reprogrammed` | `list[Module]` — recorded with a new address; the old address is marked unused. |
| `set_aside` | `list[Module]` — recorded as kept aside (a supplier duplicate, counted in no batch; 4.12). |
| `rejected` | `list[Rejected]` — `module`, `reason` (`"duplicate"`, `"not_this_station"` or `"qr_already_used"`) and `original`: an `OriginalRecord(mac, station, first_reported_at, batch_id, state)` for `"qr_already_used"`, else `None`. A `qr_already_used` module is already kept aside at the box. |
| `on_hold` | `bool` — the station has an open hold. |
| `hold_reason` | `str` or `None` — why, in words. |

Every module sent appears in exactly one list, as the same object the application passed in (in `Rejected.module` for a refusal), in the order sent.

### 5.5 `User`

The person logged in. Returned by `login()`, and by `change_pin()` when it logs a first-time user in. Frozen.

| Attribute | Meaning |
|---|---|
| `user_id` | The person's permanent id from head office, as a string of digits. The same on every box, and unchanged when their phone number changes. |
| `name` | Their name as registered at head office. |
| `phone` | Their phone number, e.g. `"+919800000001"`. |
| `role` | `"admin"`, `"supervisor"` or `"user"` on this site. A role changed at head office shows at the next login. |

### 5.6 MAC helpers

| Function | Does |
|---|---|
| `mac_to_int(mac)` | `"70B3D5A00001"` → integer, for counting through a block. |
| `int_to_mac(n)` | Integer → 12 upper-case hex digits. |

---

## 6. Errors

All SDK errors derive from `UnisembleError`, except `InvalidMacError` (a `ValueError`, for a MAC that is not 12 hex digits), `InvalidBatchIdError` (a `ValueError`, for a module whose `batch_id` is missing or not 1 to 64 printable ASCII characters; the message names the module's QR, e.g. `Module U2610300002: batch_id is required`), the plain `ValueError` the constructor raises for a malformed `box_url`, and the plain `ValueError` `report()` raises for a `repeated_qr` that is not `None`, `"reprogrammed"` or `"supplier_duplicate"`. All are raised before anything is sent.

| Error | Meaning | What the application usually does |
|---|---|---|
| `ClientBusy` | Another call on this client has not finished. Nothing was sent. | Tries again later; for a report, keeps the modules for the next one. |
| `BoxUnreachable` | No usable answer after the retries: no connection, a time-out, a server error, or a box that is not ready yet (just installed, waiting for head office). `.detail` says which. | Keeps going on its own addresses; tries again later. |
| `PinChangeRequired` | Correct PIN, but a new one must be set. | Asks for a new PIN; calls `change_pin()`. |
| `WrongPin` | The phone and PIN were not accepted. | Asks again. |
| `AccountLocked` | Too many wrong PINs for that phone. `.retry_after_seconds`. | Shows how long to wait. |
| `NotLoggedIn` | `change_pin()` or `report()` with no one logged in. Nothing was sent. | Logs in first. |
| `SessionExpired` | `report()`: the box has ended the operator's session. Nothing was recorded. | Asks the operator to log in again, then sends the same modules. |
| `Refused` | The box refused the request. `.reason` says why (below); `.detail` is prose for support. | See below. |

| `Refused.reason` | Meaning | What the application usually does |
|---|---|---|
| `master_range_unknown` | No master range of that name on this box. | Stops: the configuration is wrong. Retrying gives the same answer. |
| `master_range_used_up` | Every address in that master range has been handed out. | Tells the operator; head office must add capacity. |
| `reserve_already_held` | The box already thinks this station holds a current and a reserve block. `.open_block_id`, `.reserve_block_id`. | Promotes the held pair (4.11), then asks again. |
| `block_not_found` | A promote named a block this station does not hold, or in the wrong order. | Calls support. |
| `not_allowed` | This account cannot operate a station. | Calls support. |
| `station_key_rejected` | The station key is wrong, rotated or revoked. | Calls support; a new key is issued on the console. |
| `bad_request` | The request was malformed (e.g. a PIN not 6 digits, more than 500 modules). | Calls support. |

---

## 7. Appendix: HTTP wire format

For clients not written in Python. All routes are under `/api/v1`; every request carries `Authorization: Bearer <station key>`; bodies are strict JSON; errors are problem+json `{type, title, status, detail}` with `type` ending in the slug.

| Route | SDK method | Body | Success |
|---|---|---|---|
| `POST /operator/login` | `login` | `phone`, `pin` | 201 `{ operator_session_token, operator, expires_at, clock_in_at }` |
| `POST /operator/change-pin` | `change_pin` | `phone`, `current_pin`, `new_pin` | 200 `{ ok }` |
| `POST /blocks/request` | `request_block` | `request_id` (UUID), `requested_size`, `master_range` | 201 `{ block_id, range_start, range_end, size, … }` |
| `POST /blocks/promote` | `promote_block` | `nonce` (UUID), `old_block_id`, `new_block_id` | 200 `{ outcome: "SATISFIED", … }` |
| `POST /reports` | `report` | `report_id` (UUID), `finished_at`, `modules` (1–500 × `{ qr, mac, passed, note?, batch_id, repeated_qr? }`) + `X-Operator-Session` | 200 `{ report_id, results: [ { qr, mac, outcome, reason?, original? } ], on_hold, hold_reason }`; `outcome` is `accepted`, `reprogrammed`, `set_aside` or `rejected`; `original` `{ mac, station, first_reported_at, batch_id, state }` only with reason `qr_already_used` |
| `POST /station/hold/clear` | `clear_hold` | `phone`, `pin` | 200 `{ cleared, cleared_by?, cleared_at? }` |
| `POST /operator/logout` | `logout` | `{}` + `X-Operator-Session` | 200 `{ clock_out_at, session_duration_s }` |

`batch_id` is required on every module: 1 to 64 printable ASCII characters, no leading or trailing space (the box does not trim it). A report with any module lacking a valid one is refused whole, nothing recorded: 400 `invalid-request`, `detail` e.g. `modules.3.batch_id: batch_id is required`.

A non-Python client makes a fresh UUID per logical request and sends the same id and body when it retries a time-out, a connection error, a 5xx or a 409 whose `type` starts with `pairing-` (box not ready). It does not retry any other 4xx; `login`, `change-pin`, `hold/clear` and `logout` are never retried.

How the SDK maps an answer (`type` slug, the part after the last `/`):

| Status and `type` | SDK error |
|---|---|
| 401 `invalid-credentials` | `WrongPin` |
| 409 `must-change-pin` | `PinChangeRequired` |
| 429 `account-locked` (header `Retry-After`) | `AccountLocked` |
| 401 `operator-session-expired` (on `/reports`) | `SessionExpired` |
| 401 `unauthorized`, 403 `station-mismatch` | `Refused` `station_key_rejected` |
| 403 `operator-identity-required` | `Refused` `not_allowed` |
| 404 `not-found` | `Refused` `master_range_unknown` (block request), `block_not_found` (promote) |
| 409 `pool-exhausted` | `Refused` `master_range_used_up` |
| 409 `reserve-already-held` (`open_block_id`, `reserved_block_id`) | `Refused` `reserve_already_held` |
| 409 with body `outcome: "NOT_YET"` (promote) | `Refused` `block_not_found` |
| 409 `pairing-…`, any 5xx, no answer | retried, then `BoxUnreachable` |
| any other 4xx | `Refused` `bad_request` |

---

## 8. Appendix: Changes from 5.x

- The two checks per tray (`verify` at the golden and read-back stages) and `commit_batch` are replaced by **one `report()` once a tray is fully finished**. The box no longer knows the station's process steps: no stage results, no dispositions, no `Gate`.
- `Module(qr, mac, passed, note)` replaces `VerifyEntry`, `BatchModule` and `ModuleEvent`.
- A QR reported again with a different address is **reprogrammed**, not refused. (8.0: only when the module says `repeated_qr="reprogrammed"`; see 10.)
- The box accepts addresses from the station's reserve block before `promote_block()`, so a station can switch at once when the box is unreachable.
- Holds are cleared at the station with `clear_hold(phone, pin)`, by a supervisor; a supervisor can also put a station on hold from the box console.
- `operator_login`, `operator_change_pin`, `operator_logout` are now `login`, `change_pin(current_pin, new_pin)`, `logout`. The change ticket is gone. `operator_heartbeat` is gone: each report counts as activity.
- Removed: `station_status`, `raise_hold`, `trace`, the cursor report, `degraded` warnings, and the device helpers. The box still puts the station on hold when a report skips addresses (4.4).
- Errors are reduced to eight classes; `ClientBusy` and `SessionExpired` are new.

---

## 9. Appendix: What changed in 7.0

- **Every module carries its batch ID.** `Module` gains `batch_id` (required, by name): `Module(qr, mac, passed, note=None, batch_id="S5A01")`. On the wire, each module in `POST /reports` carries `batch_id`.
- New error `InvalidBatchIdError` (a `ValueError`, beside `InvalidMacError`): a module with no batch ID or a malformed one. Raised by `report()` before anything is sent.
- The box records each module's batch ID and week (WWYY) from its first report, and shows both on its trace screens and reports.
- **Upgrade the box and every station together.** A 7.0 box refuses a report without batch IDs (an older station gets `Refused("bad_request", "400 invalid-request: modules.0.batch_id: batch_id is required")`); an older box refuses a report that carries them. Stop the line, let the stations finish reporting, upgrade the box, install the 7.0 station app on every station, start the line.
- Nothing else changed: the other calls, results and errors are as in 6.1.

---

## 10. Appendix: What changed in 8.0

One change of behaviour and one change of type. Everything else (login, PINs, blocks, promote, holds, logout, the other errors) is as in 7.0.

**What the box does differently.**

- **A repeated QR is no longer a re-program by default.** In 7.x, a QR already in use on another address was taken as the same module programmed again: the new address replaced the old one, silently. In 8.0 the box does that only when the module says `repeated_qr="reprogrammed"`. Sent with nothing said, the new module is kept aside (not counted in any batch or as production, the original untouched) and refused with `"qr_already_used"`. No hold. Section 4.12 has every case.
- **A re-programmed module takes the batch ID and week of the report that carries it.** In 7.x it copied them from the record it replaced. The old record keeps its own.
- A re-test (same QR, same address) is unchanged, and needs no `repeated_qr`.

**What changes in the SDK.**

- `Module` gains `repeated_qr`, last, by name: `None` (default), `"reprogrammed"` or `"supplier_duplicate"`. Any other value raises `ValueError` before anything is sent.
- `ReportResult` gains `set_aside`: modules recorded as kept aside. Every module sent is now in exactly one of **four** lists: `accepted`, `reprogrammed`, `set_aside`, `rejected`.
- `ReportResult.rejected` is a list of `Rejected(module, reason, original)`, no longer of `(module, reason)` pairs. New reason `"qr_already_used"`; `original` is an `OriginalRecord(mac, station, first_reported_at, batch_id, state)` for that reason and `None` otherwise. `Rejected` and `OriginalRecord` are importable from `unisemble_client`.
- On the wire: each module may carry `repeated_qr`; a result's `outcome` may be `set_aside`; a `qr_already_used` result carries `original` (4.12).

**Moving a 7.x application to 8.0.**

1. Install `unisemble_client-8.0.0-py3-none-any.whl`.
2. Change every loop over `result.rejected`. `for m, reason in result.rejected:` now fails; write `for r in result.rejected:` and use `r.module`, `r.reason`, `r.original`.
3. Handle `result.set_aside`: keep those modules apart; do not count them as good or as failed. Code that assumed a module not in `accepted` or `reprogrammed` was rejected must look at `set_aside` first.
4. Handle `"qr_already_used"`: no hold; show the supervisor `r.original` and ask "the same module programmed again, or a supplier duplicate?". For "the same module", send the same module again with `repeated_qr="reprogrammed"`; for "a supplier duplicate", send nothing more.
5. Wherever the application knows it is programming a module again (its own records show the QR at this station and the operator confirms), set `repeated_qr="reprogrammed"`. Where it knows it is a second module with a used label, set `repeated_qr="supplier_duplicate"`.
6. **Upgrade the box and every station together**, as for 7.0. A 7.x station on an 8.0 box would read `set_aside` as rejected and could not say `repeated_qr`. Stop the line, let the stations finish reporting, upgrade the box, install the 8.0 station application on every station, start the line. The box keeps its existing module records through the upgrade.

