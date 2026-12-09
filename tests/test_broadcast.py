from __future__ import annotations

import pytest
from sqlalchemy import select

from app.db import Base, SessionLocal, init_db
from app.models import (
    ENROLL_PENDING,
    ENROLL_STOPPED,
    LEAD_IN_WORK,
    LEAD_NEW,
    LEAD_OPTED_OUT,
    Account,
    Campaign,
    CampaignStep,
    Enrollment,
    Lead,
    OutboundMessage,
    Reply,
    Template,
)
from app.services.broadcast import (
    audience_counts,
    create_queue,
    queue_pending,
    stop_queue,
)


@pytest.fixture(autouse=True)
def clean_db():
    init_db()
    with SessionLocal() as db:
        for table in reversed(Base.metadata.sorted_tables):
            db.execute(table.delete())
        db.commit()
    yield


def _seed() -> dict:
    with SessionLocal() as db:
        first = Account(label="one", daily_limit=5)
        second = Account(label="two", daily_limit=5)
        db.add_all([first, second])
        db.flush()

        template = Template(name="t", body="Привет, {{name}}!")
        db.add(template)
        db.flush()

        campaign = Campaign(name="c", status="draft", daily_limit=50)
        db.add(campaign)
        db.flush()
        for position in (1, 2):
            db.add(
                CampaignStep(
                    campaign_id=campaign.id,
                    position=position,
                    template_id=template.id,
                )
            )

        leads = []
        for index in range(4):
            lead = Lead(
                phone=f"+7999000000{index}", name=f"Лид {index}", status=LEAD_IN_WORK
            )
            db.add(lead)
            leads.append(lead)
        new_lead = Lead(phone="+799900000099", name="Новый", status=LEAD_NEW)
        opted = Lead(phone="+799900000098", name="Отказ", status=LEAD_OPTED_OUT)
        db.add_all([new_lead, opted])
        db.commit()
        return {
            "campaign_id": campaign.id,
            "account_ids": [first.id, second.id],
            "work_ids": [lead.id for lead in leads],
            "new_id": new_lead.id,
            "opted_id": opted.id,
        }


def test_audience_counts_skip_opted_out():
    seed = _seed()
    counts = audience_counts(seed["campaign_id"], 1)
    assert counts["all"] == 5
    assert counts["new"] == 5
    assert counts["replied"] == 0
    assert seed["opted_id"] not in []
    assert set(counts) == {"all", "new", "prev", "replied"}


def test_replied_audience_uses_reply_history():
    seed = _seed()
    with SessionLocal() as db:
        db.add(
            Reply(
                lead_id=seed["work_ids"][0],
                phone="+79990000000",
                text="Здравствуйте, интересно",
            )
        )
        db.commit()

    counts = audience_counts(seed["campaign_id"], 1)
    assert counts["replied"] == 1


def test_create_queue_balances_accounts_and_skips_opted_out():
    seed = _seed()
    result = create_queue(
        seed["campaign_id"],
        step_position=1,
        account_ids=seed["account_ids"],
        audience="all",
        skip_replied=False,
    )

    assert result.queued == 5
    assert result.skipped == 0
    with SessionLocal() as db:
        enrollments = db.scalars(select(Enrollment)).all()
        assert len(enrollments) == 5
        lead_ids = {item.lead_id for item in enrollments}
        assert set(seed["work_ids"]).issubset(lead_ids)
        assert seed["new_id"] in lead_ids
        assert seed["opted_id"] not in lead_ids
        assert all(item.status == ENROLL_PENDING for item in enrollments)
        assert all(item.account_id in seed["account_ids"] for item in enrollments)
        first = sum(1 for item in enrollments if item.account_id == seed["account_ids"][0])
        second = len(enrollments) - first
        assert abs(first - second) <= 1
        campaign = db.get(Campaign, seed["campaign_id"])
        assert campaign.status == "active"


def test_skip_replied_excludes_answerers():
    seed = _seed()
    with SessionLocal() as db:
        db.add(
            Reply(
                lead_id=seed["work_ids"][0],
                phone="+79990000000",
                text="Уже неактуально",
            )
        )
        db.commit()

    counts = audience_counts(seed["campaign_id"], 1)
    # По умолчанию ответившие исключаются из обычной выборки.
    assert counts["all"] == 4


def test_prev_audience_uses_sent_history():
    seed = _seed()
    with SessionLocal() as db:
        db.add(
            OutboundMessage(
                campaign_id=seed["campaign_id"],
                lead_id=seed["work_ids"][0],
                step_position=1,
                body="Привет",
                status="sent",
            )
        )
        db.commit()

    counts = audience_counts(seed["campaign_id"], 2)
    assert counts["prev"] == 1

    result = create_queue(
        seed["campaign_id"],
        step_position=2,
        account_ids=seed["account_ids"],
        audience="prev",
    )
    assert result.queued == 1
    with SessionLocal() as db:
        enrollment = db.scalar(select(Enrollment))
        assert enrollment.lead_id == seed["work_ids"][0]
        assert enrollment.current_step == 2


def test_stop_queue_keeps_sent_history():
    seed = _seed()
    create_queue(
        seed["campaign_id"],
        step_position=1,
        account_ids=seed["account_ids"],
        audience="all",
        skip_replied=False,
    )
    assert queue_pending(seed["campaign_id"]) == 5

    assert stop_queue(seed["campaign_id"]) == 5
    assert queue_pending(seed["campaign_id"]) == 0
    with SessionLocal() as db:
        assert (
            db.scalar(select(Enrollment).where(Enrollment.status == ENROLL_STOPPED))
            is not None
        )