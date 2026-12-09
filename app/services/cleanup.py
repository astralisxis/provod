"""Автоочистка нового Telegram-аккаунта.

Категории выбираются в панели. Удаление необратимо, поэтому отчёт
сохраняется в БД и показывается в карточке аккаунта.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import time
from typing import Any

from sqlalchemy import select

from ..db import SessionLocal
from ..models import Account
from ..utils import utcnow

log = logging.getLogger("provod.cleanup")

CLEANUP_LABELS = {
    "chats": "Личные чаты",
    "groups": "Группы и каналы",
    "contacts": "Контакты",
    "photos": "Фото профиля",
    "username": "Username",
    "bio": "Описание профиля",
    "saved": "Избранное",
}

DEFAULT_FLAGS = ("chats", "groups", "contacts", "photos", "username", "bio", "saved")

# Сервисный чат Telegram не трогаем: там коды входа.
SERVICE_PEER_ID = 777000

_tasks: dict[int, asyncio.Task] = {}


def flags_from_csv(value: str | None) -> list[str]:
    parts = [part.strip().lower() for part in (value or "").split(",") if part.strip()]
    return [part for part in parts if part in CLEANUP_LABELS]


def flags_to_csv(flags: list[str]) -> str:
    ordered = [flag for flag in DEFAULT_FLAGS if flag in set(flags)]
    return ",".join(ordered)


def normalize_flags(value: str | None) -> str:
    return flags_to_csv(flags_from_csv(value))


def _write(account_id: int, **values: Any) -> None:
    try:
        with SessionLocal() as db:
            account = db.get(Account, account_id)
            if account is None:
                return
            for key, value in values.items():
                setattr(account, key, value)
            db.commit()
    except Exception:  # noqa: BLE001
        log.exception("Не удалось сохранить статус очистки #%s", account_id)


def is_running(account_id: int) -> bool:
    task = _tasks.get(account_id)
    return bool(task and not task.done())


def start_cleanup(account_id: int, flags: list[str]) -> bool:
    if is_running(account_id):
        return False
    _write(
        account_id,
        cleanup_status="running",
        cleanup_report=json.dumps({"flags": flags, "steps": {}}),
        cleanup_at=None,
    )
    task = asyncio.create_task(_run(account_id, flags))
    _tasks[account_id] = task

    def _done(_task: asyncio.Task) -> None:
        _tasks.pop(account_id, None)

    task.add_done_callback(_done)
    return True


def stop_cleanup(account_id: int) -> bool:
    task = _tasks.get(account_id)
    if task is None or task.done():
        return False
    task.cancel()
    return True


async def _run(account_id: int, flags: list[str]) -> None:
    report: dict[str, Any] = {"flags": flags, "steps": {}, "started_at": time.time()}
    _write(account_id, cleanup_status="running", cleanup_report=json.dumps(report, ensure_ascii=False))
    try:
        from .telegram import manager

        client = manager.get_client(account_id)
        if client is None:
            raise RuntimeError("Аккаунт не подключён к Telegram")

        async def step(name: str, coro) -> None:
            try:
                count = await coro
                report["steps"][name] = {"ok": True, "count": count}
            except Exception as exc:  # noqa: BLE001
                report["steps"][name] = {
                    "ok": False,
                    "error": f"{type(exc).__name__}: {exc}"[:400],
                }
            _write(
                account_id,
                cleanup_status="running",
                cleanup_report=json.dumps(report, ensure_ascii=False),
            )

        if "chats" in flags or "saved" in flags:
            await step(
                "chats",
                _delete_chats(
                    client,
                    include_personal="chats" in flags,
                    include_saved="saved" in flags,
                ),
            )
        if "groups" in flags:
            await step("groups", _leave_groups(client))
        if "contacts" in flags:
            await step("contacts", _delete_contacts(client))
        if "photos" in flags:
            await step("photos", _delete_photos(client))
        if "username" in flags:
            await step("username", _clear_username(client))
        if "bio" in flags:
            await step("bio", _clear_bio(client))

        report["finished_at"] = time.time()
        report["ok"] = all(v.get("ok") for v in report["steps"].values())
        _write(
            account_id,
            cleanup_status="done" if report["ok"] else "partial",
            cleanup_report=json.dumps(report, ensure_ascii=False),
            cleanup_at=utcnow(),
        )
    except asyncio.CancelledError:
        report["cancelled"] = True
        _write(
            account_id,
            cleanup_status="cancelled",
            cleanup_report=json.dumps(report, ensure_ascii=False),
            cleanup_at=utcnow(),
        )
        raise
    except Exception as exc:  # noqa: BLE001
        report["error"] = f"{type(exc).__name__}: {exc}"[:400]
        _write(
            account_id,
            cleanup_status="error",
            cleanup_report=json.dumps(report, ensure_ascii=False),
            cleanup_at=utcnow(),
        )
        log.exception("Автоочистка аккаунта #%s упала", account_id)


async def _pause() -> None:
    await asyncio.sleep(random.uniform(0.25, 0.9))


async def _delete_chats(
    client: Any, *, include_personal: bool = True, include_saved: bool = False
) -> int:
    deleted = 0
    dialogs = await client.get_dialogs(limit=None)
    for dialog in dialogs:
        entity = getattr(dialog, "entity", None)
        if entity is None:
            continue
        if getattr(entity, "is_self", False):
            if not include_saved:
                continue
            try:
                await client.delete_dialog("me")
                deleted += 1
            except Exception:  # noqa: BLE001
                log.debug("Не удалось очистить Избранное", exc_info=True)
            continue
        if not include_personal:
            continue
        if not getattr(dialog, "is_user", False):
            continue
        if getattr(entity, "id", None) == SERVICE_PEER_ID:
            continue
        try:
            await client.delete_dialog(entity)
            deleted += 1
        except Exception:  # noqa: BLE001
            log.debug("Не удалось удалить чат %s", getattr(entity, "id", "?"), exc_info=True)
        await _pause()
    return deleted


async def _leave_groups(client: Any) -> int:
    left = 0
    dialogs = await client.get_dialogs(limit=None)
    for dialog in dialogs:
        entity = getattr(dialog, "entity", None)
        if entity is None or not getattr(dialog, "is_channel", False):
            continue
        if getattr(entity, "is_self", False):
            continue
        try:
            await client.delete_dialog(entity)
            left += 1
        except Exception:  # noqa: BLE001
            log.debug("Не удалось выйти из %s", getattr(entity, "id", "?"), exc_info=True)
        await _pause()
    return left


async def _delete_contacts(client: Any) -> int:
    from telethon import functions, types

    result = await client(functions.contacts.GetContactsRequest(hash=0))
    contacts = list(getattr(result, "contacts", None) or [])
    users = {user.id: user for user in (getattr(result, "users", None) or [])}
    ids = []
    for contact in contacts:
        user = users.get(getattr(contact, "user_id", None))
        if user is None:
            continue
        ids.append(
            types.InputUser(
                user_id=user.id,
                access_hash=getattr(user, "access_hash", None) or 0,
            )
        )
    if ids:
        await client(functions.contacts.DeleteContactsRequest(id=ids))
    return len(ids)


async def _delete_photos(client: Any) -> int:
    from telethon import functions, types

    me = await client.get_me()
    if me is None:
        return 0
    photos: list[Any] = []
    offset = 0
    while True:
        result = await client(
            functions.photos.GetUserPhotosRequest(
                user_id=types.InputUserSelf(),
                offset=offset,
                max_id=0,
                limit=100,
            )
        )
        batch = list(getattr(result, "photos", None) or [])
        if not batch:
            break
        photos.extend(batch)
        offset += len(batch)
        if len(batch) < 100 or offset > 1000:
            break
    if not photos:
        return 0
    inputs = [
        types.InputPhoto(
            id=photo.id,
            access_hash=getattr(photo, "access_hash", 0) or 0,
            file_reference=getattr(photo, "file_reference", b"") or b"",
        )
        for photo in photos
    ]
    await client(functions.photos.DeletePhotosRequest(id=inputs))
    return len(inputs)


async def _clear_username(client: Any) -> int:
    from telethon import functions

    me = await client.get_me()
    if not me or not getattr(me, "username", None):
        return 0
    await client(functions.account.UpdateUsernameRequest(username=""))
    return 1


async def _clear_bio(client: Any) -> int:
    from telethon import functions

    me = await client.get_me()
    if me is None:
        return 0
    about = getattr(me, "about", "") or ""
    if not about.strip():
        return 0
    await client(
        functions.account.UpdateProfileRequest(
            first_name=getattr(me, "first_name", "") or "",
            last_name=getattr(me, "last_name", "") or "",
            about="",
        )
    )
    return 1


def parse_report(value: str | None) -> dict[str, Any]:
    if not value:
        return {}
    try:
        data = json.loads(value)
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}
