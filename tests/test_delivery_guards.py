from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest
from sqlalchemy import create_engine, inspect, select, text

from app import db as database
from app.db import Base, SessionLocal, init_db
from app.models import (
    CHAT_APPROVED, CHAT_SENT, ENROLL_DONE, ENROLL_PENDING, GROUP_ACTIVE,
    GROUP_SEND_FAILED, Account, Campaign, CampaignStep, Enrollment,
    GroupOutreach, GroupSendLog, Lead, OutboundMessage, ParsedChat, Template,
)
from app.services import broadcast, group_sender
from app.services.scheduler import Scheduler
from app.services.store import set_bool
from app.services.telegram import manager
from app.utils import utcnow


@pytest.fixture(autouse=True)
def isolated_delivery():
    init_db()
    with SessionLocal() as db:
        for table in reversed(Base.metadata.sorted_tables):
            db.execute(table.delete())
        db.commit()
    group_sender._next_at.clear()
    yield
    manager._runtimes.clear()
    group_sender._next_at.clear()


def seed_campaign():
    with SessionLocal() as db:
        selected = Account(label="selected", daily_limit=20)
        spare = Account(label="not selected", daily_limit=20)
        template = Template(name="hello", body="Привет!")
        db.add_all([selected, spare, template])
        db.flush()
        campaign = Campaign(name="campaign", status="active", daily_limit=100)
        db.add(campaign)
        db.flush()
        db.add(CampaignStep(campaign_id=campaign.id, position=1, template_id=template.id))
        db.add(Lead(phone="+79990000001"))
        db.commit()
        return campaign.id, selected.id, spare.id


def patch_personal_send(monkeypatch, connected):
    sent = []

    async def send(account_id, phone, body):
        sent.append(account_id)
        return 1

    monkeypatch.setattr(manager, "is_connected", lambda account_id: account_id in connected)
    monkeypatch.setattr(manager, "send_text", send)
    monkeypatch.setattr(manager, "cooldown_left", lambda _id: 0)
    monkeypatch.setattr(manager, "set_cooldown", lambda *_args: None)
    return sent


def test_queue_never_uses_an_unselected_connected_account(monkeypatch):
    campaign_id, selected_id, spare_id = seed_campaign()
    sent = patch_personal_send(monkeypatch, {spare_id})
    broadcast.create_queue(campaign_id, 1, [selected_id])
    asyncio.run(Scheduler().tick())

    assert sent == []
    with SessionLocal() as db:
        enrollment = db.scalar(select(Enrollment))
        assert enrollment.status == ENROLL_PENDING
        assert enrollment.account_id == selected_id
        # A different account being online must not defer the selected account
        # until tomorrow: its reconnect is checked again in a few minutes.
        assert enrollment.next_run_at < utcnow() + timedelta(minutes=3)


def test_retry_keeps_the_selected_pool(monkeypatch):
    campaign_id, selected_id, spare_id = seed_campaign()
    broadcast.create_queue(campaign_id, 1, [selected_id])
    with SessionLocal() as db:
        enrollment_id = db.scalar(select(Enrollment.id))

    asyncio.run(Scheduler()._handle_failure(enrollment_id, "temporary error", account_id=selected_id))
    sent = patch_personal_send(monkeypatch, {spare_id})
    asyncio.run(Scheduler().process(enrollment_id))
    assert sent == []


def test_pool_allows_fallback_to_another_selected_account(monkeypatch):
    campaign_id, selected_id, spare_id = seed_campaign()
    broadcast.create_queue(campaign_id, 1, [selected_id, spare_id])
    with SessionLocal() as db:
        enrollment = db.scalar(select(Enrollment))
        enrollment.account_id = selected_id
        db.commit()
        enrollment_id = enrollment.id
    sent = patch_personal_send(monkeypatch, {spare_id})
    asyncio.run(Scheduler().process(enrollment_id))
    assert sent == [spare_id]
    with SessionLocal() as db:
        assert db.get(Enrollment, enrollment_id).status == ENROLL_DONE


def test_legacy_queue_keeps_existing_fallback(monkeypatch):
    campaign_id, selected_id, spare_id = seed_campaign()
    with SessionLocal() as db:
        enrollment = Enrollment(campaign_id=campaign_id, lead_id=db.scalar(select(Lead.id)),
                                account_id=selected_id, next_run_at=utcnow())
        db.add(enrollment)
        db.commit()
        enrollment_id = enrollment.id
    sent = patch_personal_send(monkeypatch, {spare_id})
    asyncio.run(Scheduler().process(enrollment_id))
    assert sent == [spare_id]


