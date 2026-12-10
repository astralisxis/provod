from __future__ import annotations

import csv
import io
import logging
from dataclasses import dataclass, field
from pathlib import Path

from sqlalchemy import select

from ..db import SessionLocal
from ..models import LEAD_NEW, Lead
from .phone import normalize_phone

log = logging.getLogger("provod.importer")

PHONE_HEADERS = {
    "phone", "phones", "телефон", "номер", "phone_number", "tel", "telegram", "tg",
    "мобильный", "номер телефона",
}
NAME_HEADERS = {"name", "имя", "фио", "contact", "клиент", "контакт"}
NOTE_HEADERS = {"note", "notes", "комментарий", "коммент", "city", "город", "текст", "message", "заявка"}

MAX_ROWS = 5000


@dataclass
class ImportRow:
    phone_raw: str
    name: str = ""
    note: str = ""
    error: str | None = None


@dataclass
class ImportResult:
    total: int = 0
    added: int = 0
    duplicates: int = 0
    invalid: int = 0
    rows: list[ImportRow] = field(default_factory=list)


def _decode(raw: bytes) -> str:
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16")
    for encoding in ("utf-8-sig", "utf-8", "cp1251"):
        try:
            return raw.decode(encoding)
        except (UnicodeDecodeError, UnicodeError):
            continue
    return raw.decode("utf-8", errors="replace")


def _sniff_delimiter(text: str) -> str:
    sample = text[:4096]
    try:
        return csv.Sniffer().sniff(sample, delimiters=";,\t").delimiter
    except csv.Error:
        pass
    counts = {d: sample.count(d) for d in (";", ",", "\t")}
    return max(counts, key=counts.get) if any(counts.values()) else ","


def _rows_from_csv(raw: bytes) -> list[list[str]]:
    text = _decode(raw)
    delimiter = _sniff_delimiter(text)
    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    return [[str(cell).strip() for cell in row] for row in reader if any(str(c).strip() for c in row)]


def _rows_from_txt(raw: bytes) -> list[list[str]]:
    text = _decode(raw)
    return [[line.strip()] for line in text.splitlines() if line.strip()]


def _rows_from_xlsx(raw: bytes) -> list[list[str]]:
    from openpyxl import load_workbook

    workbook = load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
    sheet = workbook[workbook.sheetnames[0]]
    rows: list[list[str]] = []
    for values in sheet.iter_rows(values_only=True):
        row = ["" if cell is None else str(cell).strip() for cell in values]
        if any(row):
            rows.append(row)
    workbook.close()
    return rows


def read_table(filename: str, raw: bytes) -> list[list[str]]:
    suffix = Path(filename or "").suffix.lower()
    if suffix in (".xlsx", ".xlsm"):
        return _rows_from_xlsx(raw)
    if suffix in (".txt",):
        return _rows_from_txt(raw)
    return _rows_from_csv(raw)


def _looks_like_header(row: list[str]) -> bool:
    lowered = {cell.strip().lower() for cell in row if cell}
    return bool(lowered & (PHONE_HEADERS | NAME_HEADERS | NOTE_HEADERS))


def parse_rows(rows: list[list[str]]) -> list[ImportRow]:
    if not rows:
        return []

    header: list[str] = []
    if _looks_like_header(rows[0]):
        header = [cell.strip().lower() for cell in rows[0]]
        rows = rows[1:]

    phone_idx: int | None = None
    name_idx: int | None = None
    note_idx: int | None = None

    for index, title in enumerate(header):
        if phone_idx is None and title in PHONE_HEADERS:
            phone_idx = index
        elif name_idx is None and title in NAME_HEADERS:
            name_idx = index
        elif note_idx is None and title in NOTE_HEADERS:
            note_idx = index

    result: list[ImportRow] = []
    for row in rows[:MAX_ROWS]:
        if not any(cell.strip() for cell in row):
            continue

        p_idx = phone_idx
        if p_idx is None:
            # Первая ячейка, из которой вообще получается номер
            for index, cell in enumerate(row):
                if normalize_phone(cell):
                    p_idx = index
                    break

        if p_idx is None or p_idx >= len(row):
            result.append(ImportRow(phone_raw=row[0] if row else "", error="не найдена колонка с номером"))
            continue

        phone_raw = row[p_idx].strip()
        name = ""
        if name_idx is not None and name_idx < len(row):
            name = row[name_idx].strip()
        elif p_idx + 1 < len(row):
            name = row[p_idx + 1].strip()

        note = ""
        if note_idx is not None and note_idx < len(row):
            note = row[note_idx].strip()

        result.append(ImportRow(phone_raw=phone_raw, name=name, note=note, error=None if normalize_phone(phone_raw) else "некорректный номер", ))

    return result


def _save_rows(parsed: list[ImportRow], source: str = "upload") -> ImportResult:
    result = ImportResult(total=len(parsed), rows=parsed)

    candidates: list[tuple[str, str, str]] = []
    for row in parsed:
        phone = normalize_phone(row.phone_raw)
        if not phone:
            result.invalid += 1
            row.error = row.error or "некорректный номер"
            continue
        row.error = None
        candidates.append((phone, row.name, row.note))

    if not candidates:
        return result

    seen: set[str] = set()
    unique: list[tuple[str, str, str]] = []
    for phone, name, note in candidates:
        if phone in seen:
            result.duplicates += 1
            continue
        seen.add(phone)
        unique.append((phone, name, note))

    existing: set[str] = set()
    with SessionLocal() as db:
        for chunk_start in range(0, len(unique), 500):
            chunk = [p for p, _, _ in unique[chunk_start : chunk_start + 500]]
            existing.update(
                db.scalars(select(Lead.phone).where(Lead.phone.in_(chunk))).all()
            )

    with SessionLocal() as db:
        for phone, name, note in unique:
            if phone in existing:
                result.duplicates += 1
                continue
            db.add(Lead(phone=phone, name=name or None, note=note or None, source=source, status=LEAD_NEW))
            result.added += 1
        db.commit()

    return result


def import_leads(filename: str, raw: bytes, source: str = "upload") -> ImportResult:
    return _save_rows(parse_rows(read_table(filename, raw)), source)


def _rows_from_pasted_text(text: str) -> list[list[str]]:
    """Строки из ручного ввода / вставки из Excel и таблиц.

    Понимает: один номер в строке, ``номер,Имя``, ``номер;Имя``,
    ``номер\tИмя``. Строки с заголовком (phone/телефон/имя) тоже работают.
    """
    rows: list[list[str]] = []
    for line in (text or "").splitlines():
        line = line.strip()
        if not line:
            continue
        if "\t" in line:
            parts = line.split("\t")
        elif ";" in line:
            parts = line.split(";")
        elif "," in line:
            parts = line.split(",")
        else:
            parts = [line]
        rows.append([part.strip() for part in parts])
    return rows


def import_from_text(text: str, source: str = "manual") -> ImportResult:
    return _save_rows(parse_rows(_rows_from_pasted_text(text)[:MAX_ROWS]), source)
