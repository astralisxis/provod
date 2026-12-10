from __future__ import annotations

import json
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.config import settings
from app.db import Base, SessionLocal, init_db
from app.main import app
from app.models import (
    Account, Campaign, DialogState, Enrollment, GroupOutreach, GroupSendLog,
    Lead, OutboundMessage, ParsedChat, ParseJob, ProfilePack, Reply,
    Template, TemplateVersion,
)
from app.services import group_sender, parser
from app.services.telegram import manager


@pytest.fixture(autouse=True)
def clean_db(monkeypatch):
    monkeypatch.setattr(parser, "state", parser.ParseState())
    init_db()
    with SessionLocal() as db:
        for table in reversed(Base.metadata.sorted_tables):
            db.execute(table.delete())
        db.commit()


@pytest.fixture
def client():
    with TestClient(app, follow_redirects=False) as client:
        response = client.post("/login", data={"password": "test-password"})
        assert response.status_code == 303
        yield client


def _template_with_versions():
    with SessionLocal() as db:
        template = Template(name="Offer", body="The old offer")
        db.add(template)
        db.flush()
        db.add_all([
            TemplateVersion(template_id=template.id, lang="de", body="Old translation", source="auto"),
            TemplateVersion(template_id=template.id, lang="es", body="Manual translation", source="manual"),
        ])
        db.commit()
        return template.id


def test_template_edit_invalidates_generated_translations_only(client):
    template_id = _template_with_versions()
    response = client.post(
        f"/templates/{template_id}/update",
        data={"name": "New offer", "body": "The new offer", "ai_context": "Exchange USDT; rate is per USD"},
    )
    assert response.status_code == 303
    with SessionLocal() as db:
        template = db.get(Template, template_id)
        assert template.body == "The new offer"
        assert template.ai_context == "Exchange USDT; rate is per USD"
        assert group_sender.body_for_lang(template, "de", False) == ("", "missing")
        assert group_sender.body_for_lang(template, "es", False) == ("Manual translation", "manual")


def test_template_rename_keeps_generated_translations(client):
    template_id = _template_with_versions()
    response = client.post(
        f"/templates/{template_id}/update",
        data={"name": "Renamed", "body": "The old offer"},
    )
    assert response.status_code == 303
    with SessionLocal() as db:
        assert len(list(db.scalars(select(TemplateVersion)))) == 2


def test_template_create_saves_ai_context(client):
    response = client.post(
        "/templates",
        data={
            "name": "Exchange",
            "body": "Продам USDT 0.48-1$",
            "ai_context": "Это 0.48 USDT за 1 USD, а не диапазон.",
        },
    )
    assert response.status_code == 303
    with SessionLocal() as db:
        template = db.scalar(select(Template).where(Template.name == "Exchange"))
        assert template.ai_context == "Это 0.48 USDT за 1 USD, а не диапазон."


@pytest.mark.parametrize("action", ["mark", "delete", "join"])
def test_parser_bulk_error_redirect_uses_valid_default_path(client, action):
    response = client.post(f"/parser/chats/{action}")
    target = urlsplit(response.headers["location"])
    assert response.status_code == 303
    assert target.path == "/parser"
    assert "err" in parse_qs(target.query)


@pytest.mark.parametrize("action", ["mark", "delete"])
def test_parser_bulk_success_redirect_preserves_query_and_fragment(client, action):
    with SessionLocal() as db:
        chat = ParsedChat(chat_id=10, title="Chat")
        db.add(chat)
        db.commit()
        chat_id = chat.id
    response = client.post(
        f"/parser/chats/{action}",
        data={"chat_ids": [str(chat_id)], "back": "/parser?status=pending#results"},
    )
    target = urlsplit(response.headers["location"])
    assert response.status_code == 303
    assert target.path == "/parser"
    assert target.fragment == "results"
    assert parse_qs(target.query)["status"] == ["pending"]
    assert "ok" in parse_qs(target.query)


@pytest.mark.parametrize("back", ["https://example.org/", "//example.org/", "/\\example.org/"])
def test_parser_bulk_rejects_external_redirect(client, back):
    response = client.post("/parser/chats/mark", data={"back": back})
    target = urlsplit(response.headers["location"])
    assert target.scheme == target.netloc == ""
    assert target.path == "/"
    assert "err" in parse_qs(target.query)


