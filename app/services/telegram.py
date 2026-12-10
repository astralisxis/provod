"""Telethon-менеджер: юзерботы Telegram, вход, отправка, диалоги."""

from __future__ import annotations

import asyncio
import html
import logging
import random
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import unquote, urlparse

from sqlalchemy import select

from ..config import settings
from ..db import SessionLocal
from ..models import (
    ACCOUNT_CODE,
    ACCOUNT_CONNECTED,
    ACCOUNT_CONNECTING,
    ACCOUNT_DISCONNECTED,
    ACCOUNT_ERROR,
    ACCOUNT_PASSWORD,
    ENROLL_OPTED_OUT,
    ENROLL_PENDING,
    ENROLL_REPLIED,
    ENROLL_SENDING,
    LEAD_IN_WORK,
    LEAD_NEW,
    LEAD_OPTED_OUT,
    LEAD_REPLIED,
    Account,
    Enrollment,
    Lead,
    OutboundMessage,
    Reply,
)
from ..utils import utcnow
from .events import log_event
from .notifier import log_notifier, notifier
from .phone import normalize_phone
from .store import get_bool, get_setting

log = logging.getLogger("provod.telegram")

try:  # Telethon импортируется лениво, чтобы панель работала без него.
    from telethon import TelegramClient, events
    from telethon.errors import (
        FloodWaitError,
        PasswordHashInvalidError,
        PhoneCodeExpiredError,
        PhoneCodeInvalidError,
        PhoneNumberInvalidError,
        RPCError,
        SessionPasswordNeededError,
    )
    from telethon.tl.functions.contacts import (
        DeleteContactsRequest,
        ImportContactsRequest,
        ResolvePhoneRequest,
        SearchRequest as SearchContactsRequest,
    )
    from telethon.tl.functions.account import UpdateStatusRequest
    from telethon.tl.functions.channels import GetFullChannelRequest, JoinChannelRequest
    from telethon.tl.functions.messages import (
        CheckChatInviteRequest,
        GetCommonChatsRequest,
        ImportChatInviteRequest,
    )
    try:  # В новых слоях резолв переехал в contacts, в старых лежал в messages.
        from telethon.tl.functions.contacts import ResolveUsernameRequest
    except ImportError:  # pragma: no cover - зависит от версии Telethon
        from telethon.tl.functions.messages import ResolveUsernameRequest
    from telethon.tl.types import (
        Channel,
        Chat,
        ChatInviteAlready,
        InputPeerChannel,
        InputPeerChat,
        InputPeerUser,
        InputPhoneContact,
        InputUser,
        PeerUser,
        User,
    )

    TELEGRAM_AVAILABLE = True
    TELEGRAM_IMPORT_ERROR = ""
except Exception as exc:  # noqa: BLE001
    TelegramClient = None  # type: ignore[assignment]
    events = None  # type: ignore[assignment]
    ResolvePhoneRequest = None  # type: ignore[assignment]
    ImportContactsRequest = None  # type: ignore[assignment]
    DeleteContactsRequest = None  # type: ignore[assignment]
    UpdateStatusRequest = None  # type: ignore[assignment]
    JoinChannelRequest = None  # type: ignore[assignment]
    GetFullChannelRequest = None  # type: ignore[assignment]
    SearchContactsRequest = None  # type: ignore[assignment]
    CheckChatInviteRequest = None  # type: ignore[assignment]
    ImportChatInviteRequest = None  # type: ignore[assignment]
    ResolveUsernameRequest = None  # type: ignore[assignment]
    GetCommonChatsRequest = None  # type: ignore[assignment]
    InputPeerUser = None  # type: ignore[assignment]
    InputPeerChannel = None  # type: ignore[assignment]
    InputPeerChat = None  # type: ignore[assignment]
    InputPhoneContact = None  # type: ignore[assignment]
    InputUser = None  # type: ignore[assignment]
    PeerUser = None  # type: ignore[assignment]
    User = None  # type: ignore[assignment]
    Channel = ()  # type: ignore[assignment]
    Chat = ()  # type: ignore[assignment]
    ChatInviteAlready = ()  # type: ignore[assignment]
    FloodWaitError = ()  # type: ignore[assignment]
    PasswordHashInvalidError = ()  # type: ignore[assignment]
    PhoneCodeExpiredError = ()  # type: ignore[assignment]
    PhoneCodeInvalidError = ()  # type: ignore[assignment]
    PhoneNumberInvalidError = ()  # type: ignore[assignment]
    RPCError = ()  # type: ignore[assignment]
    SessionPasswordNeededError = ()  # type: ignore[assignment]
    TELEGRAM_AVAILABLE = False
    TELEGRAM_IMPORT_ERROR = str(exc)


def mask_proxy(url: str | None) -> str:
    """Скрывает логин и пароль прокси в логах."""
    if not url:
        return "без прокси"
    try:
        parsed = urlparse(url)
        host = parsed.hostname
        port = f":{parsed.port}" if parsed.port else ""
    except ValueError:
        return "<некорректный прокси>"
    if not host:
        return "<некорректный прокси>"
    auth = "***:***@" if parsed.username or parsed.password else ""
    return f"{parsed.scheme}://{auth}{parsed.hostname}{port}"


def _proxy_dict(url: str | None) -> dict | None:
    """Превращает socks5:// / http:// в формат Telethon/python-socks."""
    value = (url or "").strip()
    if not value:
        return None
    parsed = urlparse(value)
    scheme = (parsed.scheme or "").lower()
    if scheme.startswith("socks5"):
        proxy_type = "socks5"
    elif scheme.startswith("socks4"):
        proxy_type = "socks4"
    elif scheme.startswith("http"):
        proxy_type = "http"
    elif scheme.startswith("mtproxy"):
        raise ValueError(
            "MTProxy пока не поддерживается — используйте socks5:// или http://"
        )
    else:
        raise ValueError("Прокси должен начинаться с socks5:// или http://")
    if not parsed.hostname:
        raise ValueError("В прокси не указан хост")
    port = parsed.port or (1080 if proxy_type == "socks5" else 8080)
    return {
        "proxy_type": proxy_type,
        "addr": parsed.hostname,
        "port": port,
        "rdns": True,
        "username": unquote(parsed.username) if parsed.username else None,
        "password": unquote(parsed.password) if parsed.password else None,
    }


def _tg_phone(phone: str) -> str:
    """Формат для contacts.resolvePhone: E.164 с плюсом."""
    normalized = normalize_phone(phone)
    return normalized or phone


async def check_proxy_url(url: str) -> tuple[bool, str]:
    """Проверяет, что до прокси вообще можно достучаться по TCP."""
    value = (url or "").strip()
    if not value:
        return False, "Прокси не задан"
    try:
        parsed = urlparse(value)
        host = parsed.hostname
        port = parsed.port or (1080 if parsed.scheme.lower().startswith("socks") else 8080)
    except ValueError:
        return False, "Некорректный адрес прокси"
    if not host:
        return False, "В прокси не указан хост"
    try:
        _reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port), timeout=8
        )
    except Exception as exc:  # noqa: BLE001
        return False, f"Прокси недоступен: {type(exc).__name__}: {exc}"
    writer.close()
    try:
        await writer.wait_closed()
    except Exception:  # noqa: BLE001
        pass
    return True, f"Прокси отвечает ({host}:{port})"


def _session_path(account_id: int):
    return settings.sessions_path / f"acc_{account_id}.session"


def _split_text(text: str, limit: int = 4096) -> list[str]:
    text = (text or "").strip()
    if not text:
        return []
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    current = ""
    for part in text.split("\n"):
        if len(part) > limit:
            if current:
                chunks.append(current.strip())
                current = ""
            while part:
                chunks.append(part[:limit])
                part = part[limit:]
            continue
        if current and len(current) + len(part) + 1 > limit:
            chunks.append(current.strip())
            current = part
        else:
            current = f"{current}\n{part}".strip()
    if current:
        chunks.append(current.strip())
    return [chunk for chunk in chunks if chunk]


@dataclass
class AccountRuntime:
    account_id: int
    client: Any = None
    status: str = ACCOUNT_DISCONNECTED
    error: str | None = None
    me_phone: str | None = None
    me_username: str | None = None
    code_hash: str | None = None
    auth_phone: str | None = None
    next_allowed_at: float = 0.0
    send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    watchdog_task: Any = None
    presence_task: Any = None
    online_enabled: bool = True
    read_enabled: bool = True
    started_at: float = 0.0

    @property
    def connected(self) -> bool:
        client = self.client
        if self.status != ACCOUNT_CONNECTED or client is None:
            return False
        try:
            return bool(client.is_connected())
        except Exception:  # noqa: BLE001
            return False