def test_account_pool_migrates_existing_queue_without_stopping_it(tmp_path, monkeypatch):
    legacy_engine = create_engine("sqlite:///" + str(tmp_path / "legacy.sqlite"))
    with legacy_engine.begin() as conn:
        conn.execute(text("CREATE TABLE enrollments (id INTEGER PRIMARY KEY, account_id INTEGER, status TEXT, next_run_at DATETIME)"))
        conn.execute(text("INSERT INTO enrollments (id, account_id, status) VALUES (1, 9, 'pending')"))
    monkeypatch.setattr(database, "engine", legacy_engine)
    database._migrate_schema()
    database._migrate_schema()
    assert "account_ids_json" in {column["name"] for column in inspect(legacy_engine).get_columns("enrollments")}
    with legacy_engine.connect() as conn:
        assert conn.execute(text("SELECT status, account_ids_json FROM enrollments")).one() == ("pending", None)
    legacy_engine.dispose()


def seed_groups(*, auto_join=False):
    with SessionLocal() as db:
        account = Account(label="sender")
        template = Template(name="hello", body="Привет!")
        db.add_all([account, template])
        db.flush()
        outreach = GroupOutreach(name="groups", account_id=account.id,
                                 template_id=template.id, status=GROUP_ACTIVE,
                                 min_score=0, auto_join=auto_join, translate_fallback=False)
        bad = ParsedChat(chat_id=100, title="first", lang="ru", score=90, status=CHAT_APPROVED)
        good = ParsedChat(chat_id=200, title="second", lang="ru", score=80, status=CHAT_APPROVED)
        db.add_all([outreach, bad, good])
        db.commit()
        return outreach, bad.id, good.id


@pytest.mark.parametrize("failure", ["translation", "join", "send"])
def test_group_error_does_not_block_the_following_chat(monkeypatch, failure):
    outreach, bad_id, good_id = seed_groups(auto_join=failure == "join")
    sent = []

    async def send(_account, chat_id, _access, _body):
        if failure == "send" and chat_id == 100:
            raise RuntimeError("temporary send error")
        sent.append(chat_id)
        return 1

    async def join(_account, chat_id, _access):
        if chat_id == 100:
            raise RuntimeError("cannot join yet")
        return True

    if failure == "translation":
        with SessionLocal() as db:
            db.get(ParsedChat, bad_id).lang = "de"
            db.commit()
    monkeypatch.setattr(manager, "is_connected", lambda _id: True)
    monkeypatch.setattr(manager, "send_chat_text", send)
    monkeypatch.setattr(manager, "join_chat", join)
    assert asyncio.run(group_sender._process_one(outreach)) is False
    assert asyncio.run(group_sender._process_one(outreach)) is True
    assert sent == [200]
    with SessionLocal() as db:
        assert db.get(ParsedChat, good_id).status == CHAT_SENT
        assert db.get(ParsedChat, bad_id).status == CHAT_APPROVED
        assert db.query(GroupSendLog).filter_by(chat_pk=bad_id).count() == 1


def test_group_retry_waits_and_survives_restart(monkeypatch):
    outreach, bad_id, good_id = seed_groups()
    with SessionLocal() as db:
        db.get(ParsedChat, good_id).status = CHAT_SENT
        db.add(GroupSendLog(outreach_id=outreach.id, chat_pk=bad_id,
                            chat_title="first", status=GROUP_SEND_FAILED))
        db.commit()
    sent = []

    async def send(*args):
        sent.append(args[1])
        return 1

    monkeypatch.setattr(manager, "is_connected", lambda _id: True)
    monkeypatch.setattr(manager, "send_chat_text", send)
    assert asyncio.run(group_sender._process_one(outreach)) is False
    assert sent == []
    with SessionLocal() as db:
        assert db.get(GroupOutreach, outreach.id).status == GROUP_ACTIVE
        db.query(GroupSendLog).update({GroupSendLog.created_at: utcnow() - timedelta(hours=1)})
        db.commit()
    assert asyncio.run(group_sender._process_one(outreach)) is True
    assert sent == [100]


