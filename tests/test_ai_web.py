from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.db import Base, SessionLocal, init_db
from app.main import app
from app.models import DIALOG_OPERATOR, DialogState, Lead
from app.services.store import get_bool
from app.services.telegram import manager


@pytest.fixture(autouse=True)
def clean_db(monkeypatch):
    # Web pages cache account runtimes. A database reset reuses account IDs,
    # so a disconnected runtime from another test must not shadow a new account.
    monkeypatch.setattr(manager, "_runtimes", {})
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
    yield client
    client.close()


def _seed_dialog() -> int:
    with SessionLocal() as db:
        lead = Lead(phone="+79995550001", name="Иван", source="test")
        db.add(lead)
        db.flush()
        db.add(
            DialogState(
                lead_id=lead.id,
                stage=DIALOG_OPERATOR,
                card_json='{"picked_product": "Ноутбук Pro 14"}',
                transcript_json=(
                    '[{"role": "buyer", "text": "Ноутбук Pro 14 в наличии?"},'
                    ' {"role": "lead", "text": "Да, есть. Доставка завтра."}]'
                ),
                ai_messages=3,
                skip_reason="нужно подтвердить актуальные условия объявления",
            )
        )
        db.commit()
        return lead.id


def test_ai_page_shows_stats_and_dialogs(client: TestClient):
    lead_id = _seed_dialog()

    page = client.get("/ai")

    assert page.status_code == 200
    assert "ИИ-диалоги" in page.text
    assert "Иван" in page.text
    assert "Ноутбук Pro 14" in page.text
    assert "Да, есть. Доставка завтра." in page.text
    assert f"/ai/{lead_id}/release" in page.text
    assert "ждёт оператора — ИИ на паузе" in page.text
    assert "Причина: нужно подтвердить актуальные условия объявления" in page.text
    assert "Вернуть ИИ и продолжить" in page.text


def test_ai_page_distinguishes_taken_dialog_and_escapes_reason(client: TestClient):
    lead_id = _seed_dialog()
    with SessionLocal() as db:
        state = db.query(DialogState).filter_by(lead_id=lead_id).one()
        state.operator_chat_id = 12345
        state.skip_reason = '<script>alert("reason")</script>'
        db.commit()

    page = client.get("/ai")

    assert page.status_code == 200
    assert "оператор ведёт диалог — ИИ на паузе" in page.text
    assert "ждёт оператора — ИИ на паузе" not in page.text
    assert "&lt;script&gt;" in page.text
    assert '<script>alert("reason")</script>' not in page.text


def test_ai_check_button_without_key(client: TestClient):
    response = client.post("/ai/check", follow_redirects=False)

    assert response.status_code == 303
    page = client.get("/ai")
    assert "Модель не ответила" in page.text
    assert "AI_API_KEY не задан" in page.text


def test_ai_toggle_sets_setting(client: TestClient):
    response = client.post("/ai/toggle", data={"value": "1"}, follow_redirects=False)

    assert response.status_code == 303
    assert get_bool("ai_enabled", False) is True

    response = client.post("/ai/toggle", data={"value": "0"}, follow_redirects=False)
    assert response.status_code == 303
    assert get_bool("ai_enabled", True) is False


def test_ai_release_returns_dialog_to_bot(client: TestClient):
    lead_id = _seed_dialog()

    response = client.post(f"/ai/{lead_id}/release", follow_redirects=False)

    assert response.status_code == 303
    with SessionLocal() as db:
        state = db.query(DialogState).filter(DialogState.lead_id == lead_id).one()
        assert state.stage != DIALOG_OPERATOR
        assert state.operator_chat_id is None


def test_test_mode_page(client: TestClient):
    page = client.get("/ai/test")

    assert page.status_code == 200
    assert "Тестовый режим ИИ" in page.text
