"""Автосендер по найденным чатам.

Работает по отобранным чатам (статус «одобрен»), шлёт один шаблон с
настраиваемым интервалом, держит дневной лимит и подбирает язык текста:

1. есть ручной перевод шаблона на язык чата — берём его;
2. нет — ИИ переводит базовый текст и перевод кэшируется, чтобы не платить
   за один и тот же язык дважды;
3. ИИ недоступен и перевода нет — чат пропускается, а не получает чужой язык.

Вступать в чат автосендер может сам (`auto_join`), но только с аккаунта-
отправителя: парсер остаётся читающим.
"""

from __future__ import annotations

import asyncio
import logging
import random
from dataclasses import dataclass, field
from datetime import timedelta

from sqlalchemy import func, or_, select

from ..db import SessionLocal
from ..models import (
    CHAT_APPROVED,
    CHAT_SENT,
    GROUP_ACTIVE,
    GROUP_DONE,
    GROUP_PAUSED,
    GROUP_SEND_FAILED,
    GROUP_SEND_SENT,
    Account,
    GroupOutreach,
    GroupSendLog,
    ParsedChat,
    Template,
    TemplateVersion,
)
from ..utils import from_local, now_local, render_template, utcnow
from . import chat_eval
from .events import log_event
from .store import get_bool
from .telegram import manager

log = logging.getLogger("provod.groupsender")

TICK_SECONDS = 5
FAILED_RETRY_SECONDS = 15 * 60
_JOIN_ERRORS = ("channelprivate", "notparticipant", "havenorights")


@dataclass
class SendState:
    running: bool = False
    outreach_id: int | None = None
    sent: int = 0
    skipped: int = 0
    failed: int = 0
    message: str = ""
    last_chat: str = ""

    def as_dict(self) -> dict:
        return {
            "running": self.running,
            "outreach_id": self.outreach_id,
            "sent": self.sent,
            "skipped": self.skipped,
            "failed": self.failed,
            "message": self.message,
            "last_chat": self.last_chat,
        }


state = SendState()


def _start_of_today_utc():
    local = now_local().replace(hour=0, minute=0, second=0, microsecond=0)
    return from_local(local)


def parse_langs(raw: str) -> list[str]:
    items = [item.strip().lower() for item in (raw or "").replace(";", ",").split(",")]
    return [item for item in items if item][:20]


def sent_today(outreach_id: int) -> int:
    with SessionLocal() as db:
        return (
            db.scalar(
                select(func.count(GroupSendLog.id)).where(
                    GroupSendLog.outreach_id == outreach_id,
                    GroupSendLog.status == GROUP_SEND_SENT,
                    GroupSendLog.created_at >= _start_of_today_utc(),
                )
            )
            or 0
        )


def pending_chats(
    outreach: GroupOutreach, *, include_deferred: bool = False
) -> list[ParsedChat]:
    """Чаты без успешной отправки; недавние ошибки ждут отдельного повтора."""
    langs = parse_langs(outreach.langs)
    with SessionLocal() as db:
        stmt = (
            select(ParsedChat)
            .where(
                ParsedChat.status == CHAT_APPROVED,
                ParsedChat.can_write.is_(True),
                or_(
                    ParsedChat.source == "import",
                    ParsedChat.score >= max(0, min(100, int(outreach.min_score))),
                ),
            )
            .order_by(ParsedChat.score.desc(), ParsedChat.id)
        )
        if langs:
            stmt = stmt.where(ParsedChat.lang.in_(langs))
        candidates = list(db.scalars(stmt).all())

        already = set(
            db.scalars(
                select(GroupSendLog.chat_pk).where(
                    GroupSendLog.outreach_id == outreach.id,
                    GroupSendLog.status == GROUP_SEND_SENT,
                )
            ).all()
        )
        deferred = set()
        if not include_deferred:
            cutoff = utcnow() - timedelta(seconds=FAILED_RETRY_SECONDS)
            deferred = set(
                db.scalars(
                    select(GroupSendLog.chat_pk).where(
                        GroupSendLog.outreach_id == outreach.id,
                        GroupSendLog.status == GROUP_SEND_FAILED,
                        GroupSendLog.created_at >= cutoff,
                    )
                ).all()
            )
    return [
        chat for chat in candidates if chat.id not in already and chat.id not in deferred
    ]


