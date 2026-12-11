from __future__ import annotations

import asyncio
import html
import json
from uuid import uuid4

import pytest

from app.db import Base, SessionLocal, init_db
from app.models import (
    DIALOG_MODE_GROUP_SELLER,
    DIALOG_NEGOTIATING,
    DIALOG_OPERATOR,
    DialogState,
    Lead,
)
from app.services import ai_dialog, ai_test_chat
from app.services.store import set_many


PHONE = "tg:7999941874"
BODY = "Продам USDT\n0.48 - 1$"
QUESTION = "Расскажите подробнее"


@pytest.fixture(autouse=True)
def clean_db(monkeypatch):
    init_db()
    with SessionLocal() as db:
        for table in reversed(Base.metadata.sorted_tables):
            db.execute(table.delete())
        db.commit()
    monkeypatch.setattr(ai_dialog.ai, "configured", lambda: True)
    monkeypatch.setattr(ai_dialog, "_locks", {})
    # Handoff notifications have a separate purpose; record only reply auditing.
    monkeypatch.setattr(ai_dialog, "_notify_handoff", lambda *_args: None)
    set_many({"ai_enabled": "1", "ai_reply_audit_enabled": "1"})


@pytest.fixture
def deliveries(monkeypatch):
    main_bot = []
    customer = []

    def main_notice(text, **_kwargs):
        main_bot.append(text)

    def wrong_bot(*_args, **_kwargs):
        pytest.fail("Мониторинг ответов ИИ должен идти в основной бот")

    async def send_text(_account_id, _phone, text):
        customer.append(text)

    async def send_typing(*_args):
        pass

    for notifier in (ai_dialog.notifier, ai_dialog.log_notifier):
        monkeypatch.setattr(notifier, "bot", object())
        monkeypatch.setattr(notifier, "admins", [12345])
    monkeypatch.setattr(ai_dialog.notifier, "send_bg", main_notice)
    monkeypatch.setattr(ai_dialog.log_notifier, "send_bg", wrong_bot)
    monkeypatch.setattr(ai_dialog.manager, "send_text", send_text)
    monkeypatch.setattr(ai_dialog.manager, "send_typing", send_typing)
    return main_bot, customer


def _seed():
    with SessionLocal() as db:
        lead = Lead(phone=PHONE, name="Клиент", source="telegram_in", status="replied")
        db.add(lead)
        db.flush()
        db.add(DialogState(
            lead_id=lead.id,
            account_id=1,
            stage=DIALOG_NEGOTIATING,
            dialog_mode=DIALOG_MODE_GROUP_SELLER,
            template_body=BODY,
            template_lang="ru",
            transcript_json=json.dumps([{"role": "seller", "text": BODY}], ensure_ascii=False),
        ))
        db.commit()
        return lead.id


def _state(lead_id):
    with SessionLocal() as db:
        return db.query(DialogState).filter_by(lead_id=lead_id).one()


def _model_reply(monkeypatch, text, *, handoff=False):
    async def complete(*_args, **_kwargs):
        return ai_dialog.ai.AIResult(True, text=json.dumps({
            "reply": text, "handoff": handoff, "reason": "",
        }, ensure_ascii=False))

    monkeypatch.setattr(ai_dialog.ai, "complete", complete)


def _notice(main_bot, reply):
    escaped = html.escape(reply)
    matches = [message for message in main_bot if escaped in message]
    assert matches, f"Основной бот не получил исходный ответ модели: {main_bot!r}"
    return "\n".join(matches)


@pytest.mark.parametrize("mode", ["custom", "builtin"])
def test_generated_reply_reaches_main_bot_when_sent(monkeypatch, deliveries, mode):
    set_many({"ai_dialog_mode": mode})
    lead_id = _seed()
    reply = "Какую сумму рассматриваете?"
    _model_reply(monkeypatch, reply)

    asyncio.run(ai_dialog.handle_incoming(1, PHONE, QUESTION, "Клиент"))

    main_bot, customer = deliveries
    assert len(customer) == 1
    assert reply in customer[0]
    notice = _notice(main_bot, reply)
    assert "отправ" in notice.lower()
    assert PHONE in notice
    assert _state(lead_id).ai_messages == 1


