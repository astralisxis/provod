from __future__ import annotations

import asyncio
import json

import pytest

from app.db import Base, SessionLocal, init_db
from app.models import DialogState, Lead
from app.services import ai_dialog
from app.services.stats import ai_stats


@pytest.fixture(autouse=True)
def clean_db():
    init_db()
    with SessionLocal() as db:
        for table in reversed(Base.metadata.sorted_tables):
            db.execute(table.delete())
        db.commit()
    yield


def _lead(phone: str, name: str = "Тест") -> int:
    with SessionLocal() as db:
        lead = Lead(phone=phone, name=name, source="test")
        db.add(lead)
        db.commit()
        db.refresh(lead)
        return lead.id


def test_ai_stats_counts_stages_and_messages():
    first = _lead("+79990000001")
    second = _lead("+79990000002")
    third = _lead("+79990000003")
    fourth = _lead("+79990000004")

    with SessionLocal() as db:
        db.add(
            DialogState(
                lead_id=first,
                stage="negotiating",
                ai_messages=3,
                card_json=json.dumps({"business": "Shop"}),
            )
        )
        db.add(DialogState(lead_id=second, stage="operator", ai_messages=2))
        db.add(DialogState(lead_id=third, stage="skipped", skip_reason="лид не дал сайт"))
        db.add(
            DialogState(
                lead_id=fourth,
                stage="operator",
                skip_reason="сайт не открылся: timeout",
            )
        )
        db.commit()

    stats = ai_stats()

    assert stats["total"] == 4
    assert stats["negotiating"] == 1
    assert stats["operator"] == 2
    assert stats["skipped"] == 1
    assert stats["messages"] == 5
    assert stats["with_card"] == 1
    assert stats["failed_site"] == 1


def test_active_dialogs_skips_closed_stages():
    active = _lead("+79990000005", "Иван")
    closed = _lead("+79990000006", "Пётр")

    with SessionLocal() as db:
        db.add(
            DialogState(
                lead_id=active,
                stage="negotiating",
                card_json=json.dumps({"picked_product": "Ноутбук Pro 14"}),
                ai_messages=4,
            )
        )
        db.add(DialogState(lead_id=closed, stage="skipped"))
        db.commit()

    dialogs = ai_dialog.active_dialogs(5)

    assert [item["lead_id"] for item in dialogs] == [active]
    assert dialogs[0]["name"] == "Иван"
    assert dialogs[0]["product"] == "Ноутбук Pro 14"
    assert dialogs[0]["ai_messages"] == 4


def test_send_and_save_counts_message(monkeypatch):
    lead_id = _lead("+79990000007")

    with SessionLocal() as db:
        state = DialogState(lead_id=lead_id, account_id=1, stage="negotiating")
        db.add(state)
        db.commit()
        db.refresh(state)
        state_id = state.id

    dialog = ai_dialog.Dialog(
        lead_id=lead_id,
        state_id=state_id,
        phone="+79990000007",
        name="Иван",
        account_id=1,
        stage="negotiating",
    )

    async def fake_send(_account_id, _phone, _text):
        return True

    monkeypatch.setattr(ai_dialog, "_send", fake_send)

    assert asyncio.run(ai_dialog._send_and_save(dialog, "Здравствуйте, есть в наличии?"))
    assert dialog.ai_messages == 1

    with SessionLocal() as db:
        state = db.get(DialogState, state_id)
        assert state.ai_messages == 1
        assert state.last_ai_at is not None
        transcript = json.loads(state.transcript_json)
        assert transcript[-1] == {"role": "buyer", "text": "Здравствуйте, есть в наличии?"}
