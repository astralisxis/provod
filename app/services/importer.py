"""Импорт списков групп с проверкой через аккаунт Telegram."""
from __future__ import annotations

import asyncio
import csv
import io
import logging
import re
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from sqlalchemy import func, or_, select

from ..db import SessionLocal
from ..models import CHAT_PENDING, ParsedChat
from .events import log_event
from .telegram import FloodWaitError, manager

log = logging.getLogger("provod.importer")
MAX_ROWS = 5000
MAX_JOBS = 20
SLEEP_BETWEEN_GROUPS = 1.0
GROUP_HEADERS = {"group", "groups", "chat", "link", "url", "username", "telegram", "группа", "чат", "ссылка"}
TITLE_HEADERS = {"title", "name", "название", "имя"}
LANG_HEADERS = {"lang", "language", "язык"}


@dataclass
class ImportRow:
    group_raw: str
    title: str = ""
    lang: str = ""
    ref: str = ""
    username: str = ""
    error: str | None = None
    status: str = "pending"


@dataclass
class ImportResult:
    total: int = 0
    added: int = 0
    duplicates: int = 0
    invalid: int = 0
    processed: int = 0
    rows: list[ImportRow] = field(default_factory=list)


@dataclass
class ImportJob:
    id: str
    account_id: int
    label: str
    result: ImportResult
    status: str = "running"
    error: str = ""
    task: asyncio.Task | None = field(default=None, repr=False)


jobs: dict[str, ImportJob] = {}


def _decode(raw: bytes) -> str:
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16")
    for encoding in ("utf-8-sig", "cp1251"):
        try:
            return raw.decode(encoding)
        except UnicodeError:
            continue
    raise ValueError("Не удалось прочитать кодировку файла")


def _text_table(text: str) -> list[list[str]]:
    sample = text[:4096]
    try:
        delimiter = csv.Sniffer().sniff(sample, delimiters=";,\t").delimiter
    except csv.Error:
        delimiter = next((d for d in ("\t", ";", ",") if d in sample), ",")
    rows = []
    for row in csv.reader(io.StringIO(text), delimiter=delimiter):
        if any(cell.strip() for cell in row):
            rows.append([cell.strip() for cell in row])
            if len(rows) > MAX_ROWS + 1:
                raise ValueError(f"Не больше {MAX_ROWS} групп за один импорт")
    return rows


def read_table(filename: str, raw: bytes) -> list[list[str]]:
    suffix = Path(filename or "").suffix.lower()
    if suffix in {".csv", ".txt"}:
        return _text_table(_decode(raw))
    if suffix not in {".xlsx", ".xlsm"}:
        raise ValueError("Поддерживаются CSV, XLSX, XLSM и TXT")
    from openpyxl import load_workbook

    book = load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
    try:
        rows = []
        for values in book.worksheets[0].iter_rows(values_only=True, max_col=50):
            row = [str(cell).strip() if cell is not None else "" for cell in values]
            if any(row):
                rows.append(row)
                if len(rows) > MAX_ROWS + 1:
                    raise ValueError(f"Не больше {MAX_ROWS} групп за один импорт")
        return rows
    finally:
        book.close()


