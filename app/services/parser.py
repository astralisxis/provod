"""Парсер тематических чатов Telegram.

Схема прогона:

1. Берём ключевые слова задания и ищем их глобальным поиском с аккаунта-парсера.
2. Если по ключу ничего не нашлось (или нашлось мало), просим ИИ дать
   близкую формулировку и повторяем — до `max_rewrites` раз.
3. Каждый найденный чат читаем: описание, число участников, свежие сообщения.
4. ИИ определяет основной язык, тематику и балл пригодности.
5. В базу пишем только то, что прошло порог и куда технически можно писать.

Аккаунт-парсер ничего не отправляет: он ходит по сети, читает и вступает.
Отдельный аккаунт-отправитель работает уже по сохранённым чатам.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass, field

from sqlalchemy import func, select

from ..db import SessionLocal
from ..models import (
    CHAT_APPROVED,
    CHAT_PENDING,
    CHAT_REJECTED,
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
_JOIN_HINTS = ("channelprivate", "notparticipant", "havenorights")


def parse_keywords(raw: str) -> list[str]:
    """Ключевые слова из строки: запятая, точка с запятой, перевод строки."""
    parts = re.split(r"[,;\n]+", raw or "")
    seen: list[str] = []
    for part in parts:
        value = " ".join(part.split()).strip()
        if not value:
            continue
        if value.lower() in {item.lower() for item in seen}:
            continue
        seen.append(value[:90])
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
    return True, "Парсер запущен"


def stop() -> None:
    """Останавливает прогон. Безопасно вызывать из синхронного маршрута."""
    global _task
    task = _task
    _task = None
    if task is not None and not task.done():
        loop = task.get_loop()
        if loop.is_running():
            # Синхронный маршрут выполняется в отдельном потоке: отмену
            # задачи нужно передать в цикл событий, а не трогать её напрямую.
            loop.call_soon_threadsafe(task.cancel)
        else:
            task.cancel()
    state.running = False
    state.phase = "stopped"
    state.message = "Остановлен вручную"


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
    finally:
        state.running = False
        if state.job_id == job_id:
            state.phase = "idle"


def _finish(job_id: int, status: str, error: str | None) -> None:
    with SessionLocal() as db:
        job = db.get(ParseJob, job_id)
        if job is None:
            return
        job.status = status
        job.finished_at = utcnow()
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
        keyword_blob = ", ".join(keywords)

    if account_id is None:
        raise RuntimeError("У задания нет аккаунта-парсера")

    queue: list[str] = list(keywords)
    tried: list[str] = []
    rewrites: list[dict] = []
    seen_ids: set[int] = set()
    saved = 0

    while queue and saved < target:
        query = queue.pop(0)
        tried.append(query)
        state.queries = list(tried)
        _touch("search", f"Ищу «{query}»")

        try:
            found = await manager.search_chats(account_id, query, limit=search_limit)
        except Exception as exc:  # noqa: BLE001
            log.warning("Поиск «%s» не удался: %s", query, exc)
            found = []
        _touch(message=f"По «{query}» найдено чатов: {len(found)}")

        if not found and max_rewrites > len(rewrites):
            _touch("rewrite", f"По «{query}» пусто — ИИ подбирает близкий запрос")
            try:
                alt = await chat_eval.rephrase_query(
                    keyword_blob, tried, notes=f"пусто по «{query}»"
                )
            except Exception:  # noqa: BLE001
                log.debug("Переформулировка упала", exc_info=True)
                alt = None
            if alt:
                rewrites.append({"from": query, "to": alt})
                queue.append(alt)
                _save_rewrites(job_id, rewrites)
                log_event("parser", f"ИИ переформулировал «{query}» → «{alt}»")
            continue

        for item in found:
            if saved >= target:
                break
            chat_key = item.get("chat_id")
            if chat_key is not None:
                if int(chat_key) in seen_ids:
                    continue
                seen_ids.add(int(chat_key))
            state.found += 1

            title = (item.get("title") or "").strip()

            # Каналы не парсим вовсе: писать в них нельзя. Отсекаем до
            # чтения и оценки, чтобы не тратить на них запросы и токены.
            if (item.get("kind") or "group") == "channel":
                _touch("read", f"Пропускаю канал «{title}»")
                continue

            _touch("read", f"Читаю «{title}» ({state.found} из {len(found)} в этой выдаче)")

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

            messages: list[str] = []
            read_error = ""
            try:
                messages = await manager.chat_messages(
                    account_id, int(item.get("chat_id") or 0), item.get("access_hash"),
                    limit=sample_size,
                )
            except Exception as exc:  # noqa: BLE001
                read_error = f"{type(exc).__name__}: {exc}"[:200]
                log.info("Не прочитал «%s»: %s", title, read_error)

            _touch("evaluate", f"ИИ оценивает «{title}»")
            try:
                verdict = await chat_eval.evaluate_chat(
                    title=title,
                    about=about,
                    messages=messages,
                    keywords=keyword_blob,
                    min_score=min_score,
                )
            except Exception as exc:  # noqa: BLE001
                log.warning("Оценка «%s» упала: %s", title, exc)
                verdict = {
                    "ok": False, "lang": None, "topic": None, "score": 0,
                    "reason": f"оценка не удалась: {type(exc).__name__}",
                }
            if read_error and not messages:
                verdict["reason"] = (verdict.get("reason") or "") + f" · чтение: {read_error}"

            score = int(verdict.get("score") or 0)
            can_write = (item.get("kind") or "group") != "channel"
            status = CHAT_PENDING if score >= min_score and can_write else CHAT_REJECTED
            _save_chat(
                job_id, account_id, item, about, members, query, verdict, status=status
            )
            if status == CHAT_PENDING:
                saved += 1
                state.saved = saved

            await asyncio.sleep(SLEEP_BETWEEN_CHATS)

    # Если ключи кончились, а ИИ ещё не исчерпал переформулировки, добираем.
    while saved < target and len(rewrites) < max_rewrites and tried:
        _touch("rewrite", "Добираю чаты по близким запросам")
        try:
            alt = await chat_eval.rephrase_query(
                keyword_blob, tried + [item["to"] for item in rewrites]
            )
        except Exception:  # noqa: BLE001
            break
        if not alt:
            break
        rewrites.append({"from": keyword_blob, "to": alt})
        _save_rewrites(job_id, rewrites)
        tried.append(alt)
        try:
            found = await manager.search_chats(account_id, alt, limit=search_limit)
        except Exception:  # noqa: BLE001
            break
        for item in found:
            if saved >= target:
                break
            key = item.get("chat_id")
            if key is not None:
                if int(key) in seen_ids:
                    continue
                seen_ids.add(int(key))
            title = (item.get("title") or "").strip()
            if (item.get("kind") or "group") == "channel":
                continue
            _touch("read", f"Читаю «{title}»")
            about = (item.get("about") or "").strip() or None
            try:
                messages = await manager.chat_messages(
                    account_id, int(item.get("chat_id") or 0), item.get("access_hash"),
                    limit=sample_size,
                )
            except Exception:  # noqa: BLE001
                messages = []
            try:
                verdict = await chat_eval.evaluate_chat(
                    title=title, about=about, messages=messages,
                    keywords=keyword_blob, min_score=min_score,
                )
            except Exception:  # noqa: BLE001
                continue
            score = int(verdict.get("score") or 0)
            can_write = (item.get("kind") or "group") != "channel"
            status = CHAT_PENDING if score >= min_score and can_write else CHAT_REJECTED
            _save_chat(
                job_id, account_id, item, about, int(item.get("members") or 0),
                alt, verdict, status=status,
            )
            if status == CHAT_PENDING:
                saved += 1
                state.saved = saved
            await asyncio.sleep(SLEEP_BETWEEN_CHATS)

    with SessionLocal() as db:
        job = db.get(ParseJob, job_id)
        if job is not None:
            job.saved_total = saved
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
) -> None:
    chat_id = item.get("chat_id")
    title = (item.get("title") or "").strip()[:300]
    if chat_id is None:
        return
    with SessionLocal() as db:
        existing = db.scalar(
            select(ParsedChat).where(ParsedChat.chat_id == int(chat_id))
        )
        row = existing or ParsedChat(chat_id=int(chat_id))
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
        row.can_write = (item.get("kind") or "group") != "channel"
        row.status = status
        if existing is None:
            db.add(row)
        db.commit()
        job = db.get(ParseJob, job_id)
        if job is not None:
            job.found_total = (
                db.scalar(select(func.count(ParsedChat.id))) or 0
            )
            db.commit()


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


def join_chats(chat_ids: list[int], account_id: int) -> tuple[int, int, list[str]]:
    """Вступает в выбранные чаты выбранным аккаунтом (синхронная обёртка)."""
    ok = 0
    failed = 0
    errors: list[str] = []
    if not chat_ids:
        return 0, 0, ["Не выбрано ни одного чата"]
    for chat_id in chat_ids:
        try:
            asyncio.run(_join_one(chat_id, account_id))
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
        chat_id = chat.chat_id
        access_hash = chat.access_hash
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
            ParsedChat.score >= max(0, min(100, int(min_score))),
        )
        if langs:
            stmt = stmt.where(ParsedChat.lang.in_(langs))
        return list(db.scalars(stmt.order_by(ParsedChat.score.desc())).all())