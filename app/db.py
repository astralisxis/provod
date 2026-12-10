from __future__ import annotations

import logging

from sqlalchemy import create_engine, event
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from .config import ensure_dirs, settings

log = logging.getLogger("provod.db")


class Base(DeclarativeBase):
    pass


def _make_engine():
    ensure_dirs()
    url = settings.db_url
    kwargs: dict = {"future": True, "pool_pre_ping": True}
    if url.startswith("sqlite"):
        kwargs["connect_args"] = {"check_same_thread": False, "timeout": 30}
    engine = create_engine(url, **kwargs)
    if url.startswith("sqlite"):

        @event.listens_for(engine, "connect")
        def _set_pragma(dbapi_connection, _record):  # noqa: ANN001
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA synchronous=NORMAL")
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

    return engine


engine = _make_engine()
SessionLocal = sessionmaker(
    bind=engine, autoflush=False, expire_on_commit=False, future=True
)


def _add_columns(
    tables: set[str], table: str, columns_map: dict[str, str]
) -> None:
    """Идемпотентно добавляет недостающие колонки в существующую таблицу."""
    from sqlalchemy import inspect, text
    from sqlalchemy.exc import OperationalError

    if table not in tables:
        return
    inspector = inspect(engine)
    existing = {column["name"] for column in inspector.get_columns(table)}
    for name, ddl in columns_map.items():
        if name in existing:
            continue
        try:
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}"))
            log.info("Добавлена колонка %s.%s", table, name)
        except OperationalError as exc:
            if "duplicate column" not in str(exc).lower():
                raise


def _retire_lead_checks(tables: set[str]) -> None:
    """Один раз приводит старую базу к модели без сверки номеров.

    В прошлой версии лид получал статус on_tg / not_on_tg после прозвона
    номеров через Telegram. Сверки больше нет, поэтому старые статусы
    сводятся к рабочим: проверенные — обычные, неподтверждённые — новые,
    а поля проверки вычищаются, чтобы не выглядели живыми.
    """
    from sqlalchemy import text

    if not settings.db_url.startswith("sqlite"):
        return
    if "leads" not in tables or "settings" not in tables:
        return
    marker = "migration_drop_phone_checks"
    with engine.begin() as conn:
        done = conn.execute(
            text("SELECT value FROM settings WHERE key=:key"), {"key": marker}
        ).scalar()
        if done:
            return
        columns = {
            row[1]
            for row in conn.execute(text("PRAGMA table_info(leads)")).all()
        }
        if "tg_status" in columns:
            conn.execute(
                text(
                    "UPDATE leads SET status='new', tg_error=NULL "
                    "WHERE status IN ('not_on_tg', 'unconfirmed')"
                )
            )
            conn.execute(
                text("UPDATE leads SET status='new' WHERE status='on_tg'")
            )
        conn.execute(
            text("INSERT OR IGNORE INTO settings (key, value) VALUES (:key, '1')"),
            {"key": marker},
        )


def _migrate_schema() -> None:
    """Небольшие миграции существующей базы без отдельного фреймворка."""
    from sqlalchemy import inspect, text

    inspector = inspect(engine)
    tables = set(inspector.get_table_names())

    _add_columns(
        tables,
        "accounts",
        {
            "api_id": "INTEGER",
            "api_hash": "VARCHAR(64)",
            "online_enabled": "BOOLEAN NOT NULL DEFAULT 1",
            "read_enabled": "BOOLEAN NOT NULL DEFAULT 1",
            "cleanup_flags": "TEXT",
            "cleanup_status": "VARCHAR(24)",
            "cleanup_report": "TEXT",
            "cleanup_at": "DATETIME",
            "profile_pack_id": "INTEGER",
            "profile_applied_at": "DATETIME",
            "session_format": "VARCHAR(16) NOT NULL DEFAULT 'code'",
            "imported_at": "DATETIME",
        },
    )
    _add_columns(
        tables,
        "leads",
        {
            "tg_user_id": "BIGINT",
            "tg_access_hash": "BIGINT",
            "tg_access_account_id": "INTEGER",
            "tg_username": "VARCHAR(120)",
        },
    )
    _add_columns(
        tables,
        "outbound_messages",
        {
            "tg_message_id": "BIGINT",
            "template_id": "INTEGER",
            "ai_context": "TEXT",
        },
    )
    _add_columns(
        tables,
        "templates",
        {"ai_context": "TEXT"},
    )
    _add_columns(
        tables,
        "group_send_log",
        {"ai_context": "TEXT"},
    )
    _add_columns(
        tables,
        "dialog_states",
        {
            "dialog_mode": "VARCHAR(20) NOT NULL DEFAULT 'buyer'",
            "group_outreach_id": "INTEGER",
            "group_chat_id": "BIGINT",
            "group_title": "VARCHAR(300)",
            "ai_messages": "INTEGER NOT NULL DEFAULT 0",
            "wallet_attempts": "INTEGER NOT NULL DEFAULT 0",
            "ack_nudges": "INTEGER NOT NULL DEFAULT 0",
            "wallet_network": "VARCHAR(32)",
            "wallet_address": "VARCHAR(200)",
            "wallet_amount": "VARCHAR(64)",
            "wallet_ok": "BOOLEAN",
            "wallet_balance": "VARCHAR(200)",
            "last_ai_at": "DATETIME",
            "template_id": "INTEGER",
            "template_body": "TEXT",
            "template_ai_context": "TEXT",
            "template_lang": "VARCHAR(16)",
        },
    )
    _add_columns(
        tables,
        "profile_packs",
        {
            "language": "VARCHAR(8) NOT NULL DEFAULT 'en'",
        },
    )
    _add_columns(
        tables,
        "profile_photos",
        {
            "kind": "VARCHAR(16) NOT NULL DEFAULT 'profile'",
        },
    )

    _add_columns(
        tables,
        "parse_jobs",
        {
            "max_inactive_days": "INTEGER NOT NULL DEFAULT 7",
            "min_recent_messages": "INTEGER NOT NULL DEFAULT 5",
            "min_unique_authors": "INTEGER NOT NULL DEFAULT 3",
            "exclude_official": "BOOLEAN NOT NULL DEFAULT 1",
        },
    )
    _add_columns(
        tables,
        "parsed_chats",
        {
            "source": "VARCHAR(16) NOT NULL DEFAULT 'parser'",
            "last_activity_at": "DATETIME",
            "recent_messages": "INTEGER NOT NULL DEFAULT 0",
            "unique_authors": "INTEGER NOT NULL DEFAULT 0",
        },
    )

    _retire_lead_checks(tables)

    if "enrollments" not in tables:
        return
    _add_columns(
        tables,
        "enrollments",
        {"account_ids_json": "TEXT"},
    )
    columns = {column["name"] for column in inspector.get_columns("enrollments")}
    if "account_id" in columns:
        return

    with engine.begin() as conn:
        conn.execute(text("ALTER TABLE enrollments ADD COLUMN account_id INTEGER"))
        conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS ix_enrollments_account_id "
                "ON enrollments (account_id)"
            )
        )
        conn.execute(
            text(
                "UPDATE enrollments SET status='stopped', next_run_at=NULL, "
                "stopped_reason='старая очередь остановлена после обновления' "
                "WHERE status IN ('pending', 'sending')"
            )
        )
        conn.execute(text("UPDATE campaigns SET status='draft'"))


def init_db() -> None:
    from . import models  # noqa: F401

    Base.metadata.create_all(engine)
    _migrate_schema()


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
