from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from telethon.tl.types import Channel, User

from app.db import Base, SessionLocal, init_db
from app.models import CHAT_APPROVED, CHAT_PENDING, CHAT_REJECTED, CHAT_SENT, Account, ParsedChat, ParseJob
from app.services import chat_eval, parser
from app.services.telegram import TelegramManager


@pytest.fixture(autouse=True)
def isolated_state(monkeypatch):
    init_db()
    with SessionLocal() as db:
        for table in reversed(Base.metadata.sorted_tables):
            db.execute(table.delete())
        db.commit()
    monkeypatch.setattr(parser, "SLEEP_BETWEEN_CHATS", 0)
    yield
    parser.state.running = False
    parser._task = None


class HistoryClient:
    def __init__(self, messages):
        self.messages = messages
        self.entity_requests = []
        self.history_requests = []

    def is_connected(self):
        return True

    async def get_entity(self, peer):
        self.entity_requests.append(peer)
        return SimpleNamespace(id=100)

    def iter_messages(self, entity, *, limit):
        self.history_requests.append((entity.id, limit))

        async def iterator():
            for message in self.messages[:limit]:
                yield message

        return iterator()


def message(sender=None, *, age=0, text="Обсуждаем обмен USDT", action=None, date=None):
    return SimpleNamespace(
        message=text,
        sender=sender,
        date=date if date is not None else datetime.now(timezone.utc) - timedelta(days=age),
        action=action,
    )


def history_activity(messages, limit=60):
    manager = TelegramManager()
    client = HistoryClient(messages)
    runtime = manager.runtime(1)
    runtime.client = client
    runtime.status = "connected"
    result = asyncio.run(manager.chat_activity(1, 100, 123, limit=limit))
    return result, client


def test_activity_measures_human_dates_and_unique_authors_without_sender_requests():
    now = datetime.now(timezone.utc)
    entries = [
        message(User(id=1), date=now),
        message(User(id=1), age=1),
        message(User(id=2), age=2),
        message(User(id=3), age=8),
        message(User(id=4, bot=True)),
        message(User(id=5, deleted=True)),
        message(User(id=6), action=object()),
        message(Channel(id=9, title="Mirror", photo=None, date=now)),
        message(None),
        message(User(id=7), text=" "),
    ]
    result, client = history_activity(entries)
    assert result["messages"] == ["Обсуждаем обмен USDT"] * 4
    assert result["latest_message_at"] == now
    assert result["recent_messages"] == 3
    assert result["unique_authors"] == 2
    assert result["sampled_messages"] == 10
    assert result["unidentified_messages"] == 2
    assert len(client.entity_requests) == 1
    assert client.history_requests == [(100, 60)]


def test_activity_handles_naive_timestamps_and_ignores_future_dates():
    now = datetime.now(timezone.utc).replace(microsecond=0)
    result, _ = history_activity([
        message(User(id=1), date=now.replace(tzinfo=None)),
        message(User(id=2), date=now + timedelta(days=2)),
    ])
    assert result["latest_message_at"] == now
    assert result["recent_messages"] == 1
    assert result["unique_authors"] == 1


def test_only_bots_or_unknown_authors_do_not_make_chat_active():
    result, _ = history_activity([message(User(id=1, bot=True)), message(None)])
    assert result["messages"] == []
    assert result["latest_message_at"] is None
    assert result["recent_messages"] == 0
    assert result["unique_authors"] == 0


def test_history_limit_is_bounded():
    result, client = history_activity([message(User(id=1))] * 250, limit=999)
    assert result["sampled_messages"] == 200
    assert client.history_requests == [(100, 200)]


def fresh_activity(**overrides):
    result = {
        "messages": ["Живое обсуждение USDT"] * 6,
        "latest_message_at": datetime.now(timezone.utc),
        "recent_messages": 6,
        "unique_authors": 3,
        "sampled_messages": 6,
        "recent_days": 7,
    }
    result.update(overrides)
    return result


def setup_job(monkeypatch, activity, *, job_options=None, existing_status=None, verified=False, official=False):
    with SessionLocal() as db:
        account = Account(label="parser", status="connected")
        db.add(account)
        db.flush()
        job = ParseJob(title="USDT", keywords="usdt", account_id=account.id,
                       max_rewrites=0, **(job_options or {}))
        db.add(job)
        if existing_status:
            db.add(ParsedChat(chat_id=100, title="Старый чат", status=existing_status))
        db.commit()
        job_id = job.id

    async def search(*args, **kwargs):
        return [{"chat_id": 100, "title": "USDT обмен", "kind": "group",
                 "about": "Обмен и обсуждение", "members": 200, "verified": verified}]

    async def read(*args, **kwargs):
        assert kwargs["recent_days"] == 7
        if isinstance(activity, Exception):
            raise activity
        return activity

    evaluated = []

    async def evaluate(**kwargs):
        evaluated.append(kwargs)
        return {"ok": True, "score": 95, "lang": "ru", "reason": "Высокая оценка",
                "topic": "USDT", "official": official}

    monkeypatch.setattr(parser.manager, "search_chats", search)
    monkeypatch.setattr(parser.manager, "chat_activity", read)
    monkeypatch.setattr(chat_eval, "evaluate_chat", evaluate)
    return job_id, evaluated


