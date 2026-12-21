"""The production session's reprogramming setting (SDK 8.0 repeated_qr).

A Supervisor starting a session may declare it a reprogramming session:
the whole batch is modules programmed again (for example for another
client). Every module of that session is then reported to the box with
repeated_qr="reprogrammed", and a QR already bound on this station does
not stop the line. The setting is saved with the session in
station_settings and cannot change until the session is closed.

Flush only; the caller's Unit of Work commits.
"""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy.orm import Session

from stationapp.data.models import ProductionSessionModel, StationSettingModel

REPROGRAM_KEY = "reprogram_session"


def save_reprogramming(session: Session, session_id: str, enabled: bool, updated_by: str) -> None:
    value = {"session_id": session_id, "enabled": bool(enabled)}
    row = session.get(StationSettingModel, REPROGRAM_KEY)
    now = datetime.now(timezone.utc)
    if row is None:
        session.add(StationSettingModel(key=REPROGRAM_KEY, value=value, updated_at=now, updated_by=updated_by))
    else:
        row.value, row.updated_at, row.updated_by = value, now, updated_by
    session.flush()


def reprogramming_enabled(session: Session, session_id: str | None) -> bool:
    """True when session_id was started as a reprogramming session.

    session_id None (a tray started without access control): the setting
    applies while the session it was saved with is still open."""
    row = session.get(StationSettingModel, REPROGRAM_KEY)
    value = row.value if row is not None else {}
    if not value.get("enabled") or not value.get("session_id"):
        return False
    if session_id is None:
        saved = session.get(ProductionSessionModel, value["session_id"])
        return saved is not None and saved.status == "OPEN"
    return value["session_id"] == session_id
