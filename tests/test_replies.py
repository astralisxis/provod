from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.db import Base, SessionLocal, init_db
from app.models import (
    ENROLL_OPTED_OUT,
    ENROLL_PENDING,
    ENROLL_REPLIED,
    LEAD_OPTED_OUT,
    LEAD_REPLIED,
    Account,
    Campaign,
    CampaignStep,
    Enrollment,
    Lead,
    Reply,
    Template,
)
from app.services.telegram import AccountRuntime, manager
from app.utils import utcnow


@pytest.fixture(autouse=True)
def clean_db():
    init_db()
    with SessionLocal() as db:
        for table in reversed(Base.metadata.sorted_tables):
            db.execute(table.delete())
        db.commit()
    yield


def _seed() -> tuple[int, int]:
    with SessionLocal() as db:
        account = Account(label="a")
        db.add(account)
        db.flush()
        template = Template(name="t", body="Привет")
        db.add(template)
        db.flush()
        campaign = Campaign(name="c", account_id=account.id, status="active")
        db.add(campaign)
        db.flush()
        db.add(CampaignStep(campaign_id=campaign.id, position=1, template_id=template.id))
        lead = Lead(phone="+79991234567", name="Иван")
        db.add(lead)
        db.flush()
        db.add(
            Enrollment(
                campaign_id=campaign.id,
                lead_id=lead.id,
                status=ENROLL_PENDING,
                current_step=1,
                next_run_at=utcnow(),
            )
        )
        db.commit()
        return account.id, lead.id


def test_reply_is_saved_and_stops_chain():
    account_id, _lead_id = _seed()
    runtime = AccountRuntime(account_id=account_id, status="connected")

    asyncio.run(
        manager._handle_incoming(
            runtime,
            sender_id=1001,
            phone="+79991234567",
            text="привет",
            pushname="Иван",
            username=None,
        )
    )

    with SessionLocal() as db:
        reply = db.scalar(select(Reply))
        enrollment = db.scalar(select(Enrollment))
        assert reply is not None and reply.text == "привет"
        assert enrollment.status == ENROLL_REPLIED
        assert enrollment.next_run_at is None


def test_stop_word_opts_out_lead():
    account_id, lead_id = _seed()
    runtime = AccountRuntime(account_id=account_id, status="connected")

    asyncio.run(
        manager._handle_incoming(
            runtime,
            sender_id=1001,
            phone="+79991234567",
            text="стоп",
            pushname="Иван",
            username=None,
        )
    )

    with SessionLocal() as db:
        lead = db.get(Lead, lead_id)
        enrollment = db.scalar(select(Enrollment))
        assert lead.status == LEAD_OPTED_OUT
        assert enrollment.status == ENROLL_OPTED_OUT


@pytest.mark.parametrize("username", [None, "new_lead"])
def test_hidden_phone_incoming_is_saved_and_scheduled(monkeypatch, username):
    from app.services import ai_dialog

    scheduled = []
    monkeypatch.setattr(ai_dialog, "schedule", lambda *args, **kwargs: scheduled.append(args))
    runtime = AccountRuntime(account_id=1)
    asyncio.run(manager._handle_incoming(
        runtime, sender_id=8646306185, phone=None, text="Здравствуйте, интересует предложение",
        pushname="Иван", username=username,
        sender=SimpleNamespace(id=8646306185, access_hash=12345),
    ))

    with SessionLocal() as db:
        lead = db.scalar(select(Lead))
        reply = db.scalar(select(Reply))
        assert lead.phone == "tg:8646306185"
        assert lead.tg_user_id == 8646306185
        assert lead.tg_access_hash == 12345
        assert lead.tg_access_account_id == 1
        assert lead.tg_username == username
        assert lead.status == LEAD_REPLIED
        assert reply.lead_id == lead.id
        assert reply.phone == lead.phone
        assert reply.account_id == 1
    assert scheduled == [(1, "tg:8646306185", "Здравствуйте, интересует предложение", "Иван")]


@pytest.mark.parametrize("phones", [(None, "+79991234567"), ("+79991234567", None)])
def test_phone_visibility_change_does_not_duplicate_lead(monkeypatch, phones):
    from app.services import ai_dialog

    monkeypatch.setattr(ai_dialog, "schedule", lambda *args, **kwargs: None)
    for phone in phones:
        asyncio.run(manager._handle_incoming(
            AccountRuntime(account_id=1), sender_id=1001, phone=phone,
            text="Уточните условия", pushname="Иван", username=None,
        ))
    with SessionLocal() as db:
        leads = db.scalars(select(Lead)).all()
        replies = db.scalars(select(Reply)).all()
        assert len(leads) == 1
        assert len(replies) == 2
        assert all(reply.lead_id == leads[0].id for reply in replies)
        assert all(reply.phone == leads[0].phone for reply in replies)


def test_hidden_phone_stop_is_saved_without_ai_reply(monkeypatch):
    from app.services import ai_dialog

    def fail_schedule(*args, **kwargs):
        pytest.fail("Отказ не должен запускать ИИ")

    monkeypatch.setattr(ai_dialog, "schedule", fail_schedule)
    asyncio.run(manager._handle_incoming(
        AccountRuntime(account_id=1), sender_id=1001, phone=None,
        text="стоп", pushname="Иван", username=None,
        input_chat=SimpleNamespace(user_id=1001, access_hash=345),
    ))
    with SessionLocal() as db:
        lead = db.scalar(select(Lead))
        assert lead.status == LEAD_OPTED_OUT
        assert lead.tg_access_hash == 345
        assert db.scalar(select(Reply)).text == "стоп"


@pytest.mark.parametrize("sender_id,sender", [
    (777000, None), (1001, SimpleNamespace(bot=True)), (1001, SimpleNamespace(is_self=True)),
])
def test_service_and_bot_messages_do_not_become_leads(sender_id, sender):
    asyncio.run(manager._handle_incoming(
        AccountRuntime(account_id=1), sender_id=sender_id, phone=None,
        text="служебное сообщение", pushname="", username=None, sender=sender,
    ))
    with SessionLocal() as db:
        assert db.scalar(select(Lead)) is None
        assert db.scalar(select(Reply)) is None


def test_phone_already_bound_to_another_user_is_not_reassigned(monkeypatch):
    from app.services import ai_dialog

    monkeypatch.setattr(ai_dialog, "schedule", lambda *args, **kwargs: None)
    with SessionLocal() as db:
        db.add(Lead(phone="+79991234567", tg_user_id=2002))
        db.commit()
    asyncio.run(manager._handle_incoming(
        AccountRuntime(account_id=1), sender_id=1001, phone="+79991234567",
        text="Здравствуйте", pushname="Иван", username=None,
    ))
    with SessionLocal() as db:
        old = db.scalar(select(Lead).where(Lead.phone == "+79991234567"))
        new = db.scalar(select(Lead).where(Lead.phone == "tg:1001"))
        assert old.tg_user_id == 2002
        assert new.tg_user_id == 1001
        assert db.scalar(select(Reply)).lead_id == new.id
