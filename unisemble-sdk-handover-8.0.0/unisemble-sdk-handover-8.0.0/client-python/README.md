# unisemble-client 8.0.0

Python SDK for a station application talking to the UnisemBLE box. Standard library
only, no dependencies. Python 3.9 or newer.

```bash
pip install unisemble_client-8.0.0-py3-none-any.whl
```

## Quick start

`box_url` is the "Workstation app (SDK base_url)" line on the box installer's finish
page. The station key is shown once when a supervisor creates the station in the box
console (Stations page).

```python
from unisemble_client import UnisembleClient, Module, errors

client = UnisembleClient("http://<box-host>:3001", "<station-key>")
client.login("<phone>", "<pin>")

block = client.request_block(5000, "<master-range>")     # the station owns this block

# ... program and test a tray with addresses from the block, then report it once:
result = client.report([
    Module(qr="U2610300001", mac="70B3D5A00001", passed=True, batch_id="S5A01"),
    Module(qr="U2610300002", mac="70B3D5A00002", passed=False, note="AT test: no RF", batch_id="S5A01"),
])
if result.on_hold:
    print("Line stopped:", result.hold_reason)   # a supervisor calls client.clear_hold(phone, pin)

client.logout()
```

| Call | Returns |
|---|---|
| `login(phone, pin)` | `User` (`user_id`, `name`, `phone`, `role`); may raise `PinChangeRequired` |
| `change_pin(current_pin, new_pin)` | `User` when it logs in a first-time user, otherwise `None` |
| `request_block(size, master_range)` | `Block` |
| `promote_block(old_block_id, new_block_id)` | `None` |
| `report(modules)` | `ReportResult` (`accepted`, `reprogrammed`, `set_aside`, `rejected` as `Rejected(module, reason, original)`, `on_hold`, `hold_reason`) |
| `clear_hold(phone, pin)` | `bool` |
| `logout()` | `None` |

Every module carries its production batch ID (`batch_id`, required since 7.0.0): free
text, 1 to 64 printable ASCII characters, e.g. `"S5A01"`. A missing or malformed one
raises `InvalidBatchIdError` (a `ValueError`) before anything is sent.

A QR the box may already have on another address (8.0.0): set `repeated_qr` to
`"reprogrammed"` (the same module, programmed again) or `"supplier_duplicate"` (a second
module printed with a used QR; kept aside). Left `None`, a QR already live elsewhere is
kept aside and refused with `"qr_already_used"`, whose `original` (`OriginalRecord`) shows
the live record for the supervisor. Any other value raises `ValueError`. A repeated QR
never puts the station on hold. Section 4.12 of the guide shows every case, run against a box.

One call runs at a time: a call made while another is still in progress (including
its retries) raises `ClientBusy`. Every error derives from `errors.UnisembleError`.

The full guide is `docs/DEVELOPER-GUIDE.md`.

## Tests

```bash
pip install pytest
pytest
```
