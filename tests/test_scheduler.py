from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import select

from app.db import Base, SessionLocal, engine, init_db
from app.models import (
    CAMPAIGN_ACTIVE,
    ENROLL_DONE,
    ENROLL_FAILED,
    ENROLL_PENDING,
    LEAD_FAILED,
    LEAD_IN_WORK,
    Account,
    Campaign,
    CampaignStep,
    Enrollment,
    Lead,
    OutboundMessage,
    Template,
)
from app.services.scheduler import Scheduler
from app.services.telegram import manager
from app.utils import utcnow


@pytest.fixture(autouse=True)
def clean_db():
    init_db()
    with SessionLocal() as db:
        for table in reversed(Base.metadata.sorted_tables):
            db.execute(table.delete())
        db.commit()
    yield


def _seed(steps: int = 2):
    with SessionLocal() as db:
        account = Account(label="test", daily_limit=100)
        db.add(account)
        db.flush()

        template = Template(name="t", body="Привет, {{name}}!")
        db.add(template)
        db.flush()

        campaign = Campaign(
            name="campaign",
            account_id=account.id,
            status=CAMPAIGN_ACTIVE,
            window_start="00:00",
            window_end="23:59",
            daily_limit=100,
            jitter_min=0,
            jitter_max=0,
        )
        db.add(campaign)
        db.flush()

        for position in range(1, steps + 1):
            db.add(
                CampaignStep(
                    campaign_id=campaign.id,
                    position=position,
                    delay_minutes=0,
                    template_id=template.id,
                )
            )

        lead = Lead(phone="+79991234567", name="Иван", status=LEAD_IN_WORK)
        db.add(lead)
        db.flush()

        enrollment = Enrollment(
            campaign_id=campaign.id,
            lead_id=lead.id,
            status=ENROLL_PENDING,
            current_step=1,
            next_run_at=utcnow(),
        )
        db.add(enrollment)
        db.commit()
        return account.id, campaign.id, lead.id, enrollment.id


def _patch_success(monkeypatch, sent: list):
    async def fake_send(account_id, phone, text):
        sent.append((account_id, phone, text))
        return "wamid-1"

    monkeypatch.setattr(manager, "is_connected", lambda account_id: True)
    monkeypatch.setattr(manager, "send_text", fake_send)
    monkeypatch.setattr(manager, "cooldown_left", lambda account_id: 0.0)
    monkeypatch.setattr(manager, "set_cooldown", lambda account_id, seconds: None)


def test_step_sent_marks_enrollment_done(monkeypatch):
    """Шаг отправляется вручную и не переходит к следующему автоматически."""
    sent: list = []
    _patch_success(monkeypatch, sent)
    _account_id, _campaign_id, _lead_id, enrollment_id = _seed(steps=2)

    asyncio.run(Scheduler().process(enrollment_id))
    with SessionLocal() as db:
        enrollment = db.get(Enrollment, enrollment_id)
        assert enrollment.current_step == 1
        assert enrollment.status == ENROLL_DONE
        assert enrollment.next_run_at is None
        messages = db.scalars(select(OutboundMessage)).all()
        assert len(messages) == 1
        assert messages[0].status == "sent"
        assert messages[0].step_position == 1
        assert messages[0].body == "Привет, Иван!"

    # Повторный тик ничего не отправляет: очередь по этому лиду закрыта.
    asyncio.run(Scheduler().process(enrollment_id))
    with SessionLocal() as db:
        assert len(db.scalars(select(OutboundMessage)).all()) == 1
        assert db.scalar(select(OutboundMessage).where(OutboundMessage.step_position == 2)) is None

    assert len(sent) == 1


def test_mix_templates_choose_random(monkeypatch):
    sent: list = []
    _patch_success(monkeypatch, sent)
    _account_id, _campaign_id, _lead_id, enrollment_id = _seed(steps=1)

    with SessionLocal() as db:
        step = db.scalar(select(CampaignStep))
        second = Template(name="t2", body="Второй, {{name}}!")
        db.add(second)
        db.flush()
        step.mix_templates = [step.template, second]
        db.commit()

    monkeypatch.setattr(
        "app.services.scheduler.random.choice", lambda items: items[-1]
    )
    asyncio.run(Scheduler().process(enrollment_id))

    with SessionLocal() as db:
        message = db.scalar(select(OutboundMessage))
        assert message is not None
        assert message.body == "Второй, Иван!"


def test_unreachable_number_marks_lead_failed(monkeypatch):
    async def failing_send(account_id, phone, text):
        raise RuntimeError("not on telegram")

    monkeypatch.setattr(manager, "is_connected", lambda account_id: True)
    monkeypatch.setattr(manager, "send_text", failing_send)
    monkeypatch.setattr(manager, "cooldown_left", lambda account_id: 0.0)

    _account_id, _campaign_id, lead_id, enrollment_id = _seed(steps=1)
    asyncio.run(Scheduler().process(enrollment_id))

    with SessionLocal() as db:
        lead = db.get(Lead, lead_id)
        enrollment = db.get(Enrollment, enrollment_id)
        failed = db.scalar(select(OutboundMessage))
        assert lead.status == LEAD_FAILED
        assert enrollment.status == ENROLL_FAILED
        assert failed is not None and failed.status == "failed"


def test_privacy_error_keeps_lead_working(monkeypatch):
    """Приватность — не повод считать, что номера нет в Telegram."""

    async def failing_send(account_id, phone, text):
        raise RuntimeError("UserPrivacyRestrictedError: privacy")

    monkeypatch.setattr(manager, "is_connected", lambda account_id: True)
    monkeypatch.setattr(manager, "send_text", failing_send)
    monkeypatch.setattr(manager, "cooldown_left", lambda account_id: 0.0)

    _account_id, _campaign_id, lead_id, enrollment_id = _seed(steps=1)
    asyncio.run(Scheduler().process(enrollment_id))

    with SessionLocal() as db:
        lead = db.get(Lead, lead_id)
        enrollment = db.get(Enrollment, enrollment_id)
        assert lead.status != LEAD_FAILED
        assert enrollment.status == ENROLL_PENDING


def test_paused_campaign_is_skipped(monkeypatch):
    sent: list = []
    _patch_success(monkeypatch, sent)
    _account_id, campaign_id, _lead_id, enrollment_id = _seed(steps=1)

    with SessionLocal() as db:
        campaign = db.get(Campaign, campaign_id)
        campaign.status = "paused"
        db.commit()

    asyncio.run(Scheduler().process(enrollment_id))

    with SessionLocal() as db:
        enrollment = db.get(Enrollment, enrollment_id)
        assert enrollment.status == ENROLL_PENDING
        assert db.scalar(select(OutboundMessage)) is None
    assert sent == []


def test_opted_out_lead_is_not_messaged(monkeypatch):
    sent: list = []
    _patch_success(monkeypatch, sent)
    _account_id, _campaign_id, lead_id, enrollment_id = _seed(steps=1)

    with SessionLocal() as db:
        lead = db.get(Lead, lead_id)
        lead.status = "opted_out"
        db.commit()

    asyncio.run(Scheduler().process(enrollment_id))

    with SessionLocal() as db:
        enrollment = db.get(Enrollment, enrollment_id)
        assert enrollment.status == ENROLL_DONE
        assert db.scalar(select(OutboundMessage)) is None
    assert sent == []