def body_for_lang(template: Template, lang: str | None, allow_ai: bool) -> tuple[str, str]:
    """Текст шаблона на нужном языке и пометка источника: manual / auto / base.

    Возвращает (текст, источник). Пустой текст — перевода нет и получить
    его нечем; такой чат лучше пропустить, чем отправить не на том языке.
    """
    code = (lang or "").strip().lower()
    if not code:
        return template.body, "base"

    # Ручная или закэшированная версия важнее догадок о базовом тексте.
    with SessionLocal() as db:
        version = db.scalar(
            select(TemplateVersion).where(
                TemplateVersion.template_id == template.id,
                TemplateVersion.lang == code,
            )
        )
        if version is not None and (version.body or "").strip():
            return version.body, version.source or "manual"

    # Базовый текст уже на этом языке — переводить нечего.
    if chat_eval.guess_language([template.body or ""]) == code:
        return template.body, "base"

    if not allow_ai:
        return "", "missing"

    translated, error = asyncio.run(chat_eval.translate_template(template.body, code))
    if not translated:
        log.info("Перевод шаблона на «%s» не удался: %s", code, error)
        return "", "missing"

    with SessionLocal() as db:
        existing = db.scalar(
            select(TemplateVersion).where(
                TemplateVersion.template_id == template.id,
                TemplateVersion.lang == code,
            )
        )
        if existing is None:
            db.add(
                TemplateVersion(
                    template_id=template.id,
                    lang=code,
                    body=translated,
                    source="auto",
                )
            )
        else:
            # Ручную версию авто-перевод не перезаписывает.
            if existing.source != "manual":
                existing.body = translated
        db.commit()
    return translated, "auto"


def _pause(outreach: GroupOutreach) -> float:
    low = max(0, int(outreach.interval_min or 0))
    high = max(low, int(outreach.interval_max or low))
    if high <= 0:
        return 0.0
    return random.uniform(float(low), float(high))


async def run_loop() -> None:
    """Вечный цикл автосендера: один чат за тик, пауза между отправками."""
    log.info("Автосендер по группам запущен")
    while True:
        try:
            await tick()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("Ошибка автосендера по группам")
        await asyncio.sleep(TICK_SECONDS)


_next_at: dict[int, float] = {}


async def tick() -> None:
    with SessionLocal() as db:
        active = list(
            db.scalars(
                select(GroupOutreach).where(GroupOutreach.status == GROUP_ACTIVE)
            ).all()
        )
    if not active:
        return

    for outreach in active:
        key = outreach.id
        now = asyncio.get_event_loop().time()
        if _next_at.get(key, 0) > now:
            continue
        try:
            sent_any = await _process_one(outreach)
        except Exception as exc:  # noqa: BLE001
            log.exception("Рассылка #%s упала", outreach.id)
            _note_error(outreach.id, f"{type(exc).__name__}: {exc}")
            sent_any = False
        if sent_any:
            _next_at[key] = now + _pause(outreach)


def _can_send(outreach_id: int) -> bool:
    """Проверяет актуальные переключатели после длительной подготовки."""
    if not get_bool("autosend_enabled", True):
        state.message = "Общий стоп отправки активен"
        return False
    with SessionLocal() as db:
        status = db.scalar(
            select(GroupOutreach.status).where(GroupOutreach.id == outreach_id)
        )
    if status != GROUP_ACTIVE:
        state.message = "Рассылка остановлена или удалена"
        return False
    return True


async def _process_one(outreach: GroupOutreach) -> bool:
    try:
        return await _process_outreach(outreach)
    finally:
        state.running = False


