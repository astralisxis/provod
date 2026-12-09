from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from .config import settings


def utcnow() -> datetime:
    """Naive UTC timestamp used everywhere in the database."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def local_tz() -> ZoneInfo:
    try:
        return ZoneInfo(settings.timezone)
    except Exception:  # noqa: BLE001
        return ZoneInfo("UTC")


def now_local() -> datetime:
    return datetime.now(local_tz())


def to_local(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc).astimezone(local_tz())


def from_local(dt: datetime) -> datetime:
    return dt.astimezone(timezone.utc).replace(tzinfo=None)


def fmt_dt(dt: datetime | None, fmt: str = "%d.%m %H:%M") -> str:
    local = to_local(dt)
    return local.strftime(fmt) if local else "—"


def parse_hhmm(value: str) -> tuple[int, int]:
    try:
        hours, minutes = value.strip().split(":", 1)
        return max(0, min(23, int(hours))), max(0, min(59, int(minutes)))
    except Exception:  # noqa: BLE001
        return 9, 0


def in_window(start: str, end: str, at: datetime | None = None) -> bool:
    now = at or now_local()
    sh, sm = parse_hhmm(start)
    eh, em = parse_hhmm(end)
    current = now.hour * 60 + now.minute
    left = sh * 60 + sm
    right = eh * 60 + em
    if left == right:
        return True
    if left < right:
        return left <= current < right
    return current >= left or current < right


def next_window_start(start: str, at: datetime | None = None) -> datetime:
    """Naive UTC datetime of the next local `start` time."""
    now = at or now_local()
    sh, sm = parse_hhmm(start)
    candidate = now.replace(hour=sh, minute=sm, second=0, microsecond=0)
    if candidate <= now:
        candidate += timedelta(days=1)
    return from_local(candidate)


_PLACEHOLDER = re.compile(r"\{\{\s*([a-zA-Zа-яА-Я_]+)\s*\}\}")


def render_template(
    text: str,
    *,
    name: str | None = None,
    phone: str | None = None,
    note: str | None = None,
) -> str:
    values = {
        "name": (name or "").strip() or "друг",
        "phone": phone or "",
        "city": note or "",
        "note": note or "",
    }
    return _PLACEHOLDER.sub(lambda m: str(values.get(m.group(1).lower(), m.group(0))), text)


def chunked(items: list, size: int):
    for index in range(0, len(items), size):
        yield items[index : index + size]


def mask_phone(phone: str | None) -> str:
    if not phone:
        return "—"
    digits = re.sub(r"\D", "", phone)
    if len(digits) < 7:
        return phone
    return f"+{digits[:len(digits) - 4]}****{digits[-2:]}"