def run_job(job_id):
    asyncio.run(parser._parse_job(job_id))
    with SessionLocal() as db:
        chat = db.query(ParsedChat).one()
        job = db.get(ParseJob, job_id)
        return chat, job.saved_total


def test_live_group_passes_and_persists_factual_metrics(monkeypatch):
    activity = fresh_activity()
    job_id, evaluated = setup_job(monkeypatch, activity)
    chat, saved = run_job(job_id)
    assert saved == 1
    assert chat.status == CHAT_PENDING
    assert chat.recent_messages == 6
    assert chat.unique_authors == 3
    assert chat.last_activity_at == activity["latest_message_at"].replace(tzinfo=None)
    assert evaluated[0]["activity"] is activity


@pytest.mark.parametrize("activity,reason", [
    (fresh_activity(latest_message_at=datetime.now(timezone.utc) - timedelta(days=30), recent_messages=0, unique_authors=0), "неактивен"),
    (fresh_activity(recent_messages=4), "Мало сообщений"),
    (fresh_activity(unique_authors=1), "Мало разных авторов"),
    (fresh_activity(messages=[], latest_message_at=None), "Не найдены"),
    (RuntimeError("CHAT_ADMIN_REQUIRED"), "Не удалось проверить активность"),
])
def test_bad_activity_is_rejected_before_high_ai_score(monkeypatch, activity, reason):
    job_id, evaluated = setup_job(monkeypatch, activity, job_options={"min_score": 0})
    chat, saved = run_job(job_id)
    assert saved == 0
    assert chat.status == CHAT_REJECTED
    assert chat.score == 0
    assert reason in chat.reason
    assert evaluated == []


@pytest.mark.parametrize("field,activity", [
    ("max_inactive_days", fresh_activity(latest_message_at=datetime.now(timezone.utc) - timedelta(days=30))),
    ("min_recent_messages", fresh_activity(recent_messages=1)),
    ("min_unique_authors", fresh_activity(unique_authors=1)),
])
def test_zero_disables_individual_threshold(monkeypatch, field, activity):
    job_id, evaluated = setup_job(monkeypatch, activity, job_options={field: 0})
    chat, saved = run_job(job_id)
    assert saved == 1
    assert chat.status == CHAT_PENDING
    assert evaluated


def test_empty_history_still_rejected_when_all_thresholds_disabled(monkeypatch):
    job_id, evaluated = setup_job(monkeypatch, fresh_activity(messages=[], latest_message_at=None),
                                job_options={"max_inactive_days": 0, "min_recent_messages": 0,
                                             "min_unique_authors": 0})
    chat, saved = run_job(job_id)
    assert chat.status == CHAT_REJECTED
    assert saved == 0
    assert evaluated == []


@pytest.mark.parametrize("existing,expected", [(CHAT_APPROVED, CHAT_REJECTED), (CHAT_SENT, CHAT_SENT)])
def test_new_factual_failure_revokes_approval_and_preserves_send_history(monkeypatch, existing, expected):
    job_id, _ = setup_job(monkeypatch, RuntimeError("Cannot read"), existing_status=existing)
    chat, saved = run_job(job_id)
    assert chat.status == expected
    assert chat.score == 0
    assert saved == 0


@pytest.mark.parametrize("verified,official", [(True, False), (False, True)])
def test_official_groups_are_excluded_when_enabled(monkeypatch, verified, official):
    job_id, evaluated = setup_job(monkeypatch, fresh_activity(), verified=verified, official=official)
    chat, saved = run_job(job_id)
    assert chat.status == CHAT_REJECTED
    assert chat.score == 0
    assert saved == 0
    assert len(evaluated) == (0 if verified else 1)


def test_official_filter_can_be_disabled(monkeypatch):
    job_id, evaluated = setup_job(monkeypatch, fresh_activity(), verified=True, official=True,
                                job_options={"exclude_official": False})
    chat, saved = run_job(job_id)
    assert chat.status == CHAT_PENDING
    assert saved == 1
    assert len(evaluated) == 1


def test_failed_ai_does_not_approve_group_with_zero_score_threshold(monkeypatch):
    job_id, _ = setup_job(monkeypatch, fresh_activity(), job_options={"min_score": 0})

    async def failed_evaluation(**kwargs):
        return {"ok": False, "score": 0, "lang": "ru", "reason": "ИИ недоступен"}

    monkeypatch.setattr(chat_eval, "evaluate_chat", failed_evaluation)
    chat, saved = run_job(job_id)
    assert chat.status == CHAT_REJECTED
    assert saved == 0
    assert chat.reason == "ИИ недоступен"
