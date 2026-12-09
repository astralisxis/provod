"""Импорт готовых Telegram-сессий: Telethon ``.session`` и папки TData.

Основной путь — Telethon-сессия: файл копируется как есть, ничего
расшифровывать не нужно. Для TData используется MIT-библиотека
``opentele`` (ставится отдельно, см. ``requirements-tdata.txt``).
"""

from __future__ import annotations

import asyncio
import logging
import shutil
import sqlite3
import sys
import types
import zipfile
from pathlib import Path

from ..config import settings

log = logging.getLogger("provod.session_import")

_tgcrypto_ready = False
_tdata_error = ""


def session_path(account_id: int) -> Path:
    return settings.sessions_path / f"acc_{account_id}.session"


def _install_tgcrypto_shim() -> None:
    """opentele требует tgcrypto; на Python 3.12 колёс нет.

    Подменяем его на cryptg с тем же интерфейсом ige256_*.
    """
    global _tgcrypto_ready
    if _tgcrypto_ready:
        return
    try:
        import tgcrypto  # noqa: F401
    except Exception:  # noqa: BLE001
        import cryptg

        module = types.ModuleType("tgcrypto")

        def ige256_encrypt(data, key, iv):  # noqa: ANN001
            return cryptg.encrypt_ige(bytes(data), bytes(key), bytes(iv))

        def ige256_decrypt(data, key, iv):  # noqa: ANN001
            return cryptg.decrypt_ige(bytes(data), bytes(key), bytes(iv))

        module.ige256_encrypt = ige256_encrypt  # type: ignore[attr-defined]
        module.ige256_decrypt = ige256_decrypt  # type: ignore[attr-defined]
        sys.modules["tgcrypto"] = module
    _tgcrypto_ready = True


def tdata_available() -> tuple[bool, str]:
    """Проверяет, можно ли конвертировать TData в этом окружении."""
    global _tdata_error
    try:
        _install_tgcrypto_shim()
        from opentele.api import API  # noqa: F401
        from opentele.td import TDesktop  # noqa: F401
    except Exception as exc:  # noqa: BLE001
        _tdata_error = (
            "TData-импорт недоступен. Установите зависимости: "
            "`pip install -r requirements-tdata.txt` "
            f"({type(exc).__name__}: {exc})"
        )
        return False, _tdata_error
    _tdata_error = ""
    return True, ""


def validate_session_file(path: str | Path) -> str | None:
    """Возвращает текст ошибки или None, если файл похож на Telethon-сессию."""
    path = Path(path)
    if not path.exists():
        return "файл не найден"
    if path.stat().st_size < 4096:
        return "файл слишком маленький — это не сессия Telethon"
    with path.open("rb") as handle:
        header = handle.read(16)
    if not header.startswith(b"SQLite format 3"):
        return "файл не является SQLite-базой Telethon-сессии"
    try:
        from urllib.parse import quote

        uri = f"file:{quote(path.as_posix())}?mode=ro&immutable=1"
        with sqlite3.connect(uri, uri=True) as conn:
            rows = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
    except sqlite3.Error as exc:
        return f"не удалось прочитать сессию: {exc}"
    names = {row[0] for row in rows}
    if "sessions" not in names:
        return "в файле нет таблицы sessions — это не Telethon-сессия"
    return None


def _remove_session(account_id: int) -> None:
    for path in settings.sessions_path.glob(f"acc_{account_id}.session*"):
        path.unlink(missing_ok=True)


def import_session_bytes(account_id: int, raw: bytes) -> str:
    """Сохраняет загруженный .session как сессию аккаунта."""
    if len(raw) < 4096:
        raise ValueError("Файл сессии слишком маленький")
    target = session_path(account_id)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".upload")
    tmp.write_bytes(raw)
    error = validate_session_file(tmp)
    if error:
        tmp.unlink(missing_ok=True)
        raise ValueError(error)
    _remove_session(account_id)
    tmp.replace(target)
    return str(target)


