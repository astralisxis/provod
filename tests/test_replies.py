from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import select

from app.db import Base, SessionLocal, init_db
from app.models import (
    ENROLL_OPTED_OUT,
    ENROLL_PENDING,
    ENROLL_REPLIED,
    LEAD_OPTED_OUT,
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
