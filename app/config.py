from __future__ import annotations

import os
import secrets
import tempfile
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parent.parent
_SECRET_PLACEHOLDERS = {"", "change-me-please", "change-me-too"}


def _persistent_session_secret(data_path: Path) -> str:
    """Publish a complete private key once, including simultaneous starts."""
    data_path.mkdir(parents=True, exist_ok=True)
    path = data_path / "session_secret.key"
    if not path.exists():
        fd, temporary_name = tempfile.mkstemp(prefix=".session-secret-", dir=data_path)
        temporary = Path(temporary_name)
        try:
            with os.fdopen(fd, "w", encoding="ascii") as handle:
                handle.write(secrets.token_urlsafe(64))
                handle.flush()
                os.fsync(handle.fileno())
            try:
                # A hard link creates the destination only if it is absent.
                # Unlike open('x'), it never exposes a partly written key.
                os.link(temporary, path)
            except FileExistsError:
                pass
        finally:
            temporary.unlink(missing_ok=True)
    if os.name != "nt":
        path.chmod(0o600)
    value = path.read_text(encoding="ascii").strip()
    if len(value) < 32 or value in _SECRET_PLACEHOLDERS:
        raise ValueError(f"Некорректный ключ сессии в {path}")
    return value


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(BASE_DIR / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "Provod"
    host: str = "127.0.0.1"
    port: int = 8002

    # Панель
    panel_password: str = "admin"
    secret_key: str = "change-me-please"
    cookie_secure: bool = False

    # Хранилище
    data_dir: str = str(BASE_DIR / "data")
    database_url: str = ""
    sessions_dir: str = ""

    # Время
    timezone: str = "Europe/Moscow"
    default_region: str = "RU"

    # Админ-бот (aiogram): уведомления и управление.
    telegram_bot_token: str = ""
    telegram_admin_ids: str = ""
    telegram_log_bot_token: str = ""
    telegram_log_chat_ids: str = ""
    public_base_url: str = ""
    notify_each_send: bool = False
    digest_time: str = "21:00"

    # Юзерботы (Telethon). api_id/api_hash можно задать здесь как значения
    # по умолчанию или в карточке каждого аккаунта в панели.
    tg_api_id: int = 0
    tg_api_hash: str = ""
    tg_device_model: str = "Samsung Galaxy S23"
    tg_system_version: str = "Android 14"
    tg_app_version: str = "10.14.5"
    tg_lang_code: str = "en"
    # Присутствие «в сети» и симуляция прочтения входящих.
    tg_presence_interval: int = 60
    # Входящее отмечается прочитанным сразу (до ответа ИИ), но с небольшой
    # человеческой паузой. Долгая пауза здесь раньше приводила к тому, что
    # сообщение отвечалось раньше, чем становилось прочитанным.
    tg_read_delay_min: float = 1.0
    tg_read_delay_max: float = 4.0
    tg_online_default: bool = True
    tg_read_default: bool = True
    # Автоочистка нового аккаунта: какие категории удалять по умолчанию.
    tg_cleanup_flags: str = "chats,groups,contacts,photos,username,bio,saved"
    # Массовый импорт сессий.
    tg_import_max_files: int = 100
    tg_import_max_mb: int = 200
    # Профили: отправлять фото в ИИ для оценки гармонии (vision).
    tg_profile_vision: bool = True
    tg_profile_photo_max: int = 10
    tg_story_privacy: str = "contacts"

    # Поведение рассылки
    stop_words: str = "стоп,stop,отпишите,отписаться,не пишите,удалите меня"

    # ИИ-диалог. Любой OpenAI-совместимый endpoint (OpenAI, DeepSeek,
    # OpenRouter, локальный vLLM): достаточно поменять AI_BASE_URL и AI_MODEL.
    ai_enabled: bool = True
    ai_api_key: str = ""
    ai_base_url: str = "https://api.openai.com/v1"
    ai_model: str = "gpt-4o-mini"
    ai_model_cheap: str = "gpt-4o-mini"
    ai_timeout: float = 45.0
    ai_max_site_chars: int = 12000
    ai_max_history: int = 24
    ai_site_attempts: int = 2
    ai_temperature: float = 0.85
    ai_buyer_name: str = "Alex"
    ai_buyer_city: str = ""
    ai_min_delay: float = 2.5
    ai_max_delay: float = 14.0
    ai_read_delay_min: float = 4.0
    ai_read_delay_max: float = 12.0
    ai_reply_delay_min: float = 10.0
    ai_reply_delay_max: float = 28.0
    ai_no_crypto_reply: str = "вообще никак"
    ai_batch_delay: float = 5.0
    ai_auto_ack_nudges: int = 3
    ai_wallet_attempts: int = 2
    ai_resume_hours: int = 48
    # Окно, в котором одинаковый/почти одинаковый ответ считается дублем.
    ai_duplicate_window: float = 120.0

    # TronGrid (баланс TRC20). Ключ не обязателен, но сильно снижает 429.
    trongrid_api_key: str = ""
    wallet_retries: int = 2
    wallet_retry_base: float = 1.2

    # Cloudflare Tunnel / reverse proxy
    trust_proxy: bool = True

    @property
    def session_secret_key(self) -> str:
        if self.secret_key.strip() not in _SECRET_PLACEHOLDERS:
            return self.secret_key
        return _persistent_session_secret(self.data_path)

    @property
    def admin_ids(self) -> list[int]:
        result: list[int] = []
        for chunk in self.telegram_admin_ids.replace(";", ",").split(","):
            chunk = chunk.strip().lstrip("+")
            if chunk.lstrip("-").isdigit():
                result.append(int(chunk))
        return result

    @property
    def log_chat_ids(self) -> list[int]:
        result: list[int] = []
        for chunk in self.telegram_log_chat_ids.replace(";", ",").split(","):
            chunk = chunk.strip().lstrip("+")
            if chunk.lstrip("-").isdigit():
                result.append(int(chunk))
        return result

    @property
    def data_path(self) -> Path:
        path = Path(self.data_dir)
        return path if path.is_absolute() else BASE_DIR / path

    @property
    def db_url(self) -> str:
        if self.database_url:
            return self.database_url
        return f"sqlite:///{(self.data_path / 'provod.db').as_posix()}"

    @property
    def sessions_path(self) -> Path:
        if self.sessions_dir:
            path = Path(self.sessions_dir)
            return path if path.is_absolute() else BASE_DIR / path
        return self.data_path / "telegram_sessions"

    @property
    def photos_path(self) -> Path:
        return self.data_path / "profile_photos"

    @property
    def imports_path(self) -> Path:
        return self.data_path / "imports"

    @property
    def cleanup_flag_list(self) -> list[str]:
        return [w.strip().lower() for w in self.tg_cleanup_flags.split(",") if w.strip()]

    @property
    def stop_word_list(self) -> list[str]:
        return [w.strip().lower() for w in self.stop_words.split(",") if w.strip()]


settings = Settings()


def ensure_dirs() -> None:
    settings.data_path.mkdir(parents=True, exist_ok=True)
    settings.sessions_path.mkdir(parents=True, exist_ok=True)
    settings.photos_path.mkdir(parents=True, exist_ok=True)
    settings.imports_path.mkdir(parents=True, exist_ok=True)
