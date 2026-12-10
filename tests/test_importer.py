from __future__ import annotations

import asyncio
import io

import pytest
from openpyxl import Workbook
from sqlalchemy import select
from telethon.errors import FloodWaitError

from app.db import Base, SessionLocal, init_db
from app.models import CHAT_APPROVED, CHAT_PENDING, CHAT_SENT, Lead, ParsedChat
from app.services import importer
from app.services.telegram import manager


@pytest.fixture(autouse=True)
def clean_db(monkeypatch):
    monkeypatch.setattr(manager, "is_connected", lambda account_id: True)
    monkeypatch.setattr(importer, "SLEEP_BETWEEN_GROUPS", 0)
    init_db()
    with SessionLocal() as db:
        for table in reversed(Base.metadata.sorted_tables):
            db.execute(table.delete())
        db.commit()


def _group(chat_id=12345, username="cryptochat", **overrides):
    return {
        "chat_id": chat_id,
        "access_hash": 456,
        "title": "Крипто чат",
        "username": username,
        "kind": "group",
        "members": 120,
        "can_write": True,
        "joined": False,
        **overrides,
    }


@pytest.mark.parametrize("value", [
    "@CryptoChat", "cryptochat", "t.me/CryptoChat", "https://t.me/CryptoChat",
    "https://telegram.me/CryptoChat/", "http://t.me/cryptochat",
])
def test_public_group_references_have_one_duplicate_key(value):
    assert importer.normalize_group_ref(value) == "@cryptochat"


@pytest.mark.parametrize("value", [
    "https://t.me/+AbcdEF_123-x", "t.me/joinchat/AbcdEF_123-x", "+AbcdEF_123-x",
])
def test_invite_references_preserve_case(value):
    assert importer.normalize_group_ref(value) == "+AbcdEF_123-x"


@pytest.mark.parametrize("value", [
    "https://t.me/+123456789012", "t.me/joinchat/123456789012",
])
def test_numeric_invite_token_needs_telegram_link_context(value):
    assert importer.normalize_group_ref(value) == "+123456789012"
    with pytest.raises(ValueError):
        importer.normalize_group_ref("+79991234567")


@pytest.mark.parametrize("value", [
    "+79991234567", "79991234567", "https://example.com/cryptochat",
    "https://t.me.evil.example/cryptochat", "https://evil.example@t.me/cryptochat",
    "https://t.me/share/url?url=example.com", "https://t.me/c/12345/4", "", "not a group",
])
def test_phone_numbers_and_non_group_links_are_rejected(value):
    with pytest.raises(ValueError):
        importer.normalize_group_ref(value)


def test_group_headers_can_appear_in_any_column_order():
    parsed = importer.parse_rows([
        ["Название", "Язык", "Ссылка"],
        ["Рынок криптовалют", "RU", "https://t.me/cryptochat"],
    ])
    assert len(parsed) == 1
    assert parsed[0].group_raw == "https://t.me/cryptochat"
    assert parsed[0].ref == "@cryptochat"
    assert parsed[0].title == "Рынок криптовалют"
    assert parsed[0].lang == "ru"
    assert parsed[0].error is None


@pytest.mark.parametrize("delimiter", [",", ";", "\t"])
def test_pasted_groups_support_spreadsheet_columns(delimiter):
    parsed = importer.parse_text("\n".join([
        delimiter.join(["@cryptochat", "Крипто чат", "ru"]),
        delimiter.join(["https://t.me/tronchat", "Трон", "en"]),
    ]))
    assert [row.ref for row in parsed] == ["@cryptochat", "@tronchat"]
    assert [row.title for row in parsed] == ["Крипто чат", "Трон"]
    assert [row.lang for row in parsed] == ["ru", "en"]


def test_pasted_groups_support_single_column_list_with_empty_lines():
    parsed = importer.parse_text("\n@cryptochat\n\nhttps://t.me/tronchat\n")
    assert [row.ref for row in parsed] == ["@cryptochat", "@tronchat"]
    assert [row.title for row in parsed] == ["", ""]


def test_pasted_groups_can_mix_delimiters_between_lines():
    parsed = importer.parse_text(
        "\n@cryptochat\nhttps://t.me/tronchat;Трон;ru\n"
        "@worldchat\tWorld group\ten\n@marketplace,Market,en\n"
    )
    assert [row.ref for row in parsed] == ["@cryptochat", "@tronchat", "@worldchat", "@marketplace"]
    assert [row.title for row in parsed] == ["", "Трон", "World group", "Market"]
    assert [row.lang for row in parsed] == ["", "ru", "en", "en"]


