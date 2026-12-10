"""Паки-личности: фото, применение профиля к аккаунту."""

from __future__ import annotations

import logging
import uuid
from pathlib import Path
from typing import Any

from ..config import settings

log = logging.getLogger("provod.profiles")

ALLOWED_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp"}
MAGIC = {
    b"\xff\xd8\xff": ".jpg",
    b"\x89PNG\r\n\x1a\n": ".png",
    b"RIFF": ".webp",
}


def pack_dir(pack_id: int) -> Path:
    path = settings.photos_path / f"pack_{pack_id}"
    path.mkdir(parents=True, exist_ok=True)
    return path


def photo_path(filename: str) -> Path | None:
    """Безопасно находит файл фото по имени внутри каталога фото."""
    name = Path(filename).name
    if not name or name != filename:
        return None
    for child in settings.photos_path.glob("pack_*"):
        candidate = child / name
        if candidate.is_file():
            return candidate
    return None


def _detect_suffix(raw: bytes, filename: str) -> str | None:
    suffix = Path(filename or "").suffix.lower()
    if suffix in ALLOWED_SUFFIXES:
        return ".jpg" if suffix == ".jpeg" else suffix
    for magic, known in MAGIC.items():
        if raw.startswith(magic):
            return known
    return None


def save_photo(pack_id: int, filename: str, raw: bytes) -> str:
    if not raw:
        raise ValueError("Пустой файл")
    if len(raw) > 15 * 1024 * 1024:
        raise ValueError("Фото больше 15 МБ")
    suffix = _detect_suffix(raw, filename)
    if suffix is None:
        raise ValueError("Поддерживаются JPG, PNG и WEBP")
    name = f"{uuid.uuid4().hex}{suffix}"
    target = pack_dir(pack_id) / name
    target.write_bytes(raw)
    return name


def delete_photo_file(filename: str) -> None:
    path = photo_path(filename)
    if path is not None:
        path.unlink(missing_ok=True)


def delete_pack_files(pack_id: int) -> None:
    directory = settings.photos_path / f"pack_{pack_id}"
    if not directory.is_dir():
        return
    for child in directory.iterdir():
        if child.is_file():
            child.unlink(missing_ok=True)
    try:
        directory.rmdir()
    except OSError:
        pass


def _photo_kind(photo: Any) -> str:
    return getattr(photo, "kind", None) or "profile"


def ordered_paths(pack: Any, kind: str = "profile") -> list[Path]:
    photos = [photo for photo in (pack.photos or []) if _photo_kind(photo) == kind]
    if not photos:
        return []
    photos.sort(key=lambda photo: (bool(photo.is_main), photo.position, photo.id))
    # Главное фото загружаем последним: Telegram делает текущим последнее.
    result: list[Path] = []
    for photo in photos:
        path = photo_path(photo.filename)
        if path is not None:
            result.append(path)
    return result


def story_path(pack: Any) -> Path | None:
    """Фото для истории: главное среди story-фото, иначе первое по порядку."""
    photos = [
        photo for photo in (pack.photos or []) if _photo_kind(photo) == "story"
    ]
    if not photos:
        return None
    photos.sort(key=lambda photo: (not bool(photo.is_main), photo.position, photo.id))
    for photo in photos:
        path = photo_path(photo.filename)
        if path is not None:
            return path
    return None


async def username_available(username: str, account_id: int | None = None) -> bool | None:
    """Проверяет свободен ли username через один из подключённых аккаунтов.

    ``None`` — проверить не удалось (нет подключённого аккаунта или ошибка).
    В этом случае генерацию не блокируем, но сообщаем пользователю.
    """
    name = (username or "").strip().lstrip("@")
    if not name:
        return False
    try:
        from telethon import functions

        from .telegram import manager
    except Exception:  # noqa: BLE001
        return None

    client = manager.get_client(account_id) if account_id else None
    if client is None:
        for candidate_id in manager.connected_account_ids():
            client = manager.get_client(candidate_id)
            if client is not None:
                break
    if client is None:
        return None
    try:
        return _bool_result(
            await client(functions.account.CheckUsernameRequest(username=name))
        )
    except Exception as exc:  # noqa: BLE001
        log.info("Не удалось проверить username @%s: %s", name, exc)
        return None


def _bool_result(value: Any) -> bool:
    name = type(value).__name__
    if name == "BoolTrue":
        return True
    if name == "BoolFalse":
        return False
    return bool(value)


async def apply_pack(
    account_id: int,
    pack: Any,
    *,
    post_story: bool = True,
) -> dict[str, Any]:
    """Применяет пак к аккаунту: имя, описание, username, фото, история."""
    from telethon import functions, types

    from .telegram import manager

    client = manager.get_client(account_id)
    if client is None:
        raise RuntimeError("Аккаунт не подключён к Telegram")

    report: dict[str, Any] = {
        "profile": False,
        "username": None,
        "photos": 0,
        "photo_errors": [],
        "story": None,
    }

    first = (pack.first_name or "").strip()
    last = (pack.last_name or "").strip()
    about = (pack.bio or "").strip()
    await client(
        functions.account.UpdateProfileRequest(
            first_name=first, last_name=last, about=about
        )
    )
    report["profile"] = True

    username = (pack.username or "").strip().lstrip("@")
    if username:
        try:
            available = _bool_result(
                await client(functions.account.CheckUsernameRequest(username=username))
            )
        except Exception as exc:  # noqa: BLE001
            available = False
            report["username_error"] = f"{type(exc).__name__}: {exc}"
        if available:
            await client(functions.account.UpdateUsernameRequest(username=username))
            report["username"] = username
        elif not report.get("username_error"):
            report["username_error"] = "username уже занят"

    profile_paths = ordered_paths(pack, "profile")
    photo_limit = max(1, settings.tg_profile_photo_max)
    upload_paths = profile_paths[:photo_limit]
    if len(profile_paths) > photo_limit and any(
        bool(photo.is_main) and _photo_kind(photo) == "profile"
        for photo in (pack.photos or [])
    ):
        # Основное фото стоит последним; оно должно попасть и в урезанный набор.
        upload_paths = profile_paths[: photo_limit - 1] + [profile_paths[-1]]
    for path in upload_paths:
        try:
            uploaded = await client.upload_file(str(path))
            await client(functions.photos.UploadProfilePhotoRequest(file=uploaded))
            report["photos"] += 1
        except Exception as exc:  # noqa: BLE001
            report["photo_errors"].append(f"{path.name}: {type(exc).__name__}: {exc}")
            log.debug("Не удалось загрузить фото %s", path, exc_info=True)

    story_photo = story_path(pack)
    if story_photo is None and profile_paths:
        # Старые паки без отдельного набора: берём последнее фото профиля.
        story_photo = profile_paths[-1]
    if post_story and story_photo is not None and (pack.story_caption or "").strip():
        try:
            uploaded = await client.upload_file(str(story_photo))
            media = types.InputMediaUploadedPhoto(file=uploaded)
            privacy = types.InputPrivacyValueAllowContacts()
            if (settings.tg_story_privacy or "contacts").lower() == "all":
                privacy = types.InputPrivacyValueAllowAll()
            await client(
                functions.stories.SendStoryRequest(
                    peer=await client.get_input_entity("me"),
                    media=media,
                    privacy_rules=[privacy],
                    caption=(pack.story_caption or "").strip()[:200],
                    period=86400,
                )
            )
            report["story"] = True
        except Exception as exc:  # noqa: BLE001
            report["story"] = False
            report["story_error"] = f"{type(exc).__name__}: {exc}"
            log.info("Не удалось опубликовать историю: %s", exc)

    return report
