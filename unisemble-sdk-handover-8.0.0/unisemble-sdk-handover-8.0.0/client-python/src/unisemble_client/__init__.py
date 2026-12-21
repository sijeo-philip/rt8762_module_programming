"""unisemble_client: the station application's SDK for the UnisemBLE box.

    client = UnisembleClient(box_url, station_key)
    user = client.login(phone, pin)
    block = client.request_block(5000, "UNISEM-A")
    result = client.report([Module(qr, mac, passed, batch_id="S5A01")])
    client.logout()
"""
from .client import UnisembleClient
from .models import Block, Module, OriginalRecord, Rejected, ReportResult, User
from .codec import InvalidBatchIdError, InvalidMacError, int_to_mac, mac_to_int, normalize_batch_id
from .errors import (
    AccountLocked,
    BoxUnreachable,
    ClientBusy,
    NotLoggedIn,
    PinChangeRequired,
    Refused,
    SessionExpired,
    UnisembleError,
    WrongPin,
)
from . import errors

__all__ = [
    "UnisembleClient",
    "Module",
    "Block",
    "ReportResult",
    "Rejected",
    "OriginalRecord",
    "User",
    "mac_to_int",
    "int_to_mac",
    "normalize_batch_id",
    "InvalidMacError",
    "InvalidBatchIdError",
    "UnisembleError",
    "ClientBusy",
    "BoxUnreachable",
    "PinChangeRequired",
    "WrongPin",
    "AccountLocked",
    "NotLoggedIn",
    "SessionExpired",
    "Refused",
    "errors",
]

__version__ = "8.0.0"