def test_invalid_rows_are_reported_without_discarding_valid_groups():
    parsed = importer.parse_text("group,title\nnot a link,Ошибка\n@cryptochat,Чат")
    assert len(parsed) == 2
    assert parsed[0].error
    assert parsed[1].ref == "@cryptochat"
    assert parsed[1].error is None


@pytest.mark.parametrize("encoding", ["utf-8-sig", "cp1251", "utf-16"])
def test_csv_import_keeps_cyrillic_titles(encoding):
    raw = "ссылка;название;язык\n@cryptochat;Крипто рынок;ru".encode(encoding)
    parsed = importer.parse_rows(importer.read_table("groups.csv", raw))
    assert parsed[0].title == "Крипто рынок"
    assert parsed[0].ref == "@cryptochat"
    assert parsed[0].lang == "ru"


def test_xlsx_group_import_reads_first_sheet():
    workbook = Workbook()
    sheet = workbook.active
    sheet.append(["group", "title", "lang"])
    sheet.append(["@cryptochat", "Крипто рынок", "ru"])
    raw = io.BytesIO()
    workbook.save(raw)
    workbook.close()
    parsed = importer.parse_rows(importer.read_table("groups.xlsx", raw.getvalue()))
    assert parsed[0].ref == "@cryptochat"
    assert parsed[0].title == "Крипто рынок"


@pytest.mark.parametrize("filename", ["groups.xls", "groups.zip", "groups.exe"])
def test_unsupported_file_is_rejected(filename):
    with pytest.raises(ValueError):
        importer.read_table(filename, b"@cryptochat")


def test_row_limit_does_not_silently_drop_extra_groups():
    with pytest.raises(ValueError):
        importer.parse_rows([[f"@group_{index}"] for index in range(importer.MAX_ROWS + 1)])


def test_import_creates_pending_groups_without_leads_or_fake_ai_score(monkeypatch):
    calls = []

    async def resolve(account_id, ref):
        calls.append((account_id, ref))
        return _group()

    monkeypatch.setattr(manager, "resolve_group_ref", resolve)
    result = asyncio.run(importer.import_rows(importer.parse_text("@cryptochat,Крипто чат,ru"), 7))
    assert (result.total, result.added, result.duplicates, result.invalid, result.processed) == (1, 1, 0, 0, 1)
    assert result.rows[0].status == "added"
    assert calls == [(7, "@cryptochat")]
    with SessionLocal() as db:
        group = db.scalar(select(ParsedChat))
        assert group.chat_id == 12345
        assert group.access_hash == 456
        assert group.account_id == 7
        assert group.username == "cryptochat"
        assert group.source == "import"
        assert group.status == CHAT_PENDING
        assert group.score == 0
        assert group.lang == "ru"
        assert group.members == 120
        assert db.scalar(select(Lead)) is None


def test_import_deduplicates_link_variants_before_network_calls(monkeypatch):
    calls = []

    async def resolve(account_id, ref):
        calls.append(ref)
        return _group()

    monkeypatch.setattr(manager, "resolve_group_ref", resolve)
    result = asyncio.run(importer.import_rows(importer.parse_text("@CryptoChat\nhttps://t.me/cryptochat\ncryptochat"), 1))
    assert result.added == 1
    assert result.duplicates == 2
    assert result.invalid == 0
    assert result.processed == 3
    assert [row.status for row in result.rows] == ["added", "duplicate", "duplicate"]
    assert calls == ["@cryptochat"]


@pytest.mark.parametrize("status", [CHAT_APPROVED, CHAT_SENT])
def test_reimport_does_not_reset_existing_group_or_sender_progress(monkeypatch, status):
    with SessionLocal() as db:
        db.add(ParsedChat(
            chat_id=12345, username="CryptoChat", title="Уже отобран", status=status,
            account_id=2, access_hash=999, score=88, send_count=3, source="parser",
        ))
        db.commit()

    async def resolve(account_id, ref):
        return _group()

    monkeypatch.setattr(manager, "resolve_group_ref", resolve)
    result = asyncio.run(importer.import_rows(importer.parse_text("@cryptochat"), 1))
    assert result.added == 0
    assert result.duplicates == 1
    with SessionLocal() as db:
        groups = db.scalars(select(ParsedChat)).all()
        assert len(groups) == 1
        group = groups[0]
        assert group.title == "Уже отобран"
        assert group.status == status
        assert group.account_id == 2
        assert group.access_hash == 999
        assert group.score == 88
        assert group.send_count == 3
        assert group.source == "parser"