async def _process_outreach(outreach: GroupOutreach) -> bool:
    if not _can_send(outreach.id):
        return False
    account_id = outreach.account_id
    if account_id is None:
        _pause_outreach(outreach.id, "не выбран аккаунт-отправитель")
        return False
    if not manager.is_connected(account_id):
        state.message = f"Аккаунт #{account_id} не подключён"
        return False

    limit = max(0, int(outreach.daily_limit or 0))
    if limit and sent_today(outreach.id) >= limit:
        state.message = "Дневной лимит исчерпан"
        return False

    with SessionLocal() as db:
        template = db.get(Template, outreach.template_id) if outreach.template_id else None
        chats = pending_chats(outreach)
        if template is None:
            _pause_outreach(outreach.id, "шаблон удалён")
            return False
        if not chats:
            # Очередь с отложенными чатами остаётся активной, в том числе
            # после перезапуска: время ошибки хранится в GroupSendLog.
            if pending_chats(outreach, include_deferred=True):
                state.message = "Ожидаю повтор проблемного чата"
                return False
            _finish(outreach.id)
            return False
        chat = chats[0]
        template_id = template.id
        template_body = template.body

    # Текст под язык чата.
    body, source = await asyncio.to_thread(
        body_for_lang, template, chat.lang, bool(outreach.translate_fallback)
    )
    # Кампанию могли поставить на паузу или удалить во время перевода.
    # Проверяем до журналирования и до вступления аккаунта в чат.
    if not _can_send(outreach.id):
        return False
    if not body.strip():
        _log_send(outreach.id, chat, account_id, GROUP_SEND_FAILED,
                  "", chat.lang, f"нет перевода на «{chat.lang or '?'}»")
        with SessionLocal() as db:
            row = db.get(ParsedChat, chat.id)
            if row is not None:
                row.last_error = "нет перевода"
            db.commit()
        state.skipped += 1
        return False

    text = render_template(body, name=chat.title, phone=None, note=None)

    access_hash = chat.access_hash
    if chat.source == "import" and not chat.username and chat.account_id != account_id:
        message = "Закрытая группа импортирована другим аккаунтом; выберите аккаунт импорта"
        _log_send(outreach.id, chat, account_id, GROUP_SEND_FAILED, text, chat.lang, message)
        _bump_chat_error(chat.id, message)
        state.failed += 1
        return False
    if chat.username and chat.account_id != account_id:
        try:
            access_hash = await manager.chat_access_hash(
                account_id, int(chat.chat_id or 0), chat.username
            )
        except Exception as exc:  # noqa: BLE001
            if not _can_send(outreach.id):
                return False
            message = f"поиск чата для отправителя: {type(exc).__name__}: {exc}"[:300]
            _log_send(outreach.id, chat, account_id, GROUP_SEND_FAILED,
                      text, chat.lang, message)
            _bump_chat_error(chat.id, message)
            state.failed += 1
            return False
        if not _can_send(outreach.id):
            return False

    # Вступление, если аккаунт-отправитель ещё не в чате.
    if outreach.auto_join and (not chat.joined or chat.joined_by != account_id):
        try:
            await manager.join_chat(account_id, int(chat.chat_id or 0), access_hash)
        except Exception as exc:  # noqa: BLE001
            if not _can_send(outreach.id):
                return False
            message = f"{type(exc).__name__}: {exc}"[:200]
            _log_send(outreach.id, chat, account_id, GROUP_SEND_FAILED,
                      text, chat.lang, f"вступление: {message}")
            _bump_chat_error(chat.id, f"вступление: {message}")
            state.failed += 1
            return False
        with SessionLocal() as db:
            row = db.get(ParsedChat, chat.id)
            if row is not None:
                row.joined = True
                row.joined_by = account_id
                db.commit()

    # Вступление тоже выполнялось асинхронно: detached outreach мог устареть.
    if not _can_send(outreach.id):
        return False
    state.running = True
    state.outreach_id = outreach.id
    state.last_chat = chat.title
    state.message = f"Отправляю в «{chat.title}» ({chat.lang or '—'}, {source})"

    try:
        await manager.send_chat_text(
            account_id, int(chat.chat_id or 0), access_hash, text
        )
    except Exception as exc:  # noqa: BLE001
        message = f"{type(exc).__name__}: {exc}"[:300]
        _log_send(outreach.id, chat, account_id, GROUP_SEND_FAILED,
                  text, chat.lang, message)
        _bump_chat_error(chat.id, message)
        state.failed += 1
        with SessionLocal() as db:
            row = db.get(GroupOutreach, outreach.id)
            if row is not None:
                row.failed_total = (row.failed_total or 0) + 1
                row.last_error = message
                db.commit()
        log_event("groupsend", f"«{chat.title}»: {message}")
        return False

    _log_send(
        outreach.id, chat, account_id, GROUP_SEND_SENT, text, chat.lang, None,
        ai_context=template.ai_context,
    )
    with SessionLocal() as db:
        row = db.get(ParsedChat, chat.id)
        if row is not None:
            row.status = CHAT_SENT
            row.sent_at = utcnow()
            row.send_count = (row.send_count or 0) + 1
            row.last_error = None
        job = db.get(GroupOutreach, outreach.id)
        if job is not None:
            job.sent_total = (job.sent_total or 0) + 1
            job.last_run_at = utcnow()
            job.last_error = None
        db.commit()
    state.sent += 1
    state.message = f"Отправлено в «{chat.title}»"
    log_event("groupsend", f"Отправлено в «{chat.title}» ({chat.lang or '—'}, {source})")
    return True