@pytest.mark.parametrize("mode", ["custom", "builtin"])
def test_unconfirmed_numbers_are_logged_with_original_text_and_reason(monkeypatch, deliveries, mode):
    set_many({"ai_dialog_mode": mode})
    lead_id = _seed()
    reply = 'Наш курс <b>0.73</b> за 1$ & комиссия "999" USDT.'
    _model_reply(monkeypatch, reply)

    asyncio.run(ai_dialog.handle_incoming(1, PHONE, QUESTION, "Клиент"))

    main_bot, customer = deliveries
    assert all("0.73" not in text and "999" not in text for text in customer)
    notice = _notice(main_bot, reply)
    assert "блок" in notice.lower() or "не отправ" in notice.lower()
    assert "числ" in notice.lower()
    assert PHONE in notice
    assert reply not in notice  # Model HTML must not become Bot API markup.
    assert _state(lead_id).stage == DIALOG_OPERATOR
    if mode == "custom":
        assert customer == []
    else:
        assert len(customer) == 1  # Built-in mode delivers its safe fallback.


def test_invalid_custom_response_schema_logs_generated_reply(monkeypatch, deliveries):
    set_many({"ai_dialog_mode": "custom"})
    lead_id = _seed()
    reply = "Текст, который модель вернула с неверным форматом ответа."
    _model_reply(monkeypatch, reply, handoff="false")

    asyncio.run(ai_dialog.handle_incoming(1, PHONE, QUESTION, "Клиент"))

    main_bot, customer = deliveries
    notice = _notice(main_bot, reply)
    assert "блок" in notice.lower() or "не отправ" in notice.lower()
    assert customer == []
    assert _state(lead_id).stage == DIALOG_OPERATOR


@pytest.mark.parametrize("payload", [
    {"reply": 123, "handoff": False},
    {"reply": None, "handoff": False},
    {"reply": "", "handoff": False},
    {"handoff": False},
])
def test_custom_response_without_reply_text_logs_original_json(monkeypatch, deliveries, payload):
    set_many({"ai_dialog_mode": "custom"})
    lead_id = _seed()
    raw = json.dumps(payload, ensure_ascii=False)

    async def complete(*_args, **_kwargs):
        return ai_dialog.ai.AIResult(True, text=raw)

    monkeypatch.setattr(ai_dialog.ai, "complete", complete)
    asyncio.run(ai_dialog.handle_incoming(1, PHONE, QUESTION, "Клиент"))

    main_bot, customer = deliveries
    notice = _notice(main_bot, raw)
    assert "блок" in notice.lower() or "не отправ" in notice.lower()
    assert customer == []
    assert _state(lead_id).stage == DIALOG_OPERATOR


@pytest.mark.parametrize("setting", [None, "0"])
def test_reply_monitoring_is_opt_in(monkeypatch, deliveries, setting):
    with SessionLocal() as db:
        from app.models import Setting
        row = db.get(Setting, "ai_reply_audit_enabled")
        if setting is None:
            db.delete(row)
        else:
            row.value = setting
        db.commit()
    set_many({"ai_dialog_mode": "custom"})
    _seed()
    reply = "Какую сумму рассматриваете?"
    _model_reply(monkeypatch, reply)

    asyncio.run(ai_dialog.handle_incoming(1, PHONE, QUESTION, "Клиент"))

    main_bot, customer = deliveries
    assert customer == [reply]
    assert main_bot == []


def test_transport_failure_logs_unsent_reply(monkeypatch, deliveries):
    set_many({"ai_dialog_mode": "custom"})
    lead_id = _seed()
    reply = "Какую сумму рассматриваете?"
    _model_reply(monkeypatch, reply)

    async def fail_send(*_args):
        raise RuntimeError("Telegram временно недоступен")

    monkeypatch.setattr(ai_dialog.manager, "send_text", fail_send)
    asyncio.run(ai_dialog.handle_incoming(1, PHONE, QUESTION, "Клиент"))

    main_bot, customer = deliveries
    notice = _notice(main_bot, reply)
    assert "не отправ" in notice.lower() or "ошиб" in notice.lower()
    assert customer == []
    assert _state(lead_id).ai_messages == 0