def test_global_stop_blocks_both_queues(monkeypatch):
    campaign_id, selected_id, _spare_id = seed_campaign()
    personal = patch_personal_send(monkeypatch, {selected_id})
    broadcast.create_queue(campaign_id, 1, [selected_id])
    outreach, _bad_id, _good_id = seed_groups()
    group = []

    async def send_group(*args):
        group.append(args)
        return 1

    monkeypatch.setattr(manager, "is_connected", lambda _id: True)
    monkeypatch.setattr(manager, "send_chat_text", send_group)
    set_bool("autosend_enabled", False)
    asyncio.run(Scheduler().tick())
    asyncio.run(group_sender.tick())
    assert personal == []
    assert group == []
    with SessionLocal() as db:
        assert db.get(GroupOutreach, outreach.id).status == GROUP_ACTIVE


def test_stop_during_translation_prevents_group_send(monkeypatch):
    outreach, _bad_id, _good_id = seed_groups()
    sent = []

    def translate(*_args):
        set_bool("autosend_enabled", False)
        return "Привет!", "base"

    async def send(*args):
        sent.append(args)
        return 1

    monkeypatch.setattr(manager, "is_connected", lambda _id: True)
    monkeypatch.setattr(group_sender, "body_for_lang", translate)
    monkeypatch.setattr(manager, "send_chat_text", send)
    assert asyncio.run(group_sender._process_one(outreach)) is False
    assert sent == []


def test_reply_during_failed_send_does_not_requeue_the_lead(monkeypatch):
    campaign_id, selected_id, _spare_id = seed_campaign()
    broadcast.create_queue(campaign_id, 1, [selected_id])

    async def interrupted_send(*_args):
        # The incoming handler pauses a conversation while Telegram's send
        # request is still pending and ultimately fails.
        with SessionLocal() as db:
            enrollment = db.scalar(select(Enrollment))
            enrollment.status = "replied"
            enrollment.stopped_reason = "получен ответ"
            enrollment.next_run_at = None
            db.commit()
        raise RuntimeError("network error")

    monkeypatch.setattr(manager, "is_connected", lambda _id: True)
    monkeypatch.setattr(manager, "cooldown_left", lambda _id: 0)
    monkeypatch.setattr(manager, "send_text", interrupted_send)
    asyncio.run(Scheduler().tick())
    with SessionLocal() as db:
        enrollment = db.scalar(select(Enrollment))
        assert enrollment.status == "replied"
        assert enrollment.stopped_reason == "получен ответ"
        assert enrollment.next_run_at is None
        assert db.scalar(select(OutboundMessage)).status == "failed"


def test_stop_during_personal_tick_prevents_the_following_send(monkeypatch):
    campaign_id, selected_id, _spare_id = seed_campaign()
    with SessionLocal() as db:
        db.add(Lead(phone="+79990000002"))
        db.commit()
    broadcast.create_queue(campaign_id, 1, [selected_id])
    sent = []

    async def send(account_id, phone, _body):
        sent.append(phone)
        set_bool("autosend_enabled", False)
        return 1

    monkeypatch.setattr(manager, "is_connected", lambda _id: True)
    monkeypatch.setattr(manager, "cooldown_left", lambda _id: 0)
    monkeypatch.setattr(manager, "set_cooldown", lambda *_args: None)
    monkeypatch.setattr(manager, "send_text", send)
    asyncio.run(Scheduler().tick())
    assert len(sent) == 1
    with SessionLocal() as db:
        assert db.query(Enrollment).filter_by(status=ENROLL_PENDING).count() == 1


def test_group_sender_joins_with_its_own_account(monkeypatch):
    outreach, bad_id, good_id = seed_groups(auto_join=True)
    with SessionLocal() as db:
        chat = db.get(ParsedChat, bad_id)
        chat.joined = True
        chat.joined_by = outreach.account_id + 10
        db.get(ParsedChat, good_id).status = CHAT_SENT
        db.commit()
    joined = []

    async def join(account_id, chat_id, _access):
        joined.append((account_id, chat_id))
        return True

    async def send(*_args):
        return 1

    monkeypatch.setattr(manager, "is_connected", lambda _id: True)
    monkeypatch.setattr(manager, "join_chat", join)
    monkeypatch.setattr(manager, "send_chat_text", send)
    assert asyncio.run(group_sender._process_one(outreach)) is True
    assert joined == [(outreach.account_id, 100)]


