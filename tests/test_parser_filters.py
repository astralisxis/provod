from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

from app import db as database
from app.db import Base, SessionLocal, init_db
from app.main import app
from app.models import ParsedChat, ParseJob
from app.services import chat_eval, parser


@pytest.fixture(autouse=True)
def clean_db(monkeypatch):
    init_db()
    with SessionLocal() as db:
        for table in reversed(Base.metadata.sorted_tables):
            db.execute(table.delete())
        db.commit()
    monkeypatch.setattr(parser, "state", parser.ParseState())


@pytest.fixture
def client():
    with TestClient(app, follow_redirects=False) as client:
        assert client.post("/login", data={"password": "test-password"}).status_code == 303
        yield client


def test_new_job_saves_quality_filters_and_explicit_official_toggle(client):
    response = client.post("/parser/jobs", data={
        "keywords": "usdt,tron,trx", "max_inactive_days": "2",
        "min_recent_messages": "20", "min_unique_authors": "8", "exclude_official": "false",
    })
    assert response.status_code == 303
    with SessionLocal() as db:
        job = db.query(ParseJob).one()
        assert job.max_inactive_days == 2
        assert job.min_recent_messages == 20
        assert job.min_unique_authors == 8
        assert not job.exclude_official


def test_existing_job_filters_can_change_and_are_clamped(client):
    with SessionLocal() as db:
        job = ParseJob(title="USDT", keywords="usdt")
        db.add(job)
        db.commit()
        job_id = job.id
    response = client.post(f"/parser/jobs/{job_id}/filters", data={
        "max_inactive_days": "-1", "min_recent_messages": "999", "min_unique_authors": "0",
        "exclude_official": "false",
    })
    assert "ok" in parse_qs(urlsplit(response.headers["location"]).query)
    with SessionLocal() as db:
        job = db.get(ParseJob, job_id)
        assert (job.max_inactive_days, job.min_recent_messages, job.min_unique_authors) == (0, 200, 0)
        assert not job.exclude_official


def test_running_job_filters_cannot_change_mid_run(client):
    with SessionLocal() as db:
        job = ParseJob(title="USDT", keywords="usdt")
        db.add(job)
        db.commit()
        job_id = job.id
    parser.state.running = True
    parser.state.job_id = job_id
    response = client.post(f"/parser/jobs/{job_id}/filters", data={"max_inactive_days": "1"})
    assert "err" in parse_qs(urlsplit(response.headers["location"]).query)
    with SessionLocal() as db:
        assert db.get(ParseJob, job_id).max_inactive_days == 7
    parser.state.running = False


def test_activity_metrics_are_shown_with_sample_qualification(client):
    with SessionLocal() as db:
        job = ParseJob(title="USDT", keywords="usdt")
        db.add(job)
        db.flush()
        db.add(ParsedChat(job_id=job.id, title="Живой чат", recent_messages=23,
                          unique_authors=9, last_activity_at=datetime(2026, 12, 10, 12)))
        db.commit()
        job_id = job.id
    response = client.get(f"/parser?job_id={job_id}")
    assert response.status_code == 200
    assert "23 сообщений · 9 авторов за 7 дн. в выборке" in response.text
    assert f'action="/parser/jobs/{job_id}/filters"' in response.text


def test_existing_database_gains_filter_defaults_and_activity_columns(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{(tmp_path / 'legacy.db').as_posix()}")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE parse_jobs (id INTEGER PRIMARY KEY)"))
        conn.execute(text("CREATE TABLE parsed_chats (id INTEGER PRIMARY KEY)"))
        conn.execute(text("INSERT INTO parse_jobs (id) VALUES (5)"))
        conn.execute(text("INSERT INTO parsed_chats (id) VALUES (6)"))
    monkeypatch.setattr(database, "engine", engine)
    database._migrate_schema()
    database._migrate_schema()
    with engine.connect() as conn:
        job = conn.execute(text("SELECT * FROM parse_jobs")).mappings().one()
        chat = conn.execute(text("SELECT * FROM parsed_chats")).mappings().one()
        assert dict(job) == {"id": 5, "max_inactive_days": 7, "min_recent_messages": 5,
                             "min_unique_authors": 3, "exclude_official": 1}
        assert dict(chat) == {"id": 6, "source": "parser", "last_activity_at": None, "recent_messages": 0, "unique_authors": 0}
    engine.dispose()


@pytest.mark.parametrize("official,expected", [(True, True), (False, False), ("true", False), (None, False)])
def test_ai_receives_real_activity_and_requires_boolean_official(monkeypatch, official, expected):
    monkeypatch.setattr(chat_eval.ai, "configured", lambda: True)
    latest = datetime(2026, 12, 10, 12, tzinfo=timezone.utc)

    async def complete(messages, **kwargs):
        payload = json.loads(messages[1]["content"])
        assert payload["activity"]["latest_message_at"] == latest.isoformat()
        assert payload["activity"]["unique_authors"] == 8
        assert payload["activity"]["recent_messages"] == 40
        return SimpleNamespace(ok=True, as_json=lambda: {"lang": "ru", "score": 80,
                                "topic": "TRON", "reason": "Обсуждение", "official": official})

    monkeypatch.setattr(chat_eval.ai, "complete", complete)
    result = asyncio.run(chat_eval.evaluate_chat(
        title="TRON", about="Обсуждение", messages=["Обмен USDT"], keywords="usdt",
        activity={"latest_message_at": latest, "unique_authors": 8, "recent_messages": 40},
    ))
    assert result["official"] is expected
