from __future__ import annotations

import asyncio
import time
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.db import Base, SessionLocal, init_db
from app.main import app
from app.models import (
    CHAT_APPROVED, CHAT_PENDING, GROUP_ACTIVE, GROUP_SEND_FAILED,
    Account, GroupOutreach, GroupSendLog, Lead, ParsedChat, ParseJob, Template,
)
from app.services import group_sender, importer
from app.services.telegram import manager


@pytest.fixture(autouse=True)
def clean_db(monkeypatch):
    monkeypatch.setattr(importer, "SLEEP_BETWEEN_GROUPS", 0)
    init_db()
    with SessionLocal() as db:
        for table in reversed(Base.metadata.sorted_tables):
            db.execute(table.delete())
        db.commit()
    monkeypatch.setattr(manager, "restore_all", AsyncMock())


@pytest.fixture
def client():
    with TestClient(app, follow_redirects=False) as client:
        response = client.post("/login", data={"password": "test-password"})
        assert response.status_code == 303
        yield client


def _account():
    with SessionLocal() as db:
        account = Account(label="Для импорта", status="connected")
        db.add(account)
        db.commit()
        return account.id


def _resolve(chat_id=12345, username="cryptochat"):
    return {
        "chat_id": chat_id, "access_hash": 9876, "title": "Крипто рынок",
        "username": username, "kind": "group", "members": 400,
        "can_write": True, "joined": False,
    }


def _completed_import(client, location):
    job_id = location.rstrip("/").rsplit("/", 1)[-1]
    for _ in range(150):
        response = client.get(location)
        assert response.status_code == 200
        if importer.jobs[job_id].status in {"done", "error", "stopped"}:
            return client.get(location)
        time.sleep(0.02)
    pytest.fail("Фоновый импорт не завершился")


def test_import_page_replaces_phone_form_with_group_form(client, monkeypatch):
    account_id = _account()
    monkeypatch.setattr(manager, "is_connected", lambda selected: selected == account_id)
    page = client.get("/import")
    assert page.status_code == 200
    assert "Импорт групп" in page.text
    assert 'name="groups"' in page.text
    assert 'name="account_id"' in page.text
    assert "Для импорта" in page.text
    assert 'name="numbers"' not in page.text
    assert "Добавить номера" not in page.text
    assert "phone,name" not in page.text


def test_manual_import_adds_groups_for_review_and_renders_report(client, monkeypatch):
    account_id = _account()
    monkeypatch.setattr(manager, "is_connected", lambda selected: selected == account_id)
    resolve = AsyncMock(return_value=_resolve())
    monkeypatch.setattr(manager, "resolve_group_ref", resolve)
    response = client.post("/import/manual", data={
        "account_id": account_id,
        "groups": "@CryptoChat\nhttps://t.me/cryptochat\n+79991234567",
    })
    assert response.status_code == 303
    location = response.headers["location"]
    assert location.startswith("/import/jobs/")
    report = _completed_import(client, location)
    assert "Крипто рынок" in report.text
    assert "/parser?job_id=0" in report.text
    with SessionLocal() as db:
        groups = db.scalars(select(ParsedChat)).all()
        assert len(groups) == 1
        assert groups[0].status == "pending"
        assert groups[0].source == "import"
        assert db.scalar(select(Lead)) is None
    resolve.assert_awaited_once_with(account_id, "@cryptochat")


def test_file_import_uses_group_csv_columns(client, monkeypatch):
    account_id = _account()
    monkeypatch.setattr(manager, "is_connected", lambda selected: selected == account_id)
    monkeypatch.setattr(manager, "resolve_group_ref", AsyncMock(return_value=_resolve()))
    raw = "group,title,lang\nhttps://t.me/cryptochat,Крипто рынок,ru".encode("utf-8-sig")
    response = client.post("/import", data={"account_id": account_id}, files={
        "file": ("groups.csv", raw, "text/csv"),
    })
    assert response.status_code == 303
    report = _completed_import(client, response.headers["location"])
    assert "groups.csv" in report.text
    with SessionLocal() as db:
        group = db.scalar(select(ParsedChat))
        assert group.username == "cryptochat"
        assert group.lang == "ru"
        assert db.scalar(select(Lead)) is None


@pytest.mark.parametrize("selected", ["", "99999", "not-a-number"])
def test_invalid_or_missing_account_does_not_start_import(client, monkeypatch, selected):
    monkeypatch.setattr(manager, "is_connected", lambda account_id: True)
    resolve = AsyncMock()
    monkeypatch.setattr(manager, "resolve_group_ref", resolve)
    response = client.post("/import/manual", data={"account_id": selected, "groups": "@cryptochat"})
    assert response.status_code == 200
    assert "account_id" in response.text
    resolve.assert_not_awaited()
    with SessionLocal() as db:
        assert db.scalar(select(ParsedChat)) is None


def test_disconnected_account_does_not_start_import(client, monkeypatch):
    account_id = _account()
    monkeypatch.setattr(manager, "is_connected", lambda selected: False)
    resolve = AsyncMock()
    monkeypatch.setattr(manager, "resolve_group_ref", resolve)
    response = client.post("/import/manual", data={"account_id": account_id, "groups": "@cryptochat"})
    assert response.status_code == 200
    resolve.assert_not_awaited()