@pytest.mark.parametrize("phase", ["translation", "join"])
@pytest.mark.parametrize("change", ["pause", "delete"])
def test_group_campaign_change_during_preparation_prevents_send(monkeypatch, phase, change):
    outreach, _bad_id, _good_id = seed_groups(auto_join=True)
    joined = []
    sent = []

    def stop_campaign():
        with SessionLocal() as db:
            current = db.get(GroupOutreach, outreach.id)
            if change == "delete":
                db.delete(current)
            else:
                current.status = "paused"
            db.commit()

    def translate(*_args):
        if phase == "translation":
            stop_campaign()
        return "Привет!", "base"

    async def join(*args):
        joined.append(args)
        if phase == "join":
            stop_campaign()
        return True

    async def send(*args):
        sent.append(args)
        return 1

    monkeypatch.setattr(manager, "is_connected", lambda _id: True)
    monkeypatch.setattr(group_sender, "body_for_lang", translate)
    monkeypatch.setattr(manager, "join_chat", join)
    monkeypatch.setattr(manager, "send_chat_text", send)
    assert asyncio.run(group_sender._process_one(outreach)) is False
    assert sent == []
    if phase == "translation":
        assert joined == []
    assert group_sender.state.running is False


@pytest.mark.parametrize("result", ["sent", "failed", "stopped"])
def test_group_running_flag_clears_after_every_result(monkeypatch, result):
    outreach, _bad_id, _good_id = seed_groups(auto_join=True)
    group_sender.state.running = False
    sent = []

    async def join(*_args):
        if result == "stopped":
            set_bool("autosend_enabled", False)
        return True

    async def send(*args):
        sent.append(args)
        if result == "failed":
            raise RuntimeError("network error")
        return 1

    monkeypatch.setattr(manager, "is_connected", lambda _id: True)
    monkeypatch.setattr(manager, "join_chat", join)
    monkeypatch.setattr(manager, "send_chat_text", send)
    assert asyncio.run(group_sender._process_one(outreach)) is (result == "sent")
    if result == "stopped":
        assert sent == []
    assert group_sender.state.running is False


def test_group_sender_resolves_access_hash_for_its_own_account(monkeypatch):
    outreach, chat_pk, other_pk = seed_groups(auto_join=True)
    with SessionLocal() as db:
        chat = db.get(ParsedChat, chat_pk)
        chat.username = "public_group"
        chat.account_id = outreach.account_id + 100
        chat.access_hash = 111
        db.get(ParsedChat, other_pk).status = CHAT_SENT
        db.commit()
    resolved = []
    used = []

    async def resolve(account_id, chat_id, username):
        resolved.append((account_id, chat_id, username))
        return 222

    async def join(_account_id, _chat_id, access_hash):
        used.append(("join", access_hash))
        return True

    async def send(_account_id, _chat_id, access_hash, _text):
        used.append(("send", access_hash))
        return 1

    monkeypatch.setattr(manager, "is_connected", lambda _id: True)
    monkeypatch.setattr(manager, "chat_access_hash", resolve)
    monkeypatch.setattr(manager, "join_chat", join)
    monkeypatch.setattr(manager, "send_chat_text", send)
    assert asyncio.run(group_sender._process_one(outreach)) is True
    assert resolved == [(outreach.account_id, 100, "public_group")]
    assert used == [("join", 222), ("send", 222)]
    with SessionLocal() as db:
        assert db.get(ParsedChat, chat_pk).access_hash == 111


@pytest.mark.parametrize("result", ["error", "pause"])
def test_group_sender_handles_access_hash_resolution_failure_or_stop(monkeypatch, result):
    outreach, chat_pk, other_pk = seed_groups(auto_join=True)
    with SessionLocal() as db:
        chat = db.get(ParsedChat, chat_pk)
        chat.username = "public_group"
        chat.account_id = outreach.account_id + 100
        db.get(ParsedChat, other_pk).status = CHAT_SENT
        db.commit()
    sent = []

    async def resolve(*_args):
        if result == "error":
            raise RuntimeError("username changed")
        set_bool("autosend_enabled", False)
        return 222

    async def send(*args):
        sent.append(args)
        return 1

    monkeypatch.setattr(manager, "is_connected", lambda _id: True)
    monkeypatch.setattr(manager, "chat_access_hash", resolve)
    monkeypatch.setattr(manager, "join_chat", send)
    monkeypatch.setattr(manager, "send_chat_text", send)
    assert asyncio.run(group_sender._process_one(outreach)) is False
    assert sent == []
    with SessionLocal() as db:
        errors = db.query(GroupSendLog).filter_by(chat_pk=chat_pk).all()
        if result == "error":
            assert len(errors) == 1
            assert "username changed" in errors[0].error
        else:
            assert errors == []