def test_long_audit_preserves_full_text_with_safe_telegram_chunks(deliveries):
    lead_id = _seed()
    dialog = ai_dialog._load(lead_id, PHONE, "Клиент", 1)
    dialog.name = '<&"😀>' * 30
    ai_dialog._append(dialog, "lead", '<&"😀>' * 50)
    reply = '<>&"😀' * 900 + "Полный конец ответа"

    ai_dialog._audit_ai_reply(
        dialog, reply, "Заблокирован · не отправлен", 'Неизвестные числа <&"😀> ' * 15,
    )

    main_bot, customer = deliveries
    assert len(main_bot) > 1
    assert customer == []
    # Telegram counts astral emoji as two UTF-16 code units.
    assert all(len(message.encode("utf-16-le")) // 2 <= 4096 for message in main_bot)
    pieces = [html.unescape(message.rsplit("</b>\n", 1)[-1]) for message in main_bot]
    assert "".join(pieces) == reply
    assert all('<>&"😀' not in message for message in main_bot)


def test_truncated_delivery_keeps_full_model_reply_in_audit(monkeypatch, deliveries):
    set_many({"ai_dialog_mode": "custom"})
    lead_id = _seed()
    raw = "Условия объявления можно обсудить подробнее. " * 30 + "УНИКАЛЬНЫЙ КОНЕЦ ИСХОДНОГО ОТВЕТА"
    assert len(raw) > ai_dialog.MAX_REPLY
    _model_reply(monkeypatch, raw)

    asyncio.run(ai_dialog.handle_incoming(1, PHONE, QUESTION, "Клиент"))

    main_bot, customer = deliveries
    assert customer == [raw[:ai_dialog.MAX_REPLY].strip()]
    assert "УНИКАЛЬНЫЙ КОНЕЦ ИСХОДНОГО ОТВЕТА" not in customer[0]
    bodies = [html.unescape(message.rsplit("</b>\n", 1)[-1]) for message in main_bot]
    audit = "".join(bodies)
    assert raw in audit
    assert customer[0] in audit
    assert "исходный" in audit.lower()
    assert all(len(message.encode("utf-16-le")) // 2 <= 4096 for message in main_bot)
    assert _state(lead_id).ai_messages == 1


def test_reply_audit_failure_does_not_block_customer_delivery(monkeypatch, deliveries):
    set_many({"ai_dialog_mode": "custom"})
    lead_id = _seed()
    reply = "Какую сумму рассматриваете?"
    _model_reply(monkeypatch, reply)

    def fail_audit(*_args, **_kwargs):
        raise RuntimeError("Уведомление недоступно")

    monkeypatch.setattr(ai_dialog.notifier, "send_bg", fail_audit)
    asyncio.run(ai_dialog.handle_incoming(1, PHONE, QUESTION, "Клиент"))

    assert deliveries[1] == [reply]
    assert _state(lead_id).stage == DIALOG_NEGOTIATING
    assert _state(lead_id).ai_messages == 1


@pytest.mark.parametrize("handoff", [False, True])
def test_takeover_then_release_drops_inflight_reply_and_preserves_operator_history(monkeypatch, deliveries, handoff):
    set_many({"ai_dialog_mode": "custom"})
    lead_id = _seed()
    reply = "Устаревший ответ, подготовленный до вмешательства оператора."
    operator_reply = "Оператор уже ответил клиенту и уточнил условия."
    expected = {}

    async def complete(*_args, **_kwargs):
        assert ai_dialog.take_dialog(lead_id, 12345)
        state = _state(lead_id)
        ai_dialog.append_operator_message(state.id, operator_reply)
        assert ai_dialog.release_dialog(lead_id)
        released = _state(lead_id)
        expected.update(
            transcript_json=released.transcript_json,
            updated_at=released.updated_at,
            stage=released.stage,
        )
        return ai_dialog.ai.AIResult(True, text=json.dumps({
            "reply": reply, "handoff": handoff, "reason": "устаревшая передача",
        }, ensure_ascii=False))

    monkeypatch.setattr(ai_dialog.ai, "complete", complete)
    asyncio.run(ai_dialog.handle_incoming(1, PHONE, QUESTION, "Клиент"))

    main_bot, customer = deliveries
    assert customer == []
    notice = _notice(main_bot, reply)
    assert "не отправ" in notice.lower()
    state = _state(lead_id)
    assert state.stage == expected["stage"] == DIALOG_NEGOTIATING
    assert state.skip_reason is None
    assert state.operator_chat_id is None
    assert state.ai_messages == 0
    assert state.updated_at == expected["updated_at"]
    assert state.transcript_json == expected["transcript_json"]
    assert json.loads(state.transcript_json)[-1] == {"role": "seller", "text": operator_reply}


@pytest.mark.parametrize("reply", ["Какую сумму рассматриваете?", "Наш курс 0.73 за 1$."])
def test_simulated_chat_never_sends_reply_audit_to_main_bot(monkeypatch, deliveries, reply):
    set_many({"ai_dialog_mode": "custom"})
    _model_reply(monkeypatch, reply)
    chat = ai_test_chat.create_chat(body=BODY)

    result = asyncio.run(ai_test_chat.send_message(
        chat["id"], text=QUESTION, request_id=str(uuid4()), revision=chat["revision"],
    ))

    main_bot, customer = deliveries
    assert result["revision"] == 1
    assert main_bot == []
    assert customer == []