def test_different_aliases_for_same_telegram_id_do_not_create_two_groups(monkeypatch):
    async def resolve(account_id, ref):
        return _group(username=ref.lstrip("@"))

    monkeypatch.setattr(manager, "resolve_group_ref", resolve)
    result = asyncio.run(importer.import_rows(importer.parse_text("@old_name\n@new_name"), 1))
    assert result.added == 1
    assert result.duplicates == 1
    with SessionLocal() as db:
        assert len(db.scalars(select(ParsedChat)).all()) == 1


def test_basic_chat_marked_id_matches_legacy_positive_id(monkeypatch):
    with SessionLocal() as db:
        db.add(ParsedChat(chat_id=12345, username=None, title="Старая группа", kind="chat"))
        db.commit()

    async def resolve(account_id, ref):
        return _group(chat_id=-12345, username=None, access_hash=None, kind="chat", joined=True)

    monkeypatch.setattr(manager, "resolve_group_ref", resolve)
    result = asyncio.run(importer.import_rows(importer.parse_text("-12345"), 1))
    assert result.added == 0
    assert result.duplicates == 1


def test_basic_chat_id_does_not_match_unrelated_channel_in_another_namespace(monkeypatch):
    with SessionLocal() as db:
        db.add(ParsedChat(chat_id=12345, access_hash=999, username=None, title="Канал"))
        db.commit()

    async def resolve(account_id, ref):
        return _group(chat_id=-12345, username=None, access_hash=None, kind="chat", joined=True)

    monkeypatch.setattr(manager, "resolve_group_ref", resolve)
    result = asyncio.run(importer.import_rows(importer.parse_text("-12345"), 1))
    assert result.added == 1
    assert result.duplicates == 0
    with SessionLocal() as db:
        groups = db.scalars(select(ParsedChat)).all()
        assert {group.chat_id for group in groups} == {12345, -12345}
        existing = next(group for group in groups if group.chat_id == 12345)
        assert existing.access_hash == 999
        assert existing.title == "Канал"


def test_immediately_cancelled_import_releases_account_for_next_job(monkeypatch):
    monkeypatch.setattr(importer, "jobs", {})

    async def unexpected_resolve(*args):
        pytest.fail("Импорт отменён до запуска, запросов Telegram быть не должно")

    monkeypatch.setattr(manager, "resolve_group_ref", unexpected_resolve)

    async def scenario():
        job = importer.start_import(importer.parse_text("@cryptochat"), 1, "Первая попытка")
        job.task.cancel()
        await asyncio.gather(job.task, return_exceptions=True)
        assert job.status == "stopped"
        assert job.result.processed == 0

        replacement = importer.start_import(importer.parse_text("@cryptochat"), 1, "Повторная попытка")
        replacement.task.cancel()
        await asyncio.gather(replacement.task, return_exceptions=True)
        assert replacement.id != job.id
        assert replacement.status == "stopped"
        assert not any(item.status == "running" for item in importer.jobs.values())

    asyncio.run(scenario())
    with SessionLocal() as db:
        assert db.scalar(select(ParsedChat)) is None


def test_bad_group_does_not_abort_following_rows(monkeypatch):
    async def resolve(account_id, ref):
        if ref == "@personaluser":
            raise ValueError("По ссылке найден пользователь, а не группа")
        return _group()

    monkeypatch.setattr(manager, "resolve_group_ref", resolve)
    result = asyncio.run(importer.import_rows(importer.parse_text("@personaluser\n@cryptochat"), 1))
    assert result.added == 1
    assert result.invalid == 1
    assert result.processed == 2
    assert result.rows[0].status == "invalid"
    assert "пользователь" in result.rows[0].error
    assert result.rows[1].status == "added"


def test_flood_wait_preserves_saved_rows_and_does_not_retry_account(monkeypatch):
    calls = []

    async def resolve(account_id, ref):
        calls.append(ref)
        if ref == "@next_group":
            raise FloodWaitError(None, capture=20)
        return _group()

    monkeypatch.setattr(manager, "resolve_group_ref", resolve)
    rows = importer.parse_text("@cryptochat\n@next_group\n@last_group")
    result = importer.ImportResult(total=len(rows), rows=rows)
    with pytest.raises(FloodWaitError):
        asyncio.run(importer.import_rows(rows, 1, result=result))
    assert result.added == 1
    assert result.rows[0].status == "added"
    assert result.rows[2].status == "pending"
    assert calls == ["@cryptochat", "@next_group"]
    with SessionLocal() as db:
        assert len(db.scalars(select(ParsedChat)).all()) == 1