class TelegramManager:
    def __init__(self) -> None:
        self._runtimes: dict[int, AccountRuntime] = {}
        self._locks: dict[int, asyncio.Lock] = {}
        self._common_chat_cooldown_until: dict[int, float] = {}
        self._common_chat_keys: dict[
            tuple[int, int], tuple[float, frozenset[tuple[str, int]]]
        ] = {}
        self._common_chat_locks: dict[int, asyncio.Lock] = {}

    # ------------------------------------------------------------------ #
    # Runtime helpers
    # ------------------------------------------------------------------ #
    def runtime(self, account_id: int) -> AccountRuntime:
        runtime = self._runtimes.get(account_id)
        if runtime is None:
            runtime = AccountRuntime(account_id=account_id)
            self._runtimes[account_id] = runtime
        return runtime

    def has_runtime(self, account_id: int) -> bool:
        return account_id in self._runtimes

    def _lock(self, account_id: int) -> asyncio.Lock:
        lock = self._locks.get(account_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[account_id] = lock
        return lock

    def is_connected(self, account_id: int) -> bool:
        runtime = self._runtimes.get(account_id)
        return bool(runtime and runtime.connected)

    def get_client(self, account_id: int) -> Any:
        """Возвращает подключённый Telethon-клиент или None."""
        runtime = self._runtimes.get(account_id)
        if runtime is None or runtime.client is None:
            return None
        if not runtime.connected:
            return None
        return runtime.client

    def connected_account_ids(self) -> list[int]:
        """ID аккаунтов, у которых есть живое подключение к Telegram."""
        return [
            account_id
            for account_id, runtime in self._runtimes.items()
            if runtime.connected
        ]

    async def is_live(self, account_id: int) -> bool:
        runtime = self._runtimes.get(account_id)
        if runtime is None or runtime.client is None:
            return False
        client = runtime.client
        try:
            if not client.is_connected():
                return False
            return bool(await client.is_user_authorized())
        except Exception:  # noqa: BLE001
            return False

    def cooldown_left(self, account_id: int) -> float:
        runtime = self._runtimes.get(account_id)
        if runtime is None:
            return 0.0
        return max(0.0, runtime.next_allowed_at - time.time())

    def set_cooldown(self, account_id: int, seconds: float) -> None:
        self.runtime(account_id).next_allowed_at = time.time() + max(0.0, seconds)

    def reset_proxy_fallback(self, account_id: int) -> None:
        # В Telethon нет отдельного fallback-состояния; метод оставлен для
        # совместимости с маршрутами панели.
        _ = account_id

    def _set_db_status(
        self,
        account_id: int,
        status: str,
        error: str | None = None,
        *,
        phone: str | None = None,
    ) -> None:
        try:
            with SessionLocal() as db:
                account = db.get(Account, account_id)
                if account is None:
                    return
                account.status = status
                account.last_error = error
                if phone:
                    account.phone = phone
                db.commit()
        except Exception:  # noqa: BLE001
            log.exception("Не удалось обновить статус аккаунта #%s", account_id)

    def _account_credentials(self, account: Account) -> tuple[int, str]:
        api_id = int(account.api_id or settings.tg_api_id or 0)
        api_hash = (account.api_hash or settings.tg_api_hash or "").strip()
        if not api_id or not api_hash:
            raise ValueError(
                "Не заданы api_id/api_hash. Укажите их в карточке аккаунта "
                "или в .env (TG_API_ID, TG_API_HASH)."
            )
        return api_id, api_hash

    def _create_client(self, account: Account) -> Any:
        if not TELEGRAM_AVAILABLE:
            raise RuntimeError(
                "Библиотека telethon не установлена: " + TELEGRAM_IMPORT_ERROR
            )
        api_id, api_hash = self._account_credentials(account)
        session_path = _session_path(account.id)
        session_path.parent.mkdir(parents=True, exist_ok=True)
        proxy = _proxy_dict(account.proxy_url)
        return TelegramClient(
            str(session_path),
            api_id,
            api_hash,
            proxy=proxy,
            device_model=settings.tg_device_model,
            system_version=settings.tg_system_version,
            app_version=settings.tg_app_version,
            lang_code=settings.tg_lang_code,
            system_lang_code=settings.tg_lang_code,
            connection_retries=5,
            retry_delay=3,
            auto_reconnect=True,
            request_retries=3,
            timeout=20,
            flood_sleep_threshold=60,
        )

    # ------------------------------------------------------------------ #
    # Авторизация
    # ------------------------------------------------------------------ #
    async def request_code(self, account_id: int) -> str:
        """Создаёт клиента и просит Telegram прислать код."""
        with SessionLocal() as db:
            account = db.get(Account, account_id)
            if account is None:
                raise ValueError("Аккаунт не найден")
            phone = normalize_phone(account.phone or "")
            if not phone:
                raise ValueError("Сначала укажите корректный номер телефона")
            account.phone = phone
            db.commit()

        await self.stop(account_id)
        client = self._create_client(account)
        runtime = self.runtime(account_id)
        runtime.client = client
        runtime.auth_phone = phone
        runtime.status = ACCOUNT_CONNECTING
        runtime.started_at = time.time()
        self._set_db_status(account_id, ACCOUNT_CONNECTING)
        self._bind_events(runtime, client)

        try:
            await client.connect()
            if await client.is_user_authorized():
                await self._authorized(runtime)
                return "already"
            sent = await client.send_code_request(phone)
            runtime.code_hash = getattr(sent, "phone_code_hash", None)
            runtime.status = ACCOUNT_CODE
            self._set_db_status(account_id, ACCOUNT_CODE)
            log_event("tg", f"Аккаунт #{account_id}: код подтверждения отправлен")
            return "code"
        except PhoneNumberInvalidError as exc:
            await self._fail_auth(runtime, "Telegram считает номер некорректным")
            raise ValueError("Telegram считает номер некорректным") from exc
        except FloodWaitError as exc:
            seconds = int(getattr(exc, "seconds", 60) or 60)
            await self._fail_auth(runtime, f"Слишком часто. Подождите {seconds} с")
            raise ValueError(f"Слишком часто. Подождите {seconds} секунд") from exc
        except Exception as exc:  # noqa: BLE001
            await self._fail_auth(runtime, str(exc))
            raise

    async def submit_code(self, account_id: int, code: str) -> str:
        """Подтверждает код. Возвращает 'connected' или 'password'."""
        runtime = self.runtime(account_id)
        client = runtime.client
        if client is None:
            await self.start(account_id)
            runtime = self.runtime(account_id)
            client = runtime.client
        if client is None:
            raise ValueError("Сначала запросите код подтверждения")
        if not client.is_connected():
            await client.connect()
        phone = runtime.auth_phone
        if not phone:
            with SessionLocal() as db:
                account = db.get(Account, account_id)
                phone = normalize_phone(account.phone or "") if account else None
        if not phone:
            raise ValueError("Не найден номер аккаунта")
        try:
            await client.sign_in(
                phone=phone,
                code=(code or "").strip(),
                phone_code_hash=runtime.code_hash,
            )
        except SessionPasswordNeededError:
            runtime.status = ACCOUNT_PASSWORD
            self._set_db_status(account_id, ACCOUNT_PASSWORD)
            return "password"
        except PhoneCodeInvalidError as exc:
            raise ValueError("Неверный код подтверждения") from exc
        except PhoneCodeExpiredError as exc:
            raise ValueError("Код истёк — запросите новый") from exc
        except Exception as exc:  # noqa: BLE001
            raise ValueError(str(exc)) from exc

        await self._authorized(runtime)
        return "connected"

    async def submit_password(self, account_id: int, password: str) -> None:
        runtime = self.runtime(account_id)
        client = runtime.client
        if client is None:
            raise ValueError("Сначала запросите код подтверждения")
        if not client.is_connected():
            await client.connect()
        try:
            await client.sign_in(password=(password or "").strip())
        except PasswordHashInvalidError as exc:
            raise ValueError("Неверный пароль двухфакторной защиты") from exc
        except Exception as exc:  # noqa: BLE001
            raise ValueError(str(exc)) from exc
        await self._authorized(runtime)

    async def _authorized(self, runtime: AccountRuntime) -> None:
        client = runtime.client
        if client is None:
            return
        try:
            me = await client.get_me()
            runtime.me_phone = normalize_phone(getattr(me, "phone", None) or runtime.auth_phone)
            runtime.me_username = getattr(me, "username", None)
        except Exception:  # noqa: BLE001
            log.debug("Не удалось получить get_me для #%s", runtime.account_id)
        runtime.status = ACCOUNT_CONNECTED
        runtime.error = None
        runtime.code_hash = None
        try:
            with SessionLocal() as db:
                account = db.get(Account, runtime.account_id)
                if account is not None:
                    runtime.online_enabled = bool(account.online_enabled)
                    runtime.read_enabled = bool(account.read_enabled)
        except Exception:  # noqa: BLE001
            log.debug("Не удалось прочитать настройки поведения", exc_info=True)
        self._set_db_status(
            runtime.account_id,
            ACCOUNT_CONNECTED,
            phone=runtime.me_phone,
        )
        self._ensure_watchdog(runtime)
        self._ensure_presence(runtime)
        if runtime.read_enabled:
            task = asyncio.create_task(self._mark_all_read(runtime))
            _read_tasks.add(task)
            task.add_done_callback(_read_tasks.discard)
        log_event(
            "tg",
            f"Аккаунт #{runtime.account_id}: подключён"
            + (f" как {runtime.me_phone}" if runtime.me_phone else ""),
        )
        notifier.send_bg(
            f"✅ Аккаунт #{runtime.account_id} подключён к Telegram"
            + (f" {runtime.me_phone}" if runtime.me_phone else "")
        )

    async def _fail_auth(self, runtime: AccountRuntime, message: str) -> None:
        runtime.status = ACCOUNT_ERROR
        runtime.error = message
        self._set_db_status(runtime.account_id, ACCOUNT_ERROR, message)
        log_event("tg", f"Аккаунт #{runtime.account_id}: ошибка входа — {message}")
        log_notifier.send_bg(
            f"⚠️ Аккаунт #{runtime.account_id}: не удалось войти в Telegram\n"
            f"<code>{html.escape(message[:400])}</code>"
        )

    # ------------------------------------------------------------------ #
    # Start / stop
    # ------------------------------------------------------------------ #
    async def start(self, account_id: int) -> AccountRuntime:
        if not TELEGRAM_AVAILABLE:
            raise RuntimeError(
                "Библиотека telethon не установлена: " + TELEGRAM_IMPORT_ERROR
            )
        runtime = self.runtime(account_id)
        async with self._lock(account_id):
            if runtime.connected and await self.is_live(account_id):
                self._ensure_watchdog(runtime)
                return runtime
            await self._stop_client(runtime)

            with SessionLocal() as db:
                account = db.get(Account, account_id)
                if account is None:
                    raise ValueError("Аккаунт не найден")
                session_path = _session_path(account_id)
                if not session_path.exists() or session_path.stat().st_size == 0:
                    runtime.status = ACCOUNT_DISCONNECTED
                    self._set_db_status(account_id, ACCOUNT_DISCONNECTED)
                    return runtime

            client = self._create_client(account)
            runtime.client = client
            runtime.started_at = time.time()
            runtime.status = ACCOUNT_CONNECTING
            runtime.error = None
            self._set_db_status(account_id, ACCOUNT_CONNECTING)
            self._bind_events(runtime, client)

            try:
                await client.connect()
                if not await client.is_user_authorized():
                    raise RuntimeError("сессия не авторизована, нужен вход по коду")
            except Exception as exc:  # noqa: BLE001
                runtime.status = ACCOUNT_ERROR
                runtime.error = str(exc)
                runtime.client = None
                try:
                    await client.disconnect()
                except Exception:  # noqa: BLE001
                    pass
                self._set_db_status(account_id, ACCOUNT_ERROR, str(exc))
                raise

            await self._authorized(runtime)
            return runtime

    async def restore_all(self) -> None:
        with SessionLocal() as db:
            accounts = db.scalars(select(Account)).all()
            prepared = [(a.id, a.status) for a in accounts]
        for account_id, _status in prepared:
            path = _session_path(account_id)
            if path.exists() and path.stat().st_size > 0:
                try:
                    await self.start(account_id)
                except Exception:  # noqa: BLE001
                    log.exception("Не удалось восстановить аккаунт #%s", account_id)
            else:
                self._set_db_status(account_id, ACCOUNT_DISCONNECTED)

    async def stop(
        self,
        account_id: int,
        logout: bool = False,
        remove_session: bool = False,
    ) -> None:
        async with self._lock(account_id):
            runtime = self.runtime(account_id)
            await self._stop_client(runtime, logout=logout)
            runtime.status = ACCOUNT_DISCONNECTED
            runtime.me_phone = None
            runtime.me_username = None
            runtime.next_allowed_at = 0.0
            path = _session_path(account_id)
            if remove_session or logout:
                path.unlink(missing_ok=True)
                for extra in settings.sessions_path.glob(f"acc_{account_id}.session-*"):
                    extra.unlink(missing_ok=True)
                self._set_db_status(account_id, ACCOUNT_DISCONNECTED)
            else:
                self._set_db_status(account_id, ACCOUNT_DISCONNECTED)

    async def _stop_client(
        self, runtime: AccountRuntime, *, logout: bool = False
    ) -> None:
        self._common_chat_cooldown_until.pop(runtime.account_id, None)
        self._common_chat_locks.pop(runtime.account_id, None)
        self._common_chat_keys = {
            key: value for key, value in self._common_chat_keys.items()
            if key[0] != runtime.account_id
        }
        client = runtime.client
        runtime.client = None
        task = runtime.watchdog_task
        runtime.watchdog_task = None
        if task is not None and task is not asyncio.current_task():
            task.cancel()
        presence = runtime.presence_task
        runtime.presence_task = None
        if presence is not None and presence is not asyncio.current_task():
            presence.cancel()
        if client is None:
            return
        try:
            if logout:
                await client.log_out()
        except Exception:  # noqa: BLE001
            log.debug("Ошибка log_out #%s", runtime.account_id, exc_info=True)
        try:
            await client.disconnect()
        except Exception:  # noqa: BLE001
            log.debug("Ошибка disconnect #%s", runtime.account_id, exc_info=True)

    async def stop_all(self) -> None:
        for account_id in list(self._runtimes):
            try:
                await self.stop(account_id)
            except Exception:  # noqa: BLE001
                log.exception("Не удалось остановить аккаунт #%s", account_id)

    def _ensure_watchdog(self, runtime: AccountRuntime) -> None:
        task = runtime.watchdog_task
        if task is not None and not task.done():
            return
        runtime.watchdog_task = asyncio.create_task(self._watchdog(runtime.account_id))

    # ------------------------------------------------------------------ #
    # Присутствие «в сети»
    # ------------------------------------------------------------------ #
    def _ensure_presence(self, runtime: AccountRuntime) -> None:
        if not runtime.online_enabled:
            return
        task = runtime.presence_task
        if task is not None and not task.done():
            return
        runtime.presence_task = asyncio.create_task(
            self._presence_loop(runtime.account_id)
        )

    async def _send_presence(self, runtime: AccountRuntime, online: bool) -> None:
        client = runtime.client
        if client is None or UpdateStatusRequest is None:
            return
        try:
            await client(UpdateStatusRequest(offline=not online))
        except Exception:  # noqa: BLE001
            log.debug(
                "Не удалось отправить статус присутствия #%s",
                runtime.account_id,
                exc_info=True,
            )

    async def _presence_loop(self, account_id: int) -> None:
        try:
            interval = max(30, int(settings.tg_presence_interval))
            while True:
                runtime = self._runtimes.get(account_id)
                if runtime is None or runtime.client is None:
                    return
                if runtime.online_enabled and runtime.connected:
                    await self._send_presence(runtime, True)
                await asyncio.sleep(interval)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("Цикл присутствия #%s упал", account_id)

    async def set_behavior(
        self, account_id: int, *, online: bool | None = None, read: bool | None = None
    ) -> None:
        """Включает/выключает «в сети» и авто-прочитку для аккаунта."""
        with SessionLocal() as db:
            account = db.get(Account, account_id)
            if account is None:
                raise ValueError("Аккаунт не найден")
            if online is not None:
                account.online_enabled = bool(online)
            if read is not None:
                account.read_enabled = bool(read)
            db.commit()
            online_value = bool(account.online_enabled)
            read_value = bool(account.read_enabled)

        runtime = self.runtime(account_id)
        runtime.online_enabled = online_value
        runtime.read_enabled = read_value
        if online_value and runtime.connected:
            await self._send_presence(runtime, True)
            self._ensure_presence(runtime)
        elif not online_value:
            task = runtime.presence_task
            runtime.presence_task = None
            if task is not None:
                task.cancel()
            if runtime.connected:
                await self._send_presence(runtime, False)

    async def _mark_all_read(self, runtime: AccountRuntime) -> None:
        """Отмечает входящие прочитанными после подключения."""
        client = runtime.client
        if client is None or not runtime.read_enabled:
            return
        try:
            dialogs = await client.get_dialogs(limit=60)
        except Exception:  # noqa: BLE001
            return
        for dialog in dialogs:
            if not runtime.read_enabled or runtime.client is not client:
                return
            if not getattr(dialog, "is_user", False):
                continue
            if getattr(dialog, "unread_count", 0) <= 0:
                continue
            if not getattr(dialog, "is_self", False):
                await asyncio.sleep(random.uniform(0.4, 1.6))
            try:
                await client.send_read_acknowledge(
                    dialog.entity,
                    max_id=getattr(getattr(dialog, "dialog", None), "top_message", None),
                    clear_mentions=True,
                )
            except Exception:  # noqa: BLE001
                log.debug("Прочитка диалога не удалась", exc_info=True)

    async def _watchdog(self, account_id: int) -> None:
        try:
            while True:
                await asyncio.sleep(20)
                runtime = self._runtimes.get(account_id)
                if runtime is None or runtime.client is None:
                    return
                client = runtime.client
                try:
                    if client.is_connected():
                        if runtime.status in (ACCOUNT_DISCONNECTED, ACCOUNT_ERROR):
                            runtime.status = ACCOUNT_CONNECTED
                            runtime.error = None
                            self._set_db_status(account_id, ACCOUNT_CONNECTED)
                        self._ensure_presence(runtime)
                        continue
                except Exception:  # noqa: BLE001
                    pass
                log_event("tg", f"Аккаунт #{account_id}: соединение потеряно")
                runtime.status = ACCOUNT_DISCONNECTED
                self._set_db_status(account_id, ACCOUNT_DISCONNECTED, "соединение потеряно")
                try:
                    await client.connect()
                    if await client.is_user_authorized():
                        runtime.status = ACCOUNT_CONNECTED
                        runtime.error = None
                        self._set_db_status(account_id, ACCOUNT_CONNECTED)
                        log_event("tg", f"Аккаунт #{account_id}: соединение восстановлено")
                except Exception:  # noqa: BLE001
                    log.debug("Не удалось переподключить #%s", account_id, exc_info=True)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("Watchdog аккаунта #%s упал", account_id)

    # ------------------------------------------------------------------ #
    # События
    # ------------------------------------------------------------------ #
    def _bind_events(self, runtime: AccountRuntime, client: Any) -> None:
        account_id = runtime.account_id

        async def on_message(event) -> None:
            if runtime.client is not client:
                return
            try:
                if not event.is_private or event.out:
                    return
                sender_id = getattr(event, "sender_id", None)
                if not sender_id:
                    return
                text = (getattr(event.message, "message", None) or "").strip()
                # Правка/удаление могли прийти уже после того, как событие
                # попало в буфер. Перед ответом перечитываем сообщение, чтобы
                # не отвечать на удалённый или устаревший текст.
                message_id = event.message.id

                async def verify() -> str | None:
                    if runtime.client is not client:
                        return None
                    try:
                        live = await client.get_messages(
                            event.input_chat, ids=message_id
                        )
                    except Exception:  # noqa: BLE001
                        return text
                    if live is None or getattr(live, "deleted", False):
                        return None
                    live_text = (getattr(live, "message", None) or "").strip()
                    return live_text or None

                sender = None
                try:
                    sender = await event.get_sender()
                except Exception:  # noqa: BLE001
                    sender = None
                phone = normalize_phone(getattr(sender, "phone", None)) if sender else None
                name = ""
                if sender is not None:
                    name = (
                        " ".join(
                            part
                            for part in [
                                getattr(sender, "first_name", None),
                                getattr(sender, "last_name", None),
                            ]
                            if part
                        ).strip()
                        or getattr(sender, "username", None)
                        or ""
                    )
                await self._mark_read(
                    runtime, event.input_chat, event.message.id
                )
                await self._handle_incoming(
                    runtime,
                    sender_id=sender_id,
                    phone=phone,
                    text=text,
                    pushname=name,
                    username=getattr(sender, "username", None) if sender else None,
                    verify=verify,
                    sender=sender,
                    input_chat=event.input_chat,
                    msg_id=event.message.id,
                )
            except Exception:  # noqa: BLE001
                log.exception(
                    "Ошибка обработки входящего сообщения аккаунта #%s", account_id
                )

        async def on_read(event) -> None:
            if runtime.client is not client:
                return
            try:
                peer = getattr(event, "peer", None)
                if not isinstance(peer, PeerUser):
                    return
                max_id = int(getattr(event, "max_id", 0) or 0)
                if not max_id:
                    return
                with SessionLocal() as db:
                    lead = db.scalar(
                        select(Lead).where(Lead.tg_user_id == peer.user_id)
                    )
                    if lead is None:
                        return
                    rows = db.scalars(
                        select(OutboundMessage).where(
                            OutboundMessage.lead_id == lead.id,
                            OutboundMessage.tg_message_id.is_not(None),
                            OutboundMessage.tg_message_id <= max_id,
                            OutboundMessage.read_at.is_(None),
                        )
                    ).all()
                    now = utcnow()
                    for row in rows:
                        row.read_at = now
                        if row.delivered_at is None:
                            row.delivered_at = now
                    db.commit()
            except Exception:  # noqa: BLE001
                log.debug("Ошибка обработки прочтения #%s", account_id, exc_info=True)

        async def on_edit(event) -> None:
            # Правки и удаления не должны запускать второй ответ. Актуальный
            # текст проверяется перед отправкой пачки, а уже отправленный
            # ответ не дублируется.
            return

        client.add_event_handler(on_message, events.NewMessage(incoming=True))
        client.add_event_handler(on_read, events.MessageRead(inbox=False))
        client.add_event_handler(on_edit, events.MessageEdited(incoming=True))
        client.add_event_handler(on_edit, events.MessageDeleted())

    async def _mark_read(
        self, runtime: AccountRuntime, peer: Any, message_id: int
    ) -> None:
        """Отмечает входящее прочитанным ДО ответа ИИ.

        Небольшая пауза имитирует человека, но ответ не может уйти раньше
        прочтения: обработчик дожидается результата перед запуском ИИ.
        """
        if not runtime.read_enabled or not message_id:
            return
        low = max(0.0, settings.tg_read_delay_min)
        high = max(low, settings.tg_read_delay_max)
        delay = random.uniform(low, high) if high > 0 else 0.0
        if delay:
            await asyncio.sleep(delay)
        client = runtime.client
        if client is None or not runtime.read_enabled:
            return
        try:
            await client.send_read_acknowledge(
                peer,
                max_id=message_id,
                clear_mentions=True,
            )
        except Exception:  # noqa: BLE001
            log.debug("Не удалось отметить прочитанным", exc_info=True)

    async def _handle_incoming(
        self,
        runtime: AccountRuntime,
        *,
        sender_id: int,
        phone: str | None,
        text: str,
        pushname: str,
        username: str | None,
        verify: Any = None,
        sender: Any = None,
        input_chat: Any = None,
        msg_id: int | None = None,
    ) -> None:
        # Личные сообщения ботов и служебного аккаунта Telegram не являются
        # лидами (в том числе сообщения с кодами входа).
        if sender_id <= 0 or sender_id == 777000 or (
            sender is not None
            and (getattr(sender, "bot", False) or getattr(sender, "is_self", False))
        ):
            return
        configured_words = get_setting("stop_words")
        if configured_words is not None:
            stop_words = [
                word.strip().lower()
                for word in configured_words.split(",")
                if word.strip()
            ]
        else:
            stop_words = settings.stop_word_list
        is_stop = any(word in text.lower() for word in stop_words)
        autopause = get_bool("autopause_on_reply", True)
        telegram_key = f"tg:{sender_id}"

        with SessionLocal() as db:
            lead = db.scalar(select(Lead).where(Lead.tg_user_id == sender_id))
            if lead is None:
                lead = db.scalar(select(Lead).where(Lead.phone == telegram_key))
            phone_lead = None
            if lead is None and phone:
                phone_lead = db.scalar(select(Lead).where(Lead.phone == phone))
                if phone_lead is not None and phone_lead.tg_user_id in (None, sender_id):
                    lead = phone_lead
            if lead is None:
                lead = Lead(
                    # Стабильный ключ для существующей схемы и очереди ИИ.
                    # Это не номер: отправка разрешает его только по Telegram ID.
                    phone=phone if phone and phone_lead is None else telegram_key,
                    name=pushname or None,
                    source="telegram_in",
                    status=LEAD_IN_WORK,
                    tg_user_id=sender_id,
                    tg_username=username,
                )
                db.add(lead)
                db.flush()
            else:
                lead.tg_user_id = sender_id
                if username:
                    lead.tg_username = username
                if lead.status in (LEAD_NEW,):
                    lead.status = LEAD_IN_WORK
                if not lead.name and pushname:
                    lead.name = pushname
            if (
                getattr(input_chat, "user_id", None) == sender_id
                and getattr(input_chat, "access_hash", None) is not None
            ):
                lead.tg_access_hash = input_chat.access_hash
                lead.tg_access_account_id = runtime.account_id
            elif (
                getattr(sender, "id", None) == sender_id
                and not getattr(sender, "min", False)
                and getattr(sender, "access_hash", None) is not None
            ):
                lead.tg_access_hash = sender.access_hash
                lead.tg_access_account_id = runtime.account_id
            lead_name = lead.name or pushname or phone or str(sender_id)
            lead_id = lead.id

            db.add(
                Reply(
                    account_id=runtime.account_id,
                    lead_id=lead_id,
                    phone=lead.phone,
                    name=lead_name,
                    text=text or "[медиа/пустое сообщение]",
                )
            )

            active = db.scalars(
                select(Enrollment).where(
                    Enrollment.lead_id == lead_id,
                    Enrollment.status.in_([ENROLL_PENDING, ENROLL_SENDING]),
                )
            ).all()
            for enrollment in active:
                if is_stop:
                    enrollment.next_run_at = None
                    enrollment.status = ENROLL_OPTED_OUT
                    enrollment.stopped_reason = "лид отказался"
                elif autopause:
                    enrollment.next_run_at = None
                    enrollment.status = ENROLL_REPLIED
                    enrollment.stopped_reason = "получен ответ"

            if is_stop:
                lead.status = LEAD_OPTED_OUT
            elif lead.status in (LEAD_NEW, LEAD_IN_WORK):
                lead.status = LEAD_REPLIED
            db.commit()

        log_event(
            "reply",
            f"Ответ от {lead.phone}" + (" (отказ)" if is_stop else "") + f": {text[:200]}",
        )
        suffix = "\n\n🚫 <i>Отказ — рассылка остановлена.</i>" if is_stop else ""
        ai_forwarded = False
        if not is_stop and text.strip():
            from . import ai_dialog

            ai_forwarded = ai_dialog.operator_chat_for_lead(lead_id) is not None
            ai_dialog.schedule(
                runtime.account_id, lead.phone, text, lead_name, verify=verify
            )

        if not ai_forwarded:
            (log_notifier if log_notifier.enabled else notifier).send_bg(
                f"💬 <b>Ответ в Telegram</b>\n"
                f"<b>{html.escape(lead_name)}</b> · {html.escape(lead.phone)}\n\n"
                f"{html.escape(text[:1500]) or '[медиа]'}{suffix}"
            )

    # ------------------------------------------------------------------ #
    # Отправка и проверка
    # ------------------------------------------------------------------ #
    async def _ensure_peer(self, client: Any, account_id: int, phone: str) -> Any:
        with SessionLocal() as db:
            lead = db.scalar(select(Lead).where(Lead.phone == phone))
            if lead is None:
                raise ValueError("Лид не найден")
            user_id = lead.tg_user_id
            access_hash = lead.tg_access_hash
            access_account_id = lead.tg_access_account_id
            username = lead.tg_username
        # InputPeer из сессии принадлежит именно аккаунту-отправителю.
        # Скрытый номер не мешает отвечать человеку, который уже написал.
        if user_id:
            try:
                peer = await client.get_input_entity(PeerUser(user_id))
                if (
                    getattr(peer, "user_id", None) == user_id
                    and getattr(peer, "access_hash", None) is not None
                ):
                    return peer
            except Exception:  # noqa: BLE001
                log.debug("Нет пользователя %s в сессии #%s", user_id, account_id)
        if user_id and access_hash is not None and access_account_id == account_id:
            return InputPeerUser(user_id, access_hash)
        if phone.startswith("tg:"):
            if user_id and username:
                peer = await self._resolve_peer(
                    client, {"kind": "user", "username": username}
                )
                # Username мог сменить владельца; ответ адресуем только исходному ID.
                if getattr(peer, "user_id", None) == user_id:
                    return peer
            raise ValueError("не удалось получить Telegram-получателя для ответа")
        result = await self._resolve_phone(client, phone)
        if not result.get("exists"):
            raise ValueError(result.get("error") or "not on telegram")
        with SessionLocal() as db:
            lead = db.scalar(select(Lead).where(Lead.phone == phone))
            if lead is not None:
                lead.tg_user_id = result.get("user_id")
                lead.tg_access_hash = result.get("access_hash")
                lead.tg_access_account_id = account_id
                lead.tg_username = result.get("username") or lead.tg_username
                db.commit()
                user_id = lead.tg_user_id
                access_hash = lead.tg_access_hash
        if user_id and access_hash is None:
            # resolvePhone иногда отдаёт только id без access_hash.
            try:
                return await client.get_input_entity(user_id)
            except Exception:  # noqa: BLE001
                log.debug("Не удалось получить input peer по id", exc_info=True)
        if not user_id or access_hash is None:
            raise ValueError("не удалось получить Telegram ID пользователя")
        return InputPeerUser(user_id, access_hash)

    async def send_text(self, account_id: int, phone: str, text: str) -> int | None:
        runtime = self.runtime(account_id)
        client = runtime.client
        if not runtime.connected or client is None:
            raise RuntimeError(
                "Telegram-аккаунт не подключён или переподключается"
            )
        chunks = _split_text(text)
        if not chunks:
            return None
        async with runtime.send_lock:
            peer = await self._ensure_peer(client, account_id, phone)
            last_id: int | None = None
            for index, chunk in enumerate(chunks):
                if index:
                    await asyncio.sleep(random.uniform(0.3, 0.9))
                try:
                    message = await client.send_message(
                        peer, chunk, link_preview=False
                    )
                    last_id = getattr(message, "id", None)
                except FloodWaitError as exc:
                    seconds = int(getattr(exc, "seconds", 60) or 60)
                    if seconds <= 120:
                        await asyncio.sleep(seconds + 1)
                        message = await client.send_message(
                            peer, chunk, link_preview=False
                        )
                        last_id = getattr(message, "id", None)
                    else:
                        raise RuntimeError(f"FloodWait {seconds} секунд") from exc
                except RPCError as exc:
                    raise RuntimeError(
                        f"Telegram отклонил сообщение: {type(exc).__name__}: {exc}"
                    ) from exc
            return last_id

    async def send_typing(
        self, account_id: int, phone: str, seconds: float = 0.0
    ) -> None:
        runtime = self.runtime(account_id)
        client = runtime.client
        if not runtime.connected or client is None:
            return
        try:
            peer = await self._ensure_peer(client, account_id, phone)
        except Exception:  # noqa: BLE001
            return
        delay = max(0.0, float(seconds or 0.0))
        try:
            async with client.action(peer, "typing", delay=4):
                if delay > 0:
                    await asyncio.sleep(delay)
        except Exception:  # noqa: BLE001
            log.debug("Не удалось показать «печатает» для %s", phone, exc_info=True)

    # ------------------------------------------------------------------ #
    # Отправка по peer — для серого контура: личка по username/ID и реплай
    # в чате. Телефона у лида из чата может не быть вовсе.
    # ------------------------------------------------------------------ #
    @staticmethod
    def _peer_input(peer: dict) -> Any:
        """Готовит input-peer по описанию, если хватает ID и access_hash."""
        kind = (peer or {}).get("kind")
        if kind == "user":
            user_id = peer.get("id")
            access_hash = peer.get("access_hash")
            if user_id and access_hash is not None:
                return InputPeerUser(int(user_id), int(access_hash))
            return None
        chat_id = peer.get("id")
        if not chat_id:
            return None
        chat_id = int(chat_id)
        access_hash = peer.get("access_hash")
        if access_hash is not None:
            return InputPeerChannel(chat_id, int(access_hash))
        return InputPeerChat(chat_id if chat_id > 0 else -chat_id)

    async def _resolve_peer(self, client: Any, peer: dict) -> Any:
        target = self._peer_input(peer)
        if target is not None:
            return target
        username = (peer.get("username") or "").lstrip("@")
        if not username:
            raise ValueError("у лида нет ни ID, ни username")
        try:
            result = await client(ResolveUsernameRequest(username))
        except RPCError as exc:
            raise RuntimeError(f"username @{username} не разрешился: {exc}") from exc
        user = next(
            (item for item in list(getattr(result, "users", None) or [])),
            None,
        )
        if user is None:
            raise RuntimeError(f"username @{username} не найден")
        return InputPeerUser(user.id, user.access_hash)

    async def send_typing_peer(
        self, account_id: int, peer: dict, seconds: float = 3.0
    ) -> None:
        runtime = self.runtime(account_id)
        client = runtime.client
        if not runtime.connected or client is None:
            return
        try:
            target = await self._resolve_peer(client, peer)
            async with client.action(target, "typing", delay=max(1.0, seconds)):
                await asyncio.sleep(max(0.0, seconds))
        except Exception:  # noqa: BLE001
            log.debug("Не удалось показать «печатает» в чате", exc_info=True)

    _FALLBACK_ERRORS = (
        "userprivacyrestricted",
        "msgidinvalid",
        "usernotmutualcontact",
        "channelprivate",
        "chatwriteforbidden",
        "peeridinvalid",
    )

    async def send_peer_text(
        self,
        account_id: int,
        peer: dict,
        text: str,
        reply_to: int | None = None,
    ) -> int | None:
        """Отправляет текст в личку или в чат. При закрытой приватности —
        реплай в исходном чате, если он передан."""
        runtime = self.runtime(account_id)
        client = runtime.client
        if not runtime.connected or client is None:
            raise RuntimeError("Telegram-аккаунт не подключён или переподключается")
        chunks = _split_text(text)
        if not chunks:
            return None
        async with runtime.send_lock:
            target = await self._resolve_peer(client, peer)
            fallback = peer.get("fallback_chat")
            allow_fallback = bool(peer.get("allow_fallback", True))
            if target is not None and peer.get("kind") == "chat":
                reply_to = peer.get("reply_to") or reply_to
            last_id: int | None = None
            index = 0
            while index < len(chunks):
                chunk = chunks[index]
                if index:
                    await asyncio.sleep(random.uniform(0.3, 0.9))
                try:
                    message = await client.send_message(
                        target, chunk, reply_to=reply_to, link_preview=False
                    )
                    last_id = getattr(message, "id", None)
                except FloodWaitError as exc:
                    seconds = int(getattr(exc, "seconds", 60) or 60)
                    if seconds > 120:
                        raise RuntimeError(f"FloodWait {seconds} секунд") from exc
                    await asyncio.sleep(seconds + 1)
                    continue
                except RPCError as exc:
                    name = type(exc).__name__.lower()
                    if (
                        allow_fallback
                        and fallback
                        and peer.get("kind") == "user"
                        and any(marker in name for marker in self._FALLBACK_ERRORS)
                    ):
                        target = await self._resolve_peer(client, fallback)
                        reply_to = fallback.get("reply_to")
                        peer = {**peer, "kind": "chat"}
                        allow_fallback = False
                        continue
                    raise RuntimeError(
                        f"Telegram отклонил сообщение: {type(exc).__name__}: {exc}"
                    ) from exc
                index += 1
            return last_id

    async def resolve_chat(self, account_id: int, ref: str) -> dict:
        """Разрешает @username / инвайт-ссылку / ID в описание чата."""
        runtime = self.runtime(account_id)
        client = runtime.client
        if not runtime.connected or client is None:
            raise RuntimeError("Telegram-аккаунт не подключён")
        value = (ref or "").strip()
        if not value:
            raise ValueError("пустая ссылка")
        async with runtime.send_lock:
            try:
                if value.startswith("+"):
                    checked = await client(CheckChatInviteRequest(value[1:]))
                    chat = getattr(checked, "chat", None)
                    if chat is None:
                        invite = await client(ImportChatInviteRequest(value[1:]))
                        chats = list(getattr(invite, "chats", None) or [])
                        chat = chats[0] if chats else None
                elif value.lstrip("-").isdigit():
                    chat = await client.get_entity(int(value))
                else:
                    chat = await client.get_entity(value)
            except RPCError as exc:
                raise RuntimeError(f"чат не разрешился: {type(exc).__name__}: {exc}") from exc
        if chat is None:
            raise RuntimeError("чат не найден")
        kind = (
            "channel"
            if getattr(chat, "broadcast", False)
            else "group"
            if getattr(chat, "megagroup", False)
            else "chat"
        )
        if kind != "channel":
            try:
                await client(JoinChannelRequest(chat))
            except RPCError:
                pass
        return {
            "chat_id": int(getattr(chat, "id", 0) or 0),
            "access_hash": getattr(chat, "access_hash", None),
            "title": getattr(chat, "title", None) or value,
            "chat_type": kind,
        }

    async def resolve_group_ref(self, account_id: int, ref: str) -> dict:
        """Читает группу для импорта, не вступая и не отправляя сообщения.

        Приглашение принимается только для группы, где аккаунт уже состоит:
        временный просмотр по инвайту не даёт права отправлять сообщения.
        ``ref`` уже нормализован импортёром: @username, +hash или Telegram ID.
        """
        runtime = self.runtime(account_id)
        client = runtime.client
        if not runtime.connected or client is None:
            raise RuntimeError("Telegram-аккаунт не подключён")
        value = (ref or "").strip()
        if not value:
            raise ValueError("пустая ссылка на группу")
        async with runtime.send_lock:
            try:
                if value.startswith("+"):
                    checked = await client(CheckChatInviteRequest(value[1:]))
                    if not isinstance(checked, ChatInviteAlready):
                        raise ValueError("Для приватной группы аккаунт должен уже быть участником")
                    chat = checked.chat
                else:
                    target = int(value) if value.lstrip("-").isdigit() else value
                    chat = await client.get_entity(target)
            except FloodWaitError:
                # Импортёр приостанавливает пакет; не маскируем ограничение
                # как ошибку одной строки и не продолжаем запросы к Telegram.
                raise
            except RPCError as exc:
                raise RuntimeError(f"группа не разрешилась: {type(exc).__name__}: {exc}") from exc

        is_channel = isinstance(chat, Channel)
        if not (is_channel or isinstance(chat, Chat)):
            raise ValueError("По ссылке найдена не группа или нет доступа к группе")
        if is_channel and (getattr(chat, "broadcast", False) or not getattr(chat, "megagroup", False)):
            raise ValueError("По ссылке найден канал, а не группа")
        if getattr(chat, "deactivated", False) or getattr(chat, "kicked", False):
            raise ValueError("Группа недоступна или больше не активна")
        access_hash = getattr(chat, "access_hash", None)
        if is_channel and (access_hash is None or getattr(chat, "min", False)):
            raise ValueError("Telegram не вернул полный доступ к группе")
        can_write = not any(
            bool(getattr(getattr(chat, rights, None), flag, False))
            for rights in ("banned_rights", "default_banned_rights")
            for flag in ("view_messages", "send_messages", "send_plain")
        )
        return {
            # У обычных групп нет access_hash: отрицательный marked ID
            # не даст Telethon спутать группу с пользователем с тем же ID.
            "chat_id": int(chat.id) if is_channel else -int(chat.id),
            "access_hash": access_hash,
            "title": chat.title,
            "username": getattr(chat, "username", None),
            "kind": "group",
            "members": max(0, int(getattr(chat, "participants_count", 0) or 0)),
            "can_write": can_write,
            "joined": not bool(getattr(chat, "left", False)),
        }

    async def find_group_offer(
        self, account_id: int, user_id: int, access_hash: int | None = None
    ) -> dict | None:
        """Находит последнее успешно отправленное предложение в общей группе.

        Проверяет только чаты, в которые именно этот аккаунт успешно отправил
        сообщение. Список общих чатов берётся у Telegram с пагинацией; членство
        и принадлежность аккаунту не выводятся из имени или ссылки.
        """
        runtime = self.runtime(account_id)
        client = runtime.client
        if not user_id or access_hash is None or not runtime.connected or client is None:
            return None
        now = time.monotonic()
        if self._common_chat_cooldown_until.get(account_id, 0.0) > now:
            return None

        # Снимок логов перед сетевым запросом; соединение БД не держим через await.
        from ..models import GROUP_SEND_SENT, GroupOutreach, GroupSendLog, ParsedChat

        with SessionLocal() as db:
            rows = db.execute(
                select(
                    GroupSendLog.id.label("log_id"),
                    GroupSendLog.chat_title,
                    GroupSendLog.body,
                    GroupSendLog.ai_context,
                    GroupSendLog.lang,
                    GroupSendLog.outreach_id,
                    GroupSendLog.created_at,
                    ParsedChat.chat_id,
                    ParsedChat.access_hash,
                    ParsedChat.title,
                    ParsedChat.username,
                    GroupOutreach.template_id,
                )
                .join(ParsedChat, GroupSendLog.chat_pk == ParsedChat.id)
                .outerjoin(GroupOutreach, GroupOutreach.id == GroupSendLog.outreach_id)
                .where(
                    GroupSendLog.account_id == account_id,
                    GroupSendLog.status == GROUP_SEND_SENT,
                    GroupSendLog.body != "",
                    GroupSendLog.chat_pk.is_not(None),
                    ParsedChat.chat_id.is_not(None),
                    ParsedChat.kind.in_(["group", "chat"]),
                )
                .order_by(GroupSendLog.created_at.desc(), GroupSendLog.id.desc())
            ).all()

        # Ключ включает тип peer: ID обычного Chat и Channel могут совпадать.
        offers: dict[tuple[str, int], dict] = {}
        for row in rows:
            if not (row.body or "").strip():
                continue
            group_key = (
                "channel" if row.access_hash is not None or row.username else "chat",
                abs(int(row.chat_id)),
            )
            if group_key in offers:
                continue
            offers[group_key] = {
                "log_id": int(row.log_id),
                "chat_id": int(row.chat_id),
                "chat_title": str(row.chat_title or row.title or ""),
                "body": str(row.body),
                "ai_context": str(row.ai_context or "")[:4000],
                "lang": str(row.lang) if row.lang else None,
                "template_id": int(row.template_id) if row.template_id is not None else None,
                "outreach_id": int(row.outreach_id) if row.outreach_id is not None else None,
                "sent_at": row.created_at.isoformat() if row.created_at else None,
            }
        if not offers:
            return None
        if GetCommonChatsRequest is None:
            log.debug("messages.getCommonChats недоступен для аккаунта #%s", account_id)
            return None

        common_key = (account_id, int(user_id))
        now = time.monotonic()
        self._common_chat_keys = {
            key: value for key, value in self._common_chat_keys.items()
            if value[0] > now
        }
        cached = self._common_chat_keys.get(common_key)
        if cached is not None and cached[0] > now:
            common_keys = cached[1]
        else:
            if cached is not None:
                self._common_chat_keys.pop(common_key, None)
            lock = self._common_chat_locks.setdefault(account_id, asyncio.Lock())
            async with lock:
                # Повторное входящее могло заполнить кэш, пока ждали. Кэшируем
                # только общие чаты: новый оффер всегда берётся из свежих логов.
                cached = self._common_chat_keys.get(common_key)
                if cached is not None and cached[0] > time.monotonic():
                    common_keys = cached[1]
                else:
                    common_keys: set[tuple[str, int]] = set()
                    max_id = 0
                    seen_pages: set[int] = set()
                    returned_count = 0
                    limit = 100
                    if self._common_chat_cooldown_until.get(account_id, 0.0) > time.monotonic():
                        return None
                    while True:
                        try:
                            response = await client(
                                GetCommonChatsRequest(
                                    InputUser(int(user_id), int(access_hash)), max_id, limit
                                )
                            )
                        except FloodWaitError as exc:
                            seconds = max(1, int(getattr(exc, "seconds", 60) or 60))
                            self._common_chat_cooldown_until[account_id] = time.monotonic() + seconds
                            log.debug(
                                "FloodWait общих чатов аккаунта #%s: %s сек.", account_id, seconds
                            )
                            return None
                        except (RPCError, ValueError, TypeError) as exc:
                            log.debug(
                                "Не удалось получить общие чаты для #%s: %s", user_id, exc
                            )
                            return None
                        except Exception:  # noqa: BLE001
                            log.debug(
                                "Ошибка получения общих чатов для #%s", user_id, exc_info=True
                            )
                            return None

                        chats = list(getattr(response, "chats", None) or [])
                        if not chats:
                            break
                        returned_count += len(chats)
                        page_ids: list[int] = []
                        for common_chat in chats:
                            raw_id = getattr(common_chat, "id", None)
                            if raw_id:
                                page_ids.append(abs(int(raw_id)))
                            if any(getattr(common_chat, flag, False) for flag in ("left", "kicked", "deactivated")):
                                continue
                            if isinstance(common_chat, Channel):
                                if (
                                    getattr(common_chat, "broadcast", False)
                                    or not getattr(common_chat, "megagroup", False)
                                ):
                                    continue
                                key = ("channel", abs(int(common_chat.id)))
                            elif isinstance(common_chat, Chat):
                                key = ("chat", abs(int(common_chat.id)))
                            else:
                                continue
                            common_keys.add(key)

                        if not page_ids:
                            break
                        count = getattr(response, "count", None)
                        if isinstance(count, int) and returned_count >= count:
                            break
                        # Опускаем max_id ниже уже просмотренной границы.
                        next_max = min(page_ids) - 1
                        if next_max <= 0 or next_max in seen_pages:
                            break
                        if max_id and next_max >= max_id:
                            break
                        seen_pages.add(next_max)
                        if len(chats) < limit and not hasattr(response, "count"):
                            break
                        max_id = next_max
                    if runtime.client is not client or not runtime.connected:
                        return None
                    if len(self._common_chat_keys) >= 512:
                        oldest = next(iter(self._common_chat_keys))
                        self._common_chat_keys.pop(oldest, None)
                    self._common_chat_keys[common_key] = (
                        time.monotonic() + 60.0,
                        frozenset(common_keys),
                    )

        result = next((offer for key, offer in offers.items() if key in common_keys), None)
        return dict(result) if result is not None else None

    async def search_chats(
        self, account_id: int, query: str, limit: int = 40, *, groups_only: bool = True
    ) -> list[dict]:
        """Ищет публичные группы по названию/username через contacts.search.

        Telegram разделяет ответ на my_results (локальные совпадения) и
        results (глобальные). Берём только peers из results: список chats
        содержит метаданные обеих выдач и сам по себе источником не является.
        У этого метода нет пагинации; дополнительные ключи подбирает парсер.
        """
        words = (query or "").strip()
        if not words:
            return []
        runtime = self.runtime(account_id)
        client = runtime.client
        if not runtime.connected or client is None:
            raise RuntimeError("Telegram-аккаунт не подключён")
        if SearchContactsRequest is None:
            raise RuntimeError("Поиск Telegram недоступен: проверьте установку Telethon")
        limit = max(1, min(100, int(limit)))
        async with runtime.send_lock:
            try:
                result = await client(SearchContactsRequest(q=words, limit=limit))
            except FloodWaitError as exc:
                seconds = int(getattr(exc, "seconds", 60) or 60)
                raise RuntimeError(f"Telegram ограничил поиск: FloodWait {seconds} секунд") from exc

        def peer_key(peer: Any) -> tuple[str, int] | None:
            for kind in ("channel", "chat", "user"):
                value = getattr(peer, f"{kind}_id", None)
                if value is not None:
                    return kind, int(value)
            return None

        local = {peer_key(peer) for peer in (getattr(result, "my_results", None) or [])}
        chats = {int(chat.id): chat for chat in (getattr(result, "chats", None) or [])}
        found: dict[tuple[str, int], dict] = {}
        for peer in (getattr(result, "results", None) or []):
            key = peer_key(peer)
            if key is None or key[0] == "user" or key in local or key in found:
                continue
            chat = chats.get(key[1])
            if chat is None or not getattr(chat, "title", None):
                continue
            broadcast = bool(getattr(chat, "broadcast", False))
            if groups_only and broadcast:
                continue
            if key[0] == "channel" and not (getattr(chat, "megagroup", False) or broadcast):
                continue
            if getattr(chat, "deactivated", False) or getattr(chat, "kicked", False):
                continue
            found[key] = {
                "chat_id": -key[1] if key[0] == "chat" else key[1],
                "access_hash": getattr(chat, "access_hash", None),
                "title": chat.title,
                "username": getattr(chat, "username", None),
                "kind": "channel" if broadcast else "group",
                "members": int(getattr(chat, "participants_count", 0) or 0),
                "about": None,
                "source": "global_search",
                "verified": bool(getattr(chat, "verified", False)),
                "can_write": not any(
                    bool(getattr(getattr(chat, "default_banned_rights", None), flag, False))
                    for flag in ("send_messages", "send_plain")
                ) and not broadcast,
            }
            if len(found) >= limit:
                break
        return list(found.values())

    async def chat_access_hash(self, account_id: int, chat_id: int, username: str) -> int:
        """Получает access_hash публичной группы для конкретного аккаунта.

        Hash из выдачи аккаунта-парсера нельзя переносить другому аккаунту.
        Проверка id защищает от отправки в чужую группу после смены username.
        """
        runtime = self.runtime(account_id)
        if not runtime.connected or runtime.client is None:
            raise RuntimeError("Telegram-аккаунт не подключён")
        async with runtime.send_lock:
            entity = await runtime.client.get_entity("@" + username.lstrip("@"))
        if int(getattr(entity, "id", 0)) != int(chat_id):
            raise RuntimeError("Username теперь принадлежит другому чату; повторите поиск")
        if getattr(entity, "broadcast", False) or not getattr(entity, "megagroup", False):
            raise RuntimeError("По username найдена не группа")
        access_hash = getattr(entity, "access_hash", None)
        if access_hash is None:
            raise RuntimeError("Telegram не вернул доступ к группе")
        return int(access_hash)

    async def join_chat(self, account_id: int, chat_id: int, access_hash: int | None) -> bool:
        """Вступает в группу/канал, чтобы отправитель мог писать."""
        runtime = self.runtime(account_id)
        client = runtime.client
        if not runtime.connected or client is None:
            raise RuntimeError("Telegram-аккаунт не подключён")
        async with runtime.send_lock:
            try:
                entity = await client.get_entity(
                    InputPeerChannel(int(chat_id), int(access_hash))
                    if access_hash is not None
                    else int(chat_id)
                )
            except RPCError as exc:
                raise RuntimeError(f"чат не разрешился: {type(exc).__name__}") from exc
            try:
                await client(JoinChannelRequest(entity))
            except FloodWaitError as exc:
                raise RuntimeError(
                    f"FloodWait {int(getattr(exc, 'seconds', 60) or 60)}"
                ) from exc
            except RPCError as exc:
                name = type(exc).__name__
                # Уже участник — это не ошибка.
                if any(
                    token in name.lower()
                    for token in ("alreadyparticipant", "useralreadyparticipant")
                ):
                    return True
                raise RuntimeError(f"вступить не удалось: {name}") from exc
        return True

    async def chat_about(self, account_id: int, chat_id: int, access_hash: int | None) -> dict:
        """Описание чата и число участников — для оценки ИИ."""
        runtime = self.runtime(account_id)
        client = runtime.client
        if not runtime.connected or client is None:
            return {}
        async with runtime.send_lock:
            try:
                entity = await client.get_entity(
                    InputPeerChannel(int(chat_id), int(access_hash))
                    if access_hash is not None
                    else int(chat_id)
                )
                full = await client(
                    GetFullChannelRequest(channel=entity)
                ) if getattr(entity, "broadcast", False) or getattr(
                    entity, "megagroup", False
                ) else None
            except Exception:  # noqa: BLE001
                log.debug("Не удалось прочитать описание чата", exc_info=True)
                return {}
        about = getattr(entity, "about", None)
        participants = int(getattr(entity, "participants_count", 0) or 0)
        if full is not None:
            chat_full = getattr(full, "full_chat", None)
            about = getattr(chat_full, "about", None) or about
            participants = int(getattr(chat_full, "participants_count", 0) or participants)
        return {"about": about, "members": participants}

    async def chat_messages(
        self, account_id: int, chat_id: int, access_hash: int | None, limit: int = 60
    ) -> list[str]:
        """Последние текстовые сообщения чата для языковой оценки."""
        runtime = self.runtime(account_id)
        client = runtime.client
        if not runtime.connected or client is None:
            raise RuntimeError("Telegram-аккаунт не подключён")
        async with runtime.send_lock:
            try:
                entity = await client.get_entity(
                    InputPeerChannel(int(chat_id), int(access_hash))
                    if access_hash is not None
                    else int(chat_id)
                )
            except RPCError as exc:
                raise RuntimeError(f"чат не разрешился: {type(exc).__name__}") from exc
        texts: list[str] = []
        try:
            async for message in client.iter_messages(entity, limit=max(1, limit)):
                text = (getattr(message, "message", None) or "").strip()
                if text and len(text) > 2:
                    texts.append(text)
        except FloodWaitError as exc:
            raise RuntimeError(
                f"FloodWait {int(getattr(exc, 'seconds', 60) or 60)}"
            ) from exc
        return texts

    async def chat_activity(
        self,
        account_id: int,
        chat_id: int,
        access_hash: int | None,
        limit: int = 60,
        *,
        recent_days: int = 7,
    ) -> dict:
        """Измеряет активность по датам и авторам ограниченной выборки.

        message.sender заполнен Telethon из users/chats той же страницы.
        Отдельных запросов за каждым автором нет. Боты, сообщения каналов,
        служебные записи и неизвестные авторы не считаются разговором людей.
        Метрики описывают только выборку, а не весь объём сообщений за неделю.
        """
        runtime = self.runtime(account_id)
        client = runtime.client
        if not runtime.connected or client is None:
            raise RuntimeError("Telegram-аккаунт не подключён")
        now = datetime.now(timezone.utc)
        recent_days = max(1, int(recent_days))
        cutoff = now - timedelta(days=recent_days)
        latest: datetime | None = None
        recent_messages = 0
        authors: set[int] = set()
        texts: list[str] = []
        sampled = 0
        unidentified = 0
        async with runtime.send_lock:
            entity = await client.get_entity(
                InputPeerChannel(int(chat_id), int(access_hash))
                if access_hash is not None
                else int(chat_id)
            )
            try:
                async for message in client.iter_messages(entity, limit=max(1, min(200, limit))):
                    sampled += 1
                    text = (getattr(message, "message", None) or "").strip()
                    if len(text) < 3 or getattr(message, "action", None) is not None:
                        continue
                    sender = getattr(message, "sender", None)
                    # User excludes anonymous channel/admin posts as well as
                    # bot-style channel mirrors in a discussion group.
                    if User is None or not isinstance(sender, User):
                        unidentified += 1
                        continue
                    if getattr(sender, "bot", False) or getattr(sender, "deleted", False):
                        continue
                    date = getattr(message, "date", None)
                    if not isinstance(date, datetime):
                        continue
                    date = date.replace(tzinfo=timezone.utc) if date.tzinfo is None else date.astimezone(timezone.utc)
                    if date > now + timedelta(minutes=5):
                        continue
                    texts.append(text)
                    latest = max(latest, date) if latest else date
                    if date >= cutoff:
                        recent_messages += 1
                        authors.add(int(sender.id))
            except FloodWaitError as exc:
                raise RuntimeError(
                    f"FloodWait {int(getattr(exc, 'seconds', 60) or 60)} секунд"
                ) from exc
        return {
            "messages": texts,
            "latest_message_at": latest,
            "recent_messages": recent_messages,
            "unique_authors": len(authors),
            "sampled_messages": sampled,
            "unidentified_messages": unidentified,
            "recent_days": recent_days,
        }

    async def send_chat_text(
        self, account_id: int, chat_id: int, access_hash: int | None, text: str
    ) -> int | None:
        """Отправка одного сообщения в группу от имени аккаунта-отправителя."""
        runtime = self.runtime(account_id)
        client = runtime.client
        if not runtime.connected or client is None:
            raise RuntimeError("Telegram-аккаунт не подключён или переподключается")
        chunks = _split_text(text)
        if not chunks:
            return None
        async with runtime.send_lock:
            try:
                target = await client.get_entity(
                    InputPeerChannel(int(chat_id), int(access_hash))
                    if access_hash is not None
                    else int(chat_id)
                )
            except RPCError as exc:
                raise RuntimeError(f"чат не разрешился: {type(exc).__name__}") from exc
            last_id: int | None = None
            for index, chunk in enumerate(chunks):
                if index:
                    await asyncio.sleep(random.uniform(0.4, 1.1))
                try:
                    message = await client.send_message(target, chunk, link_preview=False)
                    last_id = getattr(message, "id", None)
                except FloodWaitError as exc:
                    seconds = int(getattr(exc, "seconds", 60) or 60)
                    if seconds > 300:
                        raise RuntimeError(f"FloodWait {seconds} секунд") from exc
                    await asyncio.sleep(seconds + 1)
                    message = await client.send_message(
                        target, chunk, link_preview=False
                    )
                    last_id = getattr(message, "id", None)
                except RPCError as exc:
                    raise RuntimeError(
                        f"Telegram отклонил сообщение: {type(exc).__name__}"
                    ) from exc
            return last_id

    async def scan_messages(
        self, account_id: int, chat_id: int, limit: int = 200
    ) -> list[dict]:
        """Свежая история чата для первичного поиска по ключам."""
        runtime = self.runtime(account_id)
        client = runtime.client
        if not runtime.connected or client is None:
            raise RuntimeError("Telegram-аккаунт не подключён")
        async with runtime.send_lock:
            entity = await client.get_entity(int(chat_id))
        result: list[dict] = []
        async for message in client.iter_messages(entity, limit=max(1, limit)):
            text = (getattr(message, "message", None) or "").strip()
            if not text:
                continue
            sender = getattr(message, "sender", None)
            result.append(
                {
                    "msg_id": getattr(message, "id", None),
                    "text": text,
                    "sender_id": getattr(sender, "id", None),
                    "sender_access_hash": getattr(sender, "access_hash", None),
                    "username": getattr(sender, "username", None),
                    "name": " ".join(
                        part
                        for part in (
                            getattr(sender, "first_name", None),
                            getattr(sender, "last_name", None),
                        )
                        if part
                    ).strip(),
                    "bot": bool(getattr(sender, "bot", False)),
                    "sender_type": "channel"
                    if sender is not None and getattr(sender, "broadcast", False)
                    else "user",
                }
            )
        return result


    @staticmethod
    def _user_result(user: Any, fallback_phone: str) -> dict:
        return {
            "exists": True,
            "user_id": getattr(user, "id", None),
            "access_hash": getattr(user, "access_hash", None),
            "username": getattr(user, "username", None),
            "first_name": getattr(user, "first_name", None),
            "last_name": getattr(user, "last_name", None),
            "phone": normalize_phone(getattr(user, "phone", None)) or fallback_phone,
        }

    @classmethod
    def _peer_result(cls, result: Any, phone: str) -> dict | None:
        """Достаёт пользователя из contacts.ResolvedPeer.

        Номер занят, если Telegram вернул пользователя в users или хотя бы
        peer с его id. Раньше проверялся только users, из-за чего реальные
        номера могли уходить в «нет в Telegram».
        """
        users = list(getattr(result, "users", None) or [])
        if users:
            return cls._user_result(users[0], phone)
        peer = getattr(result, "peer", None)
        user_id = getattr(peer, "user_id", None)
        if user_id:
            return {
                "exists": True,
                "user_id": user_id,
                "access_hash": getattr(peer, "access_hash", None),
                "username": None,
                "first_name": None,
                "last_name": None,
                "phone": phone,
            }
        return None

    async def _confirm_phone(self, client: Any, phone: str) -> dict | None:
        """Второе, независимое подтверждение номера через импорт контакта.

        Пустой ответ импорта не доказывает, что номера нет: Telegram так же
        молчит для скрытых приватностью номеров и при лимитах. Поэтому
        «номера нет» подтверждаем только явной ошибкой resolvePhone, а здесь
        возвращаем либо данные пользователя, либо None («не удалось»).
        """
        if ImportContactsRequest is None or InputPhoneContact is None:
            return None
        digits = (phone or "").lstrip("+")
        if not digits:
            return None
        try:
            contact = InputPhoneContact(
                client_id=random.randint(1, 2_000_000_000),
                phone=digits,
                first_name="Contact",
                last_name=str(random.randint(1, 9999)),
            )
            result = await client(ImportContactsRequest([contact]))
        except FloodWaitError as exc:
            seconds = int(getattr(exc, "seconds", 60) or 60)
            log.info("Импорт контакта для проверки номера: FloodWait %s c", seconds)
            return None
        except RPCError as exc:
            log.info("Импорт контакта для проверки номера не удался: %s", exc)
            return None
        except Exception as exc:  # noqa: BLE001
            log.info("Импорт контакта для проверки номера не удался: %s", exc)
            return None

        users = list(getattr(result, "users", None) or [])
        imported = list(getattr(result, "imported", None) or [])
        retry = list(getattr(result, "retry_contacts", None) or [])

        user = users[0] if users else None
        if user is None and imported:
            wanted = getattr(imported[0], "user_id", None)
            user = next(
                (item for item in users if getattr(item, "id", None) == wanted), None
            )
        if user is not None:
            info = self._user_result(user, phone)
            # Убираем за собой: контакт добавлялся только для проверки.
            if DeleteContactsRequest is not None:
                try:
                    await client(DeleteContactsRequest(id=[user]))
                except Exception:  # noqa: BLE001
                    log.debug("Не удалось удалить временный контакт", exc_info=True)
            return info
        if imported:
            # Контакт принят, но полный объект пользователя не пришёл.
            return {
                "exists": True,
                "user_id": getattr(imported[0], "user_id", None),
                "access_hash": None,
                "username": None,
                "first_name": None,
                "last_name": None,
                "phone": phone,
            }
        if retry:
            # Telegram просит повторить позже — это не «номера нет».
            return None
        # Совсем пустой ответ тоже не считаем доказательством отсутствия.
        return None

    async def _resolve_phone(self, client: Any, phone: str) -> dict:
        target = _tg_phone(phone)
        attempts = [target]
        if target.startswith("+"):
            attempts.append(target[1:])
        unoccupied = False
        last_error = ""
        for attempt in attempts:
            try:
                result = await client(ResolvePhoneRequest(phone=attempt))
            except FloodWaitError as exc:
                seconds = int(getattr(exc, "seconds", 60) or 60)
                if seconds > 300:
                    return {"exists": None, "error": f"FloodWait {seconds}"}
                await asyncio.sleep(seconds + 1)
                continue
            except RPCError as exc:
                name = type(exc).__name__
                last_error = f"{name}: {exc}"
                low = last_error.lower()
                if any(
                    token in low
                    for token in ("unoccupied", "notoccupied", "not_occupied")
                ):
                    # Пробуем второй формат (+7... и 7...) и обязательно
                    # подтверждаем импортом контакта — только потом «нет».
                    unoccupied = True
                    continue
                if "phone_number_invalid" in low:
                    continue
                return {"exists": None, "error": name}
            except Exception as exc:  # noqa: BLE001
                last_error = str(exc)
                continue

            found = self._peer_result(result, phone)
            if found is not None:
                return found
            # Пустой ответ resolvePhone ещё не значит «номера нет» —
            # подтверждаем импортом контакта.
            break

        confirmed = await self._confirm_phone(client, target)
        if confirmed is not None:
            return confirmed
        if unoccupied:
            # Telegram прямо сказал «номер не занят» на обоих форматах и
            # импорт не нашёл пользователя.
            return {"exists": False, "error": "PHONE_NOT_OCCUPIED"}
        return {
            "exists": None,
            "error": last_error or "номер не удалось подтвердить",
        }

    async def resolve_username(
        self, username: str, account_id: int | None = None
    ) -> dict | None:
        """Ищет пользователя по @username."""
        name = (username or "").strip().lstrip("@")
        if not name or ResolveUsernameRequest is None:
            return None
        client = self.get_client(account_id) if account_id else None
        if client is None:
            for candidate_id in self.connected_account_ids():
                client = self.get_client(candidate_id)
                if client is not None:
                    break
        if client is None:
            return None
        try:
            result = await client(ResolveUsernameRequest(username=name))
        except Exception as exc:  # noqa: BLE001
            log.info("Не удалось найти @%s: %s", name, exc)
            return None
        users = list(getattr(result, "users", None) or [])
        if not users:
            return None
        return self._user_result(users[0], "")


_read_tasks: set[asyncio.Task] = set()

manager = TelegramManager()