def _log_send(
    outreach_id: int,
    chat: ParsedChat,
    account_id: int | None,
    status: str,
    body: str,
    lang: str | None,
    error: str | None,
    *,
    ai_context: str | None = None,
) -> None:
    with SessionLocal() as db:
        db.add(
            GroupSendLog(
                outreach_id=outreach_id,
                chat_pk=chat.id,
                chat_title=chat.title[:300],
                account_id=account_id,
                lang=lang,
                body=(body or "")[:4000],
                ai_context=(ai_context or "")[:4000] or None,
                status=status,
                error=(error or "")[:400] or None,
            )
        )
        db.commit()


def _bump_chat_error(chat_pk: int, error: str) -> None:
    with SessionLocal() as db:
        row = db.get(ParsedChat, chat_pk)
        if row is not None:
            row.last_error = error[:400]
            db.commit()


def _note_error(outreach_id: int, error: str) -> None:
    with SessionLocal() as db:
        row = db.get(GroupOutreach, outreach_id)
        if row is not None:
            row.last_error = error[:400]
            db.commit()


def _pause_outreach(outreach_id: int, reason: str) -> None:
    with SessionLocal() as db:
        row = db.get(GroupOutreach, outreach_id)
        if row is not None:
            row.status = GROUP_PAUSED
            row.last_error = reason[:400]
            db.commit()
    state.message = reason


def _finish(outreach_id: int) -> None:
    with SessionLocal() as db:
        row = db.get(GroupOutreach, outreach_id)
        if row is not None:
            row.status = GROUP_DONE
            row.last_run_at = utcnow()
            db.commit()
    state.message = "Все подходящие чаты обработаны"


def _target_langs(outreach: GroupOutreach) -> list[str]:
    return parse_langs(outreach.langs)


def languages_in_play() -> dict[str, int]:
    """Сколько одобренных чатов на каждом языке — для панели."""
    with SessionLocal() as db:
        rows = db.execute(
            select(ParsedChat.lang, func.count(ParsedChat.id))
            .where(ParsedChat.status == CHAT_APPROVED)
            .group_by(ParsedChat.lang)
        ).all()
    return {(lang or "—"): count for lang, count in rows}


def accounts(only_connected: bool = True) -> list[Account]:
    with SessionLocal() as db:
        rows = list(db.scalars(select(Account).order_by(Account.id)).all())
    if only_connected:
        return [row for row in rows if manager.is_connected(row.id)]
    return rows
