"""The small data classes the station application passes in and gets back."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import List, Literal, Optional


@dataclass(frozen=True)
class Module:
    """One finished module, as passed to ``report()``.

    ``mac`` is the address programmed into it: 12 hex digits (lower case and a
    leading ``0x`` are accepted). ``note`` is optional free text, up to 500
    characters.

    ``batch_id`` is **required** (7.0.0): your production batch, e.g. ``"S5A01"``.
    Free text, 1 to 64 printable ASCII characters; surrounding spaces are removed.
    It comes last, with a ``None`` default, only so that ``Module(qr, mac, passed,
    note)`` keeps working positionally; ``report()`` refuses a module without one
    (``InvalidBatchIdError``). Pass it by name: ``Module(qr, mac, True, batch_id="S5A01")``.

    ``repeated_qr`` (8.0.0) says what this module is when its QR may already be on
    another address: ``None`` (nothing to say), ``"reprogrammed"`` (the same module,
    programmed again with a new address) or ``"supplier_duplicate"`` (a second
    module printed with a QR already used; it is kept aside). The type lets a type
    checker catch a typo; at run time any other value still raises ``ValueError``
    and nothing is sent.
    """

    qr: str
    mac: str
    passed: bool
    note: Optional[str] = None
    batch_id: Optional[str] = None
    repeated_qr: Optional[Literal["reprogrammed", "supplier_duplicate"]] = None


@dataclass(frozen=True)
class Block:
    """A block of addresses owned by this station, ``first_mac`` to ``last_mac``
    (both included, 12 upper-case hex digits)."""

    block_id: int
    first_mac: str
    last_mac: str
    size: int
    master_range: str


@dataclass(frozen=True)
class OriginalRecord:
    """The box's live record for a QR, given with a ``"qr_already_used"`` refusal so
    the supervisor can decide with it in view. ``first_reported_at`` is ISO 8601 with
    the site's offset; ``batch_id`` is ``None`` for a record from before 7.0;
    ``state`` is ``"issued"``, ``"confirmed"``, ``"quarantined"`` or ``"scrapped"``."""

    mac: str
    station: Optional[str]
    first_reported_at: str
    batch_id: Optional[str]
    state: str


@dataclass(frozen=True)
class Rejected:
    """A module the box did not record as sent (8.0.0; was a ``(module, reason)`` tuple).

    ``reason`` is ``"duplicate"``, ``"not_this_station"`` or ``"qr_already_used"``.
    ``original`` is set only for ``"qr_already_used"``."""

    module: Module
    reason: str
    original: Optional[OriginalRecord] = None


@dataclass(frozen=True)
class ReportResult:
    """The box's answer to ``report()``. Every module sent appears in exactly one
    list, in the order sent: the same object the application passed in (wrapped in
    ``Rejected`` for a refusal)."""

    accepted: List[Module] = field(default_factory=list)
    reprogrammed: List[Module] = field(default_factory=list)
    set_aside: List[Module] = field(default_factory=list)
    rejected: List[Rejected] = field(default_factory=list)
    on_hold: bool = False
    hold_reason: Optional[str] = None


@dataclass(frozen=True)
class User:
    """The person logged in, as returned by ``login()`` (and by ``change_pin()``
    when it logs a first-time user in).

    ``user_id`` is the person's permanent id from head office: the same on every
    box, and unchanged when their phone number changes. ``role`` is ``"admin"``,
    ``"supervisor"`` or ``"user"`` on this site; a role changed at head office
    shows at the next login.
    """

    user_id: str
    name: str
    phone: str
    role: str