def normalize_group_ref(value: str) -> str:
    value = (value or "").strip()
    invite_url = False
    if not value:
        raise ValueError("пустая ссылка на группу")
    if re.fullmatch(r"-[1-9]\d{0,18}", value):
        return value
    if re.match(r"(?i)^(?:www\.)?(?:t\.me|telegram\.me)/", value):
        value = "https://" + value
    if "://" in value:
        url = urlsplit(value)
        if url.scheme not in {"https", "http"} or url.netloc.lower() not in {
            "t.me", "www.t.me", "telegram.me", "www.telegram.me",
        }:
            raise ValueError("нужна ссылка t.me на группу")
        parts = url.path.strip("/").split("/")
        if len(parts) == 2 and parts[0].lower() == "joinchat":
            value = "+" + parts[1]
            invite_url = True
        elif len(parts) == 1 or (len(parts) == 2 and parts[1].isdigit()):
            value = parts[0]
            invite_url = value.startswith("+")
        else:
            raise ValueError("неподдерживаемая ссылка Telegram")
    if value.startswith("+"):
        if re.fullmatch(r"\+[A-Za-z0-9_-]{8,128}", value) and (invite_url or re.search(r"[A-Za-z_-]", value)):
            return value
        raise ValueError("некорректная пригласительная ссылка")
    username = value[1:] if value.startswith("@") else value
    if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{3,31}", username) and username.lower() not in {
        "joinchat", "share", "proxy", "socks", "login", "addstickers", "addemoji", "boost",
    }:
        return "@" + username.lower()
    raise ValueError("нужны @username, ссылка t.me или отрицательный ID группы")


def parse_rows(rows: list[list[str]]) -> list[ImportRow]:
    if not rows:
        return []
    header = [cell.strip().lower() for cell in rows[0]]
    has_header = bool(set(header) & (GROUP_HEADERS | TITLE_HEADERS | LANG_HEADERS))
    data = rows[1:] if has_header else rows
    if len(data) > MAX_ROWS:
        raise ValueError(f"Не больше {MAX_ROWS} групп за один импорт")

    def column(names: set[str], fallback: int | None) -> int | None:
        return next((i for i, cell in enumerate(header) if cell in names), fallback) if has_header else fallback

    group_idx = column(GROUP_HEADERS, 0)
    title_idx = column(TITLE_HEADERS, None if has_header else 1)
    lang_idx = column(LANG_HEADERS, None if has_header else 2)
    parsed = []
    for cells in data:
        def cell(index: int | None) -> str:
            return cells[index].strip() if index is not None and index < len(cells) else ""
        if not any(cells):
            continue
        row = ImportRow(group_raw=cell(group_idx), title=cell(title_idx)[:300], lang=cell(lang_idx).lower())
        try:
            row.ref = normalize_group_ref(row.group_raw)
            row.username = row.ref[1:] if row.ref.startswith("@") else ""
            if row.lang and not re.fullmatch(r"[a-z]{2,3}(?:-[a-z]{2,4})?", row.lang):
                raise ValueError("язык укажите кодом: ru, en, de")
        except ValueError as exc:
            row.error = str(exc)
        parsed.append(row)
    return parsed


def parse_text(text: str) -> list[ImportRow]:
    rows = []
    for line in (text or "").splitlines():
        if not line.strip():
            continue
        delimiter = next((d for d in ("\t", ";", ",") if d in line), ",")
        try:
            rows.append([cell.strip() for cell in next(csv.reader([line], delimiter=delimiter))])
        except csv.Error as exc:
            raise ValueError("Не удалось разобрать список: слишком длинная или некорректная строка") from exc
        if len(rows) > MAX_ROWS + 1:
            raise ValueError(f"Не больше {MAX_ROWS} групп за один импорт")
    return parse_rows(rows)


