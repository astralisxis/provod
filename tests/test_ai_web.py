from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from app.db import Base, SessionLocal, init_db
from app.main import app
from app.models import ACCOUNT_CONNECTED, DIALOG_OPERATOR, Account, DialogState, Lead
from app.services import ai, ai_dialog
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
    return client


def _account() -> int:
    with SessionLocal() as db:
        account = Account(label="Test", status=ACCOUNT_CONNECTED, daily_limit=10)
        db.add(account)
        db.commit()
        db.refresh(account)
        return account.id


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
            )
        )
        db.commit()
        return lead.id


def _seed_test_lead() -> int:
    account_id = _account()
    with SessionLocal() as db:
        lead = Lead(phone="+79990000012", name="Тест ИИ", source="ai_test")
        db.add(lead)
        db.flush()
        db.add(DialogState(lead_id=lead.id, account_id=account_id))
        db.commit()
        return lead.id


def test_test_mode_shows_transcript(client: TestClient):
    lead_id = _seed_test_lead()
    with SessionLocal() as db:
        state = db.query(DialogState).filter(DialogState.lead_id == lead_id).one()
        state.transcript_json = (
            '[{"role": "lead", "text": "Dobrý den, katalog na cappa.cz"},'
            ' {"role": "buyer", "text": "Díky, podívám se."}]'
        )
        db.commit()

    page = client.get("/ai/test")

    assert page.status_code == 200
    assert "Dobrý den, katalog na cappa.cz" in page.text
    assert "Díky, podívám se." in page.text
    assert "Продавец:" in page.text


def test_ai_page_shows_stats_and_dialogs(client: TestClient):
    lead_id = _seed_dialog()

    page = client.get("/ai")

    assert page.status_code == 200
    assert "ИИ-диалоги" in page.text
    assert "Иван" in page.text
    assert "Ноутбук Pro 14" in page.text
    assert "Да, есть. Доставка завтра." in page.text
    assert f"/ai/{lead_id}/release" in page.text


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


def test_test_send_creates_lead_and_dialog(client: TestClient, monkeypatch):
    account_id = _account()
    sent: list[tuple[int, str, str]] = []

    async def fake_send(account_id_, phone, text):
        sent.append((account_id_, phone, text))
        return "id"

    monkeypatch.setattr(manager, "send_text", fake_send)

    response = client.post(
        "/ai/test/send",
        data={
            "phone": "+79990000013",
            "name": "Проверка",
            "account_id": str(account_id),
            "message": "Здравствуйте!",
        },
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert sent == [(account_id, "+79990000013", "Здравствуйте!")]
    with SessionLocal() as db:
        lead = db.query(Lead).filter(Lead.phone == "+79990000013").one()
        assert lead.source == "ai_test"
        state = db.query(DialogState).filter(DialogState.lead_id == lead.id).one()
        assert state.account_id == account_id
        assert state.stage == "awaiting_site"
        assert json.loads(state.transcript_json)[0] == {
            "role": "buyer",
            "text": "Здравствуйте!",
        }


def test_test_send_without_account_returns_error(client: TestClient):
    response = client.post(
        "/ai/test/send",
        data={"phone": "+79990000014", "name": "Тест", "account_id": "", "message": "Привет"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert "err=" in response.headers["location"]


def test_test_send_rejects_dead_telegram_connection(client: TestClient, monkeypatch):
    from app.services.telegram import AccountRuntime

    account_id = _account()
    manager._runtimes[account_id] = AccountRuntime(
        account_id=account_id,
        status=ACCOUNT_CONNECTED,
        client=type("DeadClient", (), {"is_connected": False})(),
    )
    sent: list[tuple] = []

    async def fake_send(*args):
        sent.append(args)
        return "id"

    monkeypatch.setattr(manager, "send_text", fake_send)
    try:
        response = client.post(
            "/ai/test/send",
            data={
                "phone": "+79990000015",
                "name": "Тест",
                "account_id": str(account_id),
                "message": "Привет",
            },
            follow_redirects=False,
        )
    finally:
        manager._runtimes.pop(account_id, None)

    assert response.status_code == 303
    assert "err=" in response.headers["location"]
    assert sent == []


def test_test_reply_feeds_ai(client: TestClient, monkeypatch):
    lead_id = _seed_test_lead()
    calls: list[tuple] = []

    async def fake_handle(account_id, phone, text, name):
        calls.append((account_id, phone, text, name))

    monkeypatch.setattr(ai, "configured", lambda: True)
    monkeypatch.setattr(ai_dialog, "handle_incoming", fake_handle)

    response = client.post(
        f"/ai/test/{lead_id}/reply",
        data={"text": "вот сайт example.com"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert calls and calls[0][2] == "вот сайт example.com"
    assert calls[0][1] == "+79990000012"


def test_test_reset_removes_dialog_state(client: TestClient):
    lead_id = _seed_test_lead()

    response = client.post(f"/ai/test/{lead_id}/reset", follow_redirects=False)

    assert response.status_code == 303
    with SessionLocal() as db:
        assert (
            db.query(DialogState).filter(DialogState.lead_id == lead_id).one_or_none()
            is None
        )