@pytest.mark.parametrize("filename,raw", [
    ("groups.txt", b""), ("groups.xls", b"@cryptochat"), ("groups.xlsx", b"not an Excel file"),
])
def test_invalid_uploaded_file_is_reported_on_form(client, monkeypatch, filename, raw):
    account_id = _account()
    monkeypatch.setattr(manager, "is_connected", lambda selected: True)
    resolve = AsyncMock()
    monkeypatch.setattr(manager, "resolve_group_ref", resolve)
    response = client.post("/import", data={"account_id": account_id}, files={
        "file": (filename, raw),
    })
    assert response.status_code == 200
    assert 'name="file"' in response.text
    resolve.assert_not_awaited()


def test_old_phone_import_field_cannot_create_leads(client, monkeypatch):
    account_id = _account()
    monkeypatch.setattr(manager, "is_connected", lambda selected: True)
    response = client.post("/import/manual", data={"account_id": account_id, "numbers": "+79991234567"})
    assert response.status_code == 200
    with SessionLocal() as db:
        assert db.scalar(select(Lead)) is None
        assert db.scalar(select(ParsedChat)) is None


def test_all_groups_view_includes_imports_when_parser_jobs_exist(client):
    with SessionLocal() as db:
        job = ParseJob(title="Последний поиск", keywords="TRON")
        db.add(job)
        db.flush()
        db.add_all([
            ParsedChat(title="Результат парсера", chat_id=1001, job_id=job.id),
            ParsedChat(title="Импортированная группа", chat_id=2002, source="import"),
        ])
        db.commit()
    response = client.get("/parser?job_id=0")
    assert response.status_code == 200
    assert "Импортированная группа" in response.text
    assert "Результат парсера" in response.text


def test_unknown_import_report_is_not_a_server_error(client):
    response = client.get("/import/jobs/unknown-job")
    assert response.status_code in (303, 404)


def test_group_sender_accepts_only_approved_writable_imports_without_ai_score():
    with SessionLocal() as db:
        outreach = GroupOutreach(name="Рассылка", min_score=45, langs="")
        approved_import = ParsedChat(
            title="Одобренный импорт", chat_id=1001, source="import", score=0,
            status=CHAT_APPROVED, can_write=True,
        )
        approved_parser = ParsedChat(
            title="Одобренный парсер", chat_id=1002, source="parser", score=70,
            status=CHAT_APPROVED, can_write=True,
        )
        db.add_all([
            outreach, approved_import, approved_parser,
            ParsedChat(title="Не одобрен", chat_id=1003, source="import", score=0,
                       status=CHAT_PENDING, can_write=True),
            ParsedChat(title="Мало баллов", chat_id=1004, source="parser", score=10,
                       status=CHAT_APPROVED, can_write=True),
            ParsedChat(title="Только чтение", chat_id=1005, source="import", score=0,
                       status=CHAT_APPROVED, can_write=False),
        ])
        db.commit()
        expected_ids = {approved_import.id, approved_parser.id}
    assert {chat.id for chat in group_sender.pending_chats(outreach)} == expected_ids


def test_private_import_cannot_send_using_another_accounts_access_hash(monkeypatch):
    with SessionLocal() as db:
        owner = Account(label="Импортировал")
        sender = Account(label="Другой отправитель")
        template = Template(name="Предложение", body="Здравствуйте!")
        db.add_all([owner, sender, template])
        db.flush()
        outreach = GroupOutreach(
            name="Рассылка", status=GROUP_ACTIVE, template_id=template.id,
            account_id=sender.id, auto_join=True, translate_fallback=False,
        )
        private = ParsedChat(
            title="Закрытая группа", chat_id=12345, username=None, access_hash=9876,
            account_id=owner.id, joined=True, joined_by=owner.id, source="import",
            status=CHAT_APPROVED, score=0, can_write=True,
        )
        db.add_all([outreach, private])
        db.commit()
        private_id = private.id

    monkeypatch.setattr(manager, "is_connected", lambda selected: True)
    monkeypatch.setattr(group_sender, "state", group_sender.SendState())
    monkeypatch.setattr(group_sender, "body_for_lang", lambda *_args: ("Здравствуйте!", "base"))
    send = AsyncMock()
    join = AsyncMock()
    resolve = AsyncMock()
    monkeypatch.setattr(manager, "send_chat_text", send)
    monkeypatch.setattr(manager, "join_chat", join)
    monkeypatch.setattr(manager, "chat_access_hash", resolve)
    assert asyncio.run(group_sender._process_outreach(outreach)) is False
    send.assert_not_awaited()
    join.assert_not_awaited()
    resolve.assert_not_awaited()
    with SessionLocal() as db:
        group = db.get(ParsedChat, private_id)
        assert group.status == CHAT_APPROVED
        assert group.send_count == 0
        assert "другим аккаунтом" in group.last_error
        log = db.scalar(select(GroupSendLog))
        assert log.status == GROUP_SEND_FAILED
        assert log.chat_pk == private_id
