from __future__ import annotations

import logging

from ..db import SessionLocal
from ..models import EventLog

log = logging.getLogger("provod.events")


def log_event(kind: str, message: str) -> None:
    log.info("[%s] %s", kind, message)
    try:
        with SessionLocal() as db:
            db.add(EventLog(kind=kind, message=message[:4000]))
            db.commit()
    except Exception:  # noqa: BLE001
        log.exception("Не удалось записать событие")