async def import_rows(rows: list[ImportRow], account_id: int, result: ImportResult | None = None) -> ImportResult:
    result = result if result is not None else ImportResult(total=len(rows), rows=rows)
    seen_refs: set[str] = set()
    for index, row in enumerate(rows):
        if row.error:
            row.status = "invalid"
            result.invalid += 1
            result.processed += 1
            continue
        if row.ref in seen_refs:
            row.status = "duplicate"
            result.duplicates += 1
            result.processed += 1
            continue
        seen_refs.add(row.ref)
        try:
            if not manager.is_connected(account_id):
                raise ConnectionError("Аккаунт отключён. Подключите его и повторите импорт оставшихся групп")
            item = await manager.resolve_group_ref(account_id, row.ref)
            row.title = str(item.get("title") or row.title or row.ref)[:300]
            row.username = str(item.get("username") or "").lstrip("@")
            chat_id = int(item["chat_id"])
            with SessionLocal() as db:
                identity = ParsedChat.chat_id == chat_id
                if chat_id < 0 and item.get("access_hash") is None:
                    # Старые обычные группы хранились с положительным ID.
                    # Пространства ID Chat и Channel могут пересекаться.
                    identity = or_(identity, (
                        (ParsedChat.chat_id == -chat_id)
                        & ParsedChat.access_hash.is_(None)
                        & ParsedChat.username.is_(None)
                    ))
                existing = db.scalar(select(ParsedChat).where(or_(
                    identity,
                    (ParsedChat.chat_id.is_(None) & (func.lower(ParsedChat.username) == row.username.lower()))
                    if row.username else False,
                )))
                if existing is not None:
                    row.status = "duplicate"
                    result.duplicates += 1
                else:
                    joined = bool(item.get("joined", False))
                    db.add(ParsedChat(
                        source="import", account_id=account_id, chat_id=chat_id,
                        access_hash=item.get("access_hash"), title=row.title,
                        username=row.username or None, kind="group",
                        members=max(0, int(item.get("members") or 0)), lang=row.lang or None,
                        can_write=bool(item.get("can_write", True)), joined=joined,
                        joined_by=account_id if joined else None,
                        status=CHAT_PENDING, score=0,
                        reason="Импортировано вручную; оценка ИИ не выполнялась",
                    ))
                    db.commit()
                    row.status = "added"
                    result.added += 1
        except (FloodWaitError, ConnectionError):
            raise
        except Exception as exc:
            row.status = "invalid"
            row.error = str(exc)[:300] or type(exc).__name__
            result.invalid += 1
        result.processed += 1
        if index + 1 < len(rows):
            await asyncio.sleep(SLEEP_BETWEEN_GROUPS)
    return result


def start_import(rows: list[ImportRow], account_id: int, label: str) -> ImportJob:
    if not rows or len(rows) > MAX_ROWS:
        raise ValueError(f"Укажите от 1 до {MAX_ROWS} групп")
    if any(job.status == "running" and job.account_id == account_id for job in jobs.values()):
        raise ValueError("На этом аккаунте уже идёт импорт групп")
    if sum(job.status == "running" for job in jobs.values()) >= 3:
        raise ValueError("Уже идут три импорта. Дождитесь завершения одного из них")
    while len(jobs) >= MAX_JOBS:
        oldest = next((key for key, job in jobs.items() if job.status != "running"), None)
        if oldest is None:
            raise ValueError("Дождитесь завершения текущего импорта")
        del jobs[oldest]
    job = ImportJob(uuid.uuid4().hex, account_id, label, ImportResult(total=len(rows), rows=rows))
    jobs[job.id] = job
    job.task = asyncio.create_task(_run(job))
    def finished(task: asyncio.Task) -> None:
        if task.cancelled() and job.status == "running":
            job.status = "stopped"
            job.error = "Импорт остановлен. Уже добавленные группы сохранены"
    job.task.add_done_callback(finished)
    return job


async def _run(job: ImportJob) -> None:
    try:
        await import_rows(job.result.rows, job.account_id, job.result)
        job.status = "done"
    except asyncio.CancelledError:
        job.status = "stopped"
        job.error = "Импорт остановлен. Уже добавленные группы сохранены"
        raise
    except FloodWaitError as exc:
        job.status = "error"
        job.error = f"Telegram ограничил запросы: FloodWait {exc.seconds} секунд. Уже добавленные группы сохранены"
    except Exception as exc:
        job.status = "error"
        job.error = str(exc)[:300]
        log.exception("Ошибка импорта групп")
    finally:
        log_event("import", f"Импорт групп {job.label}: {job.result.added} добавлено, {job.result.duplicates} дублей, {job.result.invalid} ошибок")


async def shutdown() -> None:
    pending = [job.task for job in jobs.values() if job.task is not None and not job.task.done()]
    for task in pending:
        task.cancel()
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)