def test_parser_cannot_delete_running_job(client):
    with SessionLocal() as db:
        job = ParseJob(title="Topic", keywords="topic", status="running")
        db.add(job)
        db.flush()
        chat = ParsedChat(job_id=job.id, chat_id=10, title="Chat")
        db.add(chat)
        db.commit()
        job_id, chat_id = job.id, chat.id
    parser.state.running = True
    parser.state.job_id = job_id
    response = client.post(f"/parser/jobs/{job_id}/delete")
    assert response.status_code == 303
    assert "err" in parse_qs(urlsplit(response.headers["location"]).query)
    with SessionLocal() as db:
        assert db.get(ParseJob, job_id) is not None
        assert db.get(ParsedChat, chat_id).job_id == job_id


def test_parser_deleting_idle_job_preserves_discovered_chats(client):
    with SessionLocal() as db:
        job = ParseJob(title="Topic", keywords="topic")
        db.add(job)
        db.flush()
        chat = ParsedChat(job_id=job.id, chat_id=10, title="Chat")
        db.add(chat)
        db.commit()
        job_id, chat_id = job.id, chat.id
    response = client.post(f"/parser/jobs/{job_id}/delete")
    assert response.status_code == 303
    with SessionLocal() as db:
        assert db.get(ParseJob, job_id) is None
        assert db.get(ParsedChat, chat_id).job_id is None


@pytest.mark.parametrize("kind", [
    "campaign", "enrollment", "pool", "group", "parser", "dialog", "profile",
    "parsed", "joined", "outbound", "reply", "group_log",
])
def test_account_delete_keeps_referenced_identity(client, monkeypatch, kind):
    stop = AsyncMock()
    monkeypatch.setattr(manager, "stop", stop)
    with SessionLocal() as db:
        account = Account(label="Original account")
        db.add(account)
        db.flush()
        account_id = account.id
        if kind == "campaign":
            linked = Campaign(name="Campaign", account_id=account_id)
        elif kind in {"enrollment", "pool"}:
            campaign = Campaign(name="Multi-account campaign")
            lead = Lead(phone="+79995550001")
            db.add_all([campaign, lead])
            db.flush()
            linked = Enrollment(
                campaign_id=campaign.id, lead_id=lead.id, status="stopped",
                account_id=account_id if kind == "enrollment" else None,
                account_ids_json=json.dumps([str(account_id)]) if kind == "pool" else None,
            )
        elif kind == "group":
            linked = GroupOutreach(name="Group campaign", account_id=account_id)
        elif kind == "parser":
            linked = ParseJob(title="Search", keywords="topic", account_id=account_id)
        elif kind == "dialog":
            lead = Lead(phone="+79995550001")
            db.add(lead)
            db.flush()
            linked = DialogState(lead_id=lead.id, account_id=account_id, stage="skipped")
        elif kind == "profile":
            linked = ProfilePack(title="Profile", account_id=account_id)
        elif kind in {"parsed", "joined"}:
            linked = ParsedChat(title="Chat", **{
                "account_id" if kind == "parsed" else "joined_by": account_id,
            })
        elif kind == "outbound":
            linked = OutboundMessage(account_id=account_id, body="History")
        elif kind == "reply":
            linked = Reply(account_id=account_id, phone="+79995550001", text="Reply")
        else:
            linked = GroupSendLog(account_id=account_id, chat_title="Chat")
        db.add(linked)
        db.commit()

    response = client.post(f"/accounts/{account_id}/delete")

    assert response.status_code == 303
    assert "err" in parse_qs(urlsplit(response.headers["location"]).query)
    stop.assert_not_awaited()
    with SessionLocal() as db:
        assert db.get(Account, account_id).label == "Original account"
        replacement = Account(label="New account")
        db.add(replacement)
        db.commit()
        assert replacement.id != account_id


def test_account_without_references_can_be_deleted(client, monkeypatch):
    stop = AsyncMock()
    monkeypatch.setattr(manager, "stop", stop)
    with SessionLocal() as db:
        account = Account(label="Unused account")
        db.add(account)
        db.commit()
        account_id = account.id
    response = client.post(f"/accounts/{account_id}/delete")
    assert response.status_code == 303
    assert "ok" in parse_qs(urlsplit(response.headers["location"]).query)
    stop.assert_awaited_once_with(account_id, logout=True, remove_session=True)
    with SessionLocal() as db:
        assert db.get(Account, account_id) is None


def test_login_accepts_unicode_password_and_rejects_wrong_unicode(monkeypatch):
    monkeypatch.setattr(settings, "panel_password", "пароль🔑")
    with TestClient(app, follow_redirects=False) as client:
        wrong = client.post("/login", data={"password": "неверный пароль"})
        assert wrong.status_code == 200
        assert "Неверный пароль" in wrong.text
        assert client.get("/parser").status_code == 303
        valid = client.post("/login", data={"password": "пароль🔑"})
        assert valid.status_code == 303
        assert valid.headers["location"] == "/"
        assert client.get("/parser").status_code == 200