def import_session_file(account_id: int, source: str | Path) -> str:
    source = Path(source)
    error = validate_session_file(source)
    if error:
        raise ValueError(error)
    target = session_path(account_id)
    target.parent.mkdir(parents=True, exist_ok=True)
    _remove_session(account_id)
    shutil.copy2(source, target)
    return str(target)


# --------------------------------------------------------------------------- #
# TData
# --------------------------------------------------------------------------- #
_KEY_NAMES = ("key_data", "key_datas")


def is_tdata_dir(path: str | Path) -> bool:
    path = Path(path)
    if not path.is_dir():
        return False
    if any((path / name).is_file() for name in _KEY_NAMES):
        return True
    # Иногда архив содержит только папку аккаунта вида D877F783D5D3EF8C.
    return any(
        child.is_dir() and (child / "key_data").is_file()
        for child in path.iterdir()
    )


def find_tdata_dirs(root: str | Path) -> list[Path]:
    root = Path(root)
    found: list[Path] = []
    if root.is_dir() and any((root / name).is_file() for name in _KEY_NAMES):
        found.append(root)
    for child in sorted(root.rglob("*")):
        if child.is_dir() and any(
            (child / name).is_file() for name in _KEY_NAMES
        ):
            found.append(child)
    # Убираем вложенные дубликаты.
    unique: list[Path] = []
    for path in found:
        if not any(path != other and other in path.parents for other in found):
            unique.append(path)
    return unique


def safe_extract_zip(raw: bytes, destination: Path, max_bytes: int) -> Path:
    """Распаковывает zip, не позволяя выйти за пределы каталога."""
    import io

    destination.mkdir(parents=True, exist_ok=True)
    total = 0
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        for info in archive.infolist():
            name = info.filename.replace("\\", "/")
            if name.startswith("/") or ".." in name.split("/"):
                raise ValueError("архив содержит небезопасные пути")
            total += max(0, info.file_size)
            if total > max_bytes:
                raise ValueError("архив распаковался бы слишком большим")
            target = (destination / name).resolve()
            if destination.resolve() not in target.parents and target != destination.resolve():
                raise ValueError("архив содержит небезопасные пути")
        archive.extractall(destination)
    return destination


async def convert_tdata(
    account_id: int,
    tdata_dir: str | Path,
    *,
    passcode: str = "",
    api_id: int | None = None,
    api_hash: str | None = None,
) -> dict:
    """Конвертирует tdata в Telethon-сессию и возвращает данные аккаунта.

    Используем ``UseCurrentSession``: ключ авторизации копируется напрямую,
    без нового QR-входа. Сессия остаётся привязана к official API
    Telegram Desktop — эти api_id/api_hash и сохраняем в аккаунте.
    """
    ready, error = tdata_available()
    if not ready:
        raise RuntimeError(error)

    from opentele.td import TDesktop

    tdata_dir = Path(tdata_dir)
    if not is_tdata_dir(tdata_dir):
        raise ValueError("В архиве не найден каталог tdata (key_data)")

    def _load():
        return TDesktop(str(tdata_dir), passcode=passcode or None)

    try:
        tdesktop = await asyncio.to_thread(_load)
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"Не удалось прочитать tdata: {exc}") from exc

    if not tdesktop.isLoaded() or tdesktop.accountsCount < 1:
        raise ValueError("В tdata не найдено ни одного аккаунта")

    api = tdesktop.api
    if api_id and api_hash:
        api.api_id = int(api_id)
        api.api_hash = str(api_hash)
    target = session_path(account_id)
    target.parent.mkdir(parents=True, exist_ok=True)
    _remove_session(account_id)

    client = await tdesktop.ToTelethon(session=str(target), api=api)
    try:
        await client.connect()
        if not await client.is_user_authorized():
            raise ValueError("Аккаунт в tdata не авторизован")
        me = await client.get_me()
        return {
            "phone": getattr(me, "phone", None),
            "username": getattr(me, "username", None),
            "first_name": getattr(me, "first_name", None),
            "last_name": getattr(me, "last_name", None),
            "api_id": int(api.api_id),
            "api_hash": str(api.api_hash),
        }
    finally:
        try:
            await client.disconnect()
        except Exception:  # noqa: BLE001
            pass
