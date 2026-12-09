from __future__ import annotations

from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text

from app.db import Base, SessionLocal, engine, init_db
from app.main import app
from app.models import (
    LEAD_FAILED,
    LEAD_IN_WORK,
    LEAD_REPLIED,
    Lead,
    OutboundMessage,
)


@pytest.fixture(autouse=True)
def clean_db():
    init_db()
    with SessionLocal() as db:
        for table in reversed(Base.metadata.sorted_tables):
            db.execute(table.delete())
        db.commit()
    yield


@pytest.fixture
def client() -> TestClient:
    client = TestClient(app)
    response = client.post("/login", data={"password": "test-password"})
    assert response.status_code in (200, 303)
    return client


def test_worked_badge_and_filter(client: TestClient):
    with SessionLocal() as db:
        sent_lead = Lead(phone="+799900000001", name="Отправленный", status=LEAD_IN_WORK)
        new_lead = Lead(phone="+799900000002", name="Новый", status=LEAD_IN_WORK)
        db.add_all([sent_lead, new_lead])
        db.flush()
        db.add(
            OutboundMessage(
                lead_id=sent_lead.id,
                body="Привет",
                status="sent",
            )
        )
        db.commit()

    page = client.get("/leads")
    assert page.status_code == 200
    assert "отработано" in page.text
    assert "Отработано (1)" in page.text

    filtered = client.get("/leads?status=worked")
    assert "+799900000001" in filtered.text
    assert "+799900000002" not in filtered.text


def test_old_orphan_message_does_not_mark_new_lead_worked(client: TestClient):
    """Осиротевшее сообщение от удалённого лида с тем же id не делает новый
    лид «отработанным»."""
    with SessionLocal() as db:
        lead = Lead(phone="+799900000020", status=LEAD_IN_WORK)
        db.add(lead)
        db.flush()
        db.add(
            OutboundMessage(
                lead_id=lead.id,
                body="Старое",
                status="sent",
                created_at=lead.created_at - timedelta(minutes=5),
            )
        )
        db.commit()

    page = client.get("/leads")
    assert "Отработано (0)" in page.text
    filtered = client.get("/leads?status=worked")
    assert "+799900000020" not in filtered.text


def test_lead_delete_removes_related_messages(client: TestClient):
    with SessionLocal() as db:
        lead = Lead(phone="+799900000021", status=LEAD_IN_WORK)
        db.add(lead)
        db.flush()
        db.add(OutboundMessage(lead_id=lead.id, body="Привет", status="sent"))
        db.commit()
        lead_id = lead.id

    response = client.post(f"/leads/{lead_id}/delete", follow_redirects=False)
    assert response.status_code == 303

    with SessionLocal() as db:
        assert db.get(Lead, lead_id) is None
        assert (
            db.scalar(
                select(OutboundMessage).where(OutboundMessage.lead_id == lead_id)
            )
            is None
        )


def test_leads_page_has_no_phone_check_controls(client: TestClient):
    """Сверки номеров больше нет: ни кнопки запуска, ни фильтров статуса."""
    page = client.get("/leads")
    assert page.status_code == 200
    assert "/leads/check" not in page.text
    assert "Проверка номеров" not in page.text
    assert "В Telegram" not in page.text
    assert "Номер не найден" not in page.text


def test_dropped_check_endpoints_are_gone(client: TestClient):
    assert client.post("/leads/check").status_code == 404
    assert client.post("/leads/1/recheck").status_code == 404
    assert client.get("/api/check/status").status_code == 404
    assert client.get("/discovery").status_code == 404
    assert client.post("/discovery/run").status_code == 404


def test_retire_phone_check_statuses_once():
    """Старые статусы проверки сводятся к рабочим один раз."""
    with SessionLocal() as db:
        old_missing = Lead(phone="+799900000040", status=LEAD_FAILED)
        old_checked = Lead(phone="+799900000041", status=LEAD_REPLIED)
        db.add_all([old_missing, old_checked])
        db.commit()
        missing_id = old_missing.id
        checked_id = old_checked.id

    with engine.begin() as conn:
        columns = {
            row[1] for row in conn.execute(text("PRAGMA table_info(leads)")).all()
        }
        # Эмулируем базу прошлой версии: возвращаем колонки проверки.
        if "tg_status" not in columns:
            conn.execute(text("ALTER TABLE leads ADD COLUMN tg_status VARCHAR(16)"))
        if "tg_error" not in columns:
            conn.execute(text("ALTER TABLE leads ADD COLUMN tg_error TEXT"))
        conn.execute(
            text("UPDATE leads SET status='not_on_tg', tg_status='missing' "
                 "WHERE id=:id"),
            {"id": missing_id},
        )
        conn.execute(
            text("UPDATE leads SET status='on_tg', tg_status='exists' WHERE id=:id"),
            {"id": checked_id},
        )
        conn.execute(
            text("DELETE FROM settings WHERE key='migration_drop_phone_checks'")
        )

    init_db()

    with SessionLocal() as db:
        assert db.get(Lead, missing_id).status == "new"
        assert db.get(Lead, checked_id).status == "new"


def test_mass_delete_failed_leads(client: TestClient):
    with SessionLocal() as db:
        bad = Lead(phone="+799900000010", status=LEAD_FAILED)
        good = Lead(phone="+799900000011", status=LEAD_IN_WORK)
        db.add_all([bad, good])
        db.flush()
        db.add(
            OutboundMessage(
                lead_id=bad.id,
                body="Недоставлено",
                status="failed",
            )
        )
        db.commit()

    response = client.post("/leads/delete-failed", follow_redirects=False)
    assert response.status_code == 303

    with SessionLocal() as db:
        phones = {lead.phone for lead in db.scalars(select(Lead)).all()}
        assert phones == {"+799900000011"}
        assert db.scalar(select(OutboundMessage)) is None