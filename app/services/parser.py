"""Парсер тематических чатов Telegram.

Схема прогона:

1. Берём ключевые слова задания и ищем их глобальным поиском с аккаунта-парсера.
2. Если по ключу ничего не нашлось (или нашлось мало), просим ИИ дать
   близкую формулировку и повторяем — до `max_rewrites` раз.
3. Каждый найденный чат читаем: описание, число участников, свежие сообщения.
4. ИИ определяет основной язык, тематику и балл пригодности.
5. Сохраняем группы с оценкой; прошедшие порог ждут ручного отбора.

Аккаунт-парсер ничего не отправляет: он ходит по сети, читает и вступает.
Отдельный аккаунт-отправитель работает уже по сохранённым чатам.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, or_, select

from ..db import SessionLocal
from ..models import (
    CHAT_APPROVED,
    CHAT_PENDING,
    CHAT_REJECTED,
    CHAT_SENT,
    PARSE_DONE,
    PARSE_ERROR,
    PARSE_RUNNING,
    PARSE_STOPPED,
    Account,
    ParsedChat,
    ParseJob,
)
from ..utils import utcnow
from . import chat_eval
from .events import log_event
from .telegram import manager

log = logging.getLogger("provod.parser")

SLEEP_BETWEEN_CHATS = 1.4


def parse_keywords(raw: str) -> list[str]:
    """Ключевые слова из строки: запятая, точка с запятой, перевод строки."""
    parts = re.split(r"[,;\n]+", raw or "")
    seen: list[str] = []
    for part in parts:
        value = " ".join(part.split()).strip()[:90]
        if not value:
            continue
        if value.lower() in {item.lower() for item in seen}:
            continue
        seen.append(value)
    return seen[:20]


def parse_negatives(raw: str) -> list[str]:
    return [item.lower() for item in parse_keywords(raw)]


def chat_url(chat: ParsedChat) -> str | None:
    if chat.username:
        return f"https://t.me/{chat.username}"
    return None


def _looks_negative(title: str, about: str | None, negatives: list[str]) -> bool:
    if not negatives:
        return False
    blob = f"{title} {about or ''}".lower()
    return any(word in blob for word in negatives)


def _activity_rejection(
    activity: dict,
    *,
    max_inactive_days: int,
    min_recent_messages: int,
    min_unique_authors: int,
) -> str | None:
    """Проверяемые ограничения выполняются раньше субъективной ИИ-оценки."""
    messages = activity.get("messages") or []
    latest = activity.get("latest_message_at")
    if not messages or not isinstance(latest, datetime):
        return "Не найдены текстовые сообщения людей с доступными датами и авторами"
    latest = latest.replace(tzinfo=timezone.utc) if latest.tzinfo is None else latest.astimezone(timezone.utc)
    if max_inactive_days and latest < datetime.now(timezone.utc) - timedelta(days=max_inactive_days):
        return f"Чат неактивен: последнее сообщение человека {latest:%d.%m.%Y}, старше {max_inactive_days} дн."
    recent = int(activity.get("recent_messages") or 0)
    authors = int(activity.get("unique_authors") or 0)
    if min_recent_messages and recent < min_recent_messages:
        return f"Мало сообщений людей за 7 дней: {recent}, нужно не менее {min_recent_messages}"
    if min_unique_authors and authors < min_unique_authors:
        return f"Мало разных авторов за 7 дней: {authors}, нужно не менее {min_unique_authors}"
    return None


@dataclass
class ParseState:
    running: bool = False
    job_id: int | None = None
    phase: str = ""
    message: str = ""
    found: int = 0
    saved: int = 0
    queries: list[str] = field(default_factory=list)
    started: float = 0.0
    touched: float = 0.0

    def as_dict(self) -> dict:
        now = time.monotonic()
        return {
            "running": self.running,
            "job_id": self.job_id,
            "phase": self.phase,
            "message": self.message,
            "found": self.found,
            "saved": self.saved,
            "queries": list(self.queries),
            "elapsed": int(now - self.started) if self.started else 0,
            # Сколько секунд прошло с последнего шага: по этому числу видно,
            # что прогон жив, даже если фаза не менялась.
            "idle": int(now - self.touched) if self.touched else 0,
        }


def _touch(phase: str | None = None, message: str | None = None) -> None:
    """Отмечает активность прогона для панели."""
    if phase is not None:
        state.phase = phase
    if message is not None:
        state.message = message
    state.touched = time.monotonic()


state = ParseState()
_task: asyncio.Task | None = None


def _validate(job_id: int) -> tuple[bool, str]:
    """Проверки перед запуском. Ничего не запускает и не меняет состояние."""
    with SessionLocal() as db:
        job = db.get(ParseJob, job_id)
        if job is None:
            return False, "Задание не найдено"
        if not parse_keywords(job.keywords):
            return False, "Не заданы ключевые слова"
        if job.account_id is None:
            return False, "Не выбран аккаунт-парсер"
        account = db.get(Account, job.account_id)
        if account is None:
            return False, "Аккаунт-парсер не найден"
        if not manager.is_connected(job.account_id):
            return False, f"Аккаунт #{job.account_id} не подключён"
    return True, ""


def _mark_running(job_id: int) -> None:
    with SessionLocal() as db:
        job = db.get(ParseJob, job_id)
        if job is None:
            return
        job.status = PARSE_RUNNING
        job.started_at = utcnow()
        job.finished_at = None
        job.last_error = None
        job.found_total = 0
        job.saved_total = 0
        job.rewritten_json = ""
        db.commit()


async def start(job_id: int) -> tuple[bool, str]:
    """Ставит прогон в фон. Вызывать только из работающего event loop.

    `asyncio.create_task` требует активного цикла: синхронный маршрут его не
    имеет, задача создавалась и тут же терялась, а `state.running` оставался
    включённым — панель опрашивала статус бесконечно.
    """
    global _task
    if state.running:
        return False, "Парсер уже работает — дождитесь окончания или остановите его"
    ok, message = _validate(job_id)
    if not ok:
        return False, message

    _mark_running(job_id)
    state.running = True
    state.job_id = job_id
    state.phase = "search"
    state.message = "Поиск по ключевым словам"
    state.found = 0
    state.saved = 0
    state.queries = []
    state.started = time.monotonic()
    state.touched = state.started
    _task = asyncio.create_task(_run(job_id))
    _task.add_done_callback(lambda task: _task_finished(task, job_id))
    return True, "Парсер запущен"


def stop() -> None:
    """Останавливает прогон. Безопасно вызывать из синхронного маршрута."""
    global _task
    task = _task
    if task is not None and not task.done():
        loop = task.get_loop()
        try:
            caller_loop = asyncio.get_running_loop()
        except RuntimeError:
            caller_loop = None
        if caller_loop is loop or not loop.is_running():
            task.cancel()
        else:
            # Синхронный маршрут работает в отдельном потоке.
            loop.call_soon_threadsafe(task.cancel)
        state.phase = "stopping"
        state.message = "Останавливаю парсер"


async def _run(job_id: int) -> None:
    try:
        await _parse_job(job_id)
    except asyncio.CancelledError:
        _finish(job_id, PARSE_STOPPED, "остановлен вручную")
        raise
    except Exception as exc:  # noqa: BLE001
        log.exception("Парсер упал на задании #%s", job_id)
        _finish(job_id, PARSE_ERROR, f"{type(exc).__name__}: {exc}")
    else:
        _finish(job_id, PARSE_DONE, None)


def _task_finished(task: asyncio.Task, job_id: int) -> None:
    global _task
    # Отмена до первого шага корутины не попадает в except внутри _run.
    if task.cancelled():
        _finish(job_id, PARSE_STOPPED, "остановлен вручную")
    if _task is task:
        _task = None
        state.running = False
        state.phase = "stopped" if task.cancelled() else "idle"
        if task.cancelled():
            state.message = "Остановлен вручную"


async def shutdown() -> None:
    """Дожидается отмены до отключения Telegram-клиентов."""
    task = _task
    stop()
    if task is not None:
        with suppress(asyncio.CancelledError):
            await task


def _finish(job_id: int, status: str, error: str | None) -> None:
    with SessionLocal() as db:
        job = db.get(ParseJob, job_id)
        if job is None:
            return
        job.status = status
        job.finished_at = utcnow()
        job.found_total = state.found
        job.saved_total = state.saved
        if error:
            job.last_error = error[:400]
        db.commit()


async def _parse_job(job_id: int) -> None:
    with SessionLocal() as db:
        job = db.get(ParseJob, job_id)
        if job is None:
            return
        account_id = job.account_id
        keywords = parse_keywords(job.keywords)
        negatives = parse_negatives(job.negatives)
        target = max(1, job.target_chats)
        min_score = max(0, min(100, job.min_score))
        max_rewrites = max(0, min(10, job.max_rewrites))
        search_limit = max(5, min(100, job.search_limit))
        sample_size = max(5, min(200, job.sample_size))
        max_inactive_days = max(0, min(365, job.max_inactive_days))
        min_recent_messages = max(0, min(200, job.min_recent_messages))
        min_unique_authors = max(0, min(200, job.min_unique_authors))
        exclude_official = bool(job.exclude_official)
        keyword_blob = ", ".join(keywords)

    if account_id is None:
        raise RuntimeError("У задания нет аккаунта-парсера")

    queue: list[str] = list(keywords)
    tried: list[str] = []
    rewrites: list[dict] = []
    seen_ids: set[int] = set()
    saved = 0

    state.found = 0
    state.saved = 0
    state.queries = []
    while saved < target:
        if not queue:
            if len(rewrites) >= max_rewrites or not tried:
                break
            _touch("rewrite", "Добираю чаты по близким запросам")
            try:
                alt = await chat_eval.rephrase_query(keyword_blob, tried)
            except Exception:  # noqa: BLE001
                log.debug("Переформулировка упала", exc_info=True)
                break
            alt = " ".join((alt or "").split())[:90]
            if not alt or alt.casefold() in {item.casefold() for item in tried}:
                break
            rewrites.append({"from": keyword_blob, "to": alt})
            queue.append(alt)
            _save_rewrites(job_id, rewrites)
            log_event("parser", f"ИИ подобрал запрос «{alt}»")

        query = queue.pop(0)
        tried.append(query)
        state.queries = list(tried)
        _touch("search", f"Ищу публичные группы: «{query}»")
        # Ошибки сети/API должны отображаться как ошибка задания, а не
        # как успешный прогон с пустой выдачей и затратами на переформулировки.
        found = await manager.search_chats(account_id, query, limit=search_limit)
        _touch(message=f"По «{query}» найдено чатов: {len(found)}")

        for item in found:
            if saved >= target:
                break
            chat_key = item.get("chat_id")
            if chat_key is None or int(chat_key) in seen_ids:
                continue
            seen_ids.add(int(chat_key))

            title = (item.get("title") or "").strip()

            # Каналы не парсим вовсе: писать в них нельзя. Отсекаем до
            # чтения и оценки, чтобы не тратить на них запросы и токены.
            if (item.get("kind") or "group") == "channel":
                _touch("read", f"Пропускаю канал «{title}»")
                continue

            state.found += 1
            _save_progress(job_id)
            _touch("read", f"Читаю «{title}» · проверено {state.found}")

            about = (item.get("about") or "").strip() or None
            if not about:
                try:
                    meta = await manager.chat_about(
                        account_id, int(item.get("chat_id") or 0), item.get("access_hash")
                    )
                except Exception:  # noqa: BLE001
                    meta = {}
                about = (meta.get("about") or "").strip() or None
                members = int(meta.get("members") or 0) or int(item.get("members") or 0)
            else:
                members = int(item.get("members") or 0)

            if _looks_negative(title, about, negatives):
                _save_chat(job_id, account_id, item, about, members, query, {
                    "ok": False, "lang": None, "topic": None, "score": 0,
                    "reason": "минус-слово в названии или описании",
                }, status=CHAT_REJECTED)
                continue

            activity: dict = {}
            rejection = ""
            if exclude_official and item.get("verified"):
                rejection = "Официальная верифицированная группа исключена настройками"
            else:
                try:
                    activity = await manager.chat_activity(
                        account_id, int(item.get("chat_id") or 0), item.get("access_hash"),
                        limit=sample_size, recent_days=7,
                    )
                except Exception as exc:  # noqa: BLE001
                    rejection = f"Не удалось проверить активность: {type(exc).__name__}: {exc}"[:300]
                    log.info("Не прочитал «%s»: %s", title, rejection)
                else:
                    rejection = _activity_rejection(
                        activity,
                        max_inactive_days=max_inactive_days,
                        min_recent_messages=min_recent_messages,
                        min_unique_authors=min_unique_authors,
                    ) or ""
            item["activity"] = activity
            if rejection:
                _save_chat(
                    job_id, account_id, item, about, members, query,
                    {"ok": False, "lang": None, "topic": None, "score": 0, "reason": rejection},
                    status=CHAT_REJECTED, force_reject=True,
                )
                await asyncio.sleep(SLEEP_BETWEEN_CHATS)
                continue
            messages = activity["messages"]

            _touch("evaluate", f"ИИ оценивает «{title}»")
            try:
                verdict = await chat_eval.evaluate_chat(
                    title=title,
                    about=about,
                    messages=messages,
                    keywords=keyword_blob,
                    min_score=min_score,
                    activity=activity,
                )
            except Exception as exc:  # noqa: BLE001
                log.warning("Оценка «%s» упала: %s", title, exc)
                verdict = {
                    "ok": False, "lang": None, "topic": None, "score": 0,
                    "reason": f"оценка не удалась: {type(exc).__name__}",
                }
            official_rejected = exclude_official and verdict.get("official") is True
            if official_rejected:
                verdict["score"] = 0
                verdict["reason"] = "Официальное сообщество проекта: " + (verdict.get("reason") or "исключено настройками")

            score = int(verdict.get("score") or 0)
            can_write = (item.get("kind") or "group") != "channel" and item.get("can_write", True)
            status = CHAT_PENDING if verdict.get("ok") and score >= min_score and can_write and not official_rejected else CHAT_REJECTED
            effective_status = _save_chat(
                job_id, account_id, item, about, members, query, verdict, status=status,
                force_reject=official_rejected,
            )
            if effective_status == CHAT_PENDING:
                saved += 1
                state.saved = saved
            _save_progress(job_id)

            await asyncio.sleep(SLEEP_BETWEEN_CHATS)

    _save_progress(job_id)


def _save_progress(job_id: int) -> None:
    with SessionLocal() as db:
        job = db.get(ParseJob, job_id)
        if job is not None:
            job.saved_total = state.saved
            job.found_total = state.found
            db.commit()


def _save_rewrites(job_id: int, rewrites: list[dict]) -> None:
    with SessionLocal() as db:
        job = db.get(ParseJob, job_id)
        if job is None:
            return
        job.rewritten_json = json.dumps(rewrites, ensure_ascii=False)
        db.commit()


def _save_chat(
    job_id: int,
    account_id: int,
    item: dict,
    about: str | None,
    members: int,
    keyword: str,
    verdict: dict,
    *,
    status: str,
    force_reject: bool = False,
) -> str | None:
    chat_id = item.get("chat_id")
    title = (item.get("title") or "").strip()[:300]
    if chat_id is None:
        return
    with SessionLocal() as db:
        identity = ParsedChat.chat_id == int(chat_id)
        if int(chat_id) < 0:
            identity = or_(identity, (
                (ParsedChat.chat_id == -int(chat_id))
                & ParsedChat.access_hash.is_(None)
                & ParsedChat.username.is_(None)
            ))
        existing = db.scalar(select(ParsedChat).where(identity))
        row = existing or ParsedChat(chat_id=int(chat_id))
        row.source = "parser"
        row.job_id = job_id
        row.account_id = account_id
        row.access_hash = item.get("access_hash")
        row.title = title
        row.username = (item.get("username") or None)
        row.kind = item.get("kind") or "group"
        row.members = int(members or item.get("members") or 0)
        row.about = (about or "")[:2000] or None
        row.matched_keyword = keyword[:160]
        row.lang = (verdict.get("lang") or None)
        row.topic = (verdict.get("topic") or None)
        row.score = int(verdict.get("score") or 0)
        row.reason = (verdict.get("reason") or "")[:400] or None
        activity = item.get("activity") or {}
        latest = activity.get("latest_message_at")
        if isinstance(latest, datetime):
            latest = latest.replace(tzinfo=timezone.utc) if latest.tzinfo is None else latest.astimezone(timezone.utc)
            row.last_activity_at = latest.replace(tzinfo=None)
        else:
            row.last_activity_at = None
        row.recent_messages = max(0, int(activity.get("recent_messages") or 0))
        row.unique_authors = max(0, int(activity.get("unique_authors") or 0))
        row.can_write = (item.get("kind") or "group") != "channel" and item.get("can_write", True)
        # Повторный поиск сохраняет одобрение оператора
        # и историю уже отправленных сообщений.
        if existing is None or existing.status not in {CHAT_APPROVED, CHAT_SENT}:
            row.status = status
        elif force_reject and existing.status != CHAT_SENT:
            # Фактический провал свежести/читаемости не должен оставлять
            # ранее одобренную группу в очереди автосендера.
            row.status = CHAT_REJECTED
        if existing is None:
            db.add(row)
        db.commit()
        return row.status


def counts() -> dict:
    with SessionLocal() as db:
        rows = db.execute(
            select(ParsedChat.status, func.count(ParsedChat.id)).group_by(
                ParsedChat.status
            )
        ).all()
    base = {"all": 0, CHAT_PENDING: 0, CHAT_APPROVED: 0, CHAT_REJECTED: 0, "sent": 0}
    for status, count in rows:
        base[status] = count
        base["all"] += count
    return base


async def join_chats(chat_ids: list[int], account_id: int) -> tuple[int, int, list[str]]:
    """Вступает в чаты в том же event loop, где работают Telegram-клиенты."""
    ok = 0
    failed = 0
    errors: list[str] = []
    if not chat_ids:
        return 0, 0, ["Не выбрано ни одного чата"]
    for chat_id in chat_ids:
        try:
            await _join_one(chat_id, account_id)
        except Exception as exc:  # noqa: BLE001
            failed += 1
            errors.append(f"#{chat_id}: {type(exc).__name__}: {exc}"[:160])
        else:
            ok += 1
    return ok, failed, errors


async def _join_one(chat_pk: int, account_id: int) -> None:
    with SessionLocal() as db:
        chat = db.get(ParsedChat, chat_pk)
        if chat is None or chat.chat_id is None:
            raise ValueError("чат не найден")
        if chat.source == "import" and not chat.username and chat.account_id != account_id:
            raise ValueError("Для закрытой группы выберите аккаунт импорта")
        if chat.joined and chat.joined_by == account_id:
            return
        chat_id = chat.chat_id
        access_hash = chat.access_hash
        username = chat.username
        source_account = chat.account_id
    if username and source_account != account_id:
        access_hash = await manager.chat_access_hash(account_id, chat_id, username)
    await manager.join_chat(account_id, chat_id, access_hash)
    with SessionLocal() as db:
        chat = db.get(ParsedChat, chat_pk)
        if chat is not None:
            chat.joined = True
            chat.joined_by = account_id
            chat.last_error = None
            db.commit()


def mark(chat_ids: list[int], status: str) -> int:
    if not chat_ids:
        return 0
    with SessionLocal() as db:
        rows = db.query(ParsedChat).filter(ParsedChat.id.in_(chat_ids)).all()
        for row in rows:
            row.status = status
        db.commit()
        return len(rows)


def delete(chat_ids: list[int]) -> int:
    if not chat_ids:
        return 0
    with SessionLocal() as db:
        count = (
            db.query(ParsedChat)
            .filter(ParsedChat.id.in_(chat_ids))
            .delete(synchronize_session=False)
        )
        db.commit()
        return int(count or 0)


def available_for_send(min_score: int, langs: list[str]) -> list[ParsedChat]:
    with SessionLocal() as db:
        stmt = select(ParsedChat).where(
            ParsedChat.status == CHAT_APPROVED,
            ParsedChat.can_write.is_(True),
            or_(ParsedChat.source == "import", ParsedChat.score >= max(0, min(100, int(min_score)))),
        )
        if langs:
            stmt = stmt.where(ParsedChat.lang.in_(langs))
        return list(db.scalars(stmt.order_by(ParsedChat.score.desc())).all())
