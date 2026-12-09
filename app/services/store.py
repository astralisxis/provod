"""Небольшое key-value хранилище настроек в таблице `settings`.

Используется планировщиком, веб-панелью и Telegram-ботом, чтобы настройки,
изменённые в одном месте, сразу применялись везде.
"""

from __future__ import annotations

from ..db import SessionLocal
from ..models import Setting

TRUE_VALUES = {"1", "true", "yes", "on", "да"}
FALSE_VALUES = {"0", "false", "no", "off", "нет", ""}


def get_setting(key: str, default: str | None = None) -> str | None:
    with SessionLocal() as db:
        row = db.get(Setting, key)
        return row.value if row is not None else default


def set_setting(key: str, value: str) -> None:
    with SessionLocal() as db:
        row = db.get(Setting, key)
        if row is None:
            db.add(Setting(key=key, value=value))
        else:
            row.value = value
        db.commit()


def get_bool(key: str, default: bool = False) -> bool:
    value = get_setting(key)
    if value is None:
        return default
    lowered = value.strip().lower()
    if lowered in TRUE_VALUES:
        return True
    if lowered in FALSE_VALUES:
        return False
    return default


def set_bool(key: str, value: bool) -> None:
    set_setting(key, "1" if value else "0")


def get_int(key: str, default: int) -> int:
    value = get_setting(key)
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def all_settings() -> dict[str, str]:
    with SessionLocal() as db:
        rows = db.query(Setting).all()
        return {row.key: row.value for row in rows}


def set_many(values: dict[str, str]) -> None:
    with SessionLocal() as db:
        for key, value in values.items():
            row = db.get(Setting, key)
            if row is None:
                db.add(Setting(key=key, value=value))
            else:
                row.value = value
        db.commit()
