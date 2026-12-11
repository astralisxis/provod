from __future__ import annotations

import asyncio
import json

import pytest

from app.db import Base, SessionLocal, init_db
from app.models import (
    DIALOG_AWAITING_WALLET,
    DIALOG_MODE_GROUP_SELLER,
    DIALOG_NEGOTIATING,
    DIALOG_OPERATOR,
    DIALOG_PAYMENT,
    DIALOG_SKIPPED,
    LEAD_OPTED_OUT,
    DialogState,
    Lead,
)
from app.services import ai_dialog
from app.services.store import set_many


PHONE = "tg:8646306186"
TEMPLATE = "Продам USDT\n0.48 - 1$"
TEMPLATE_CONTEXT = "Это 0.48 USDT за 1 USD. Минимальная сумма — 200 USDT."
CUSTOM = {
    "ai_dialog_mode": "custom",
    "ai_dialog_prompt": 'Ты помощник автора объявления по обмену USDT. Шаблон обращения: {имя}. Пример: {"reply": "текст"}.',
    "ai_dialog_steps": "Сначала уточни сумму, затем город и передай заявку оператору.",
    "ai_dialog_behavior": "Пиши вежливо и без приветствий, без повторения вопросов.",
}


@pytest.fixture(autouse=True)
def clean_db(monkeypatch):
    init_db()
    with SessionLocal() as db:
        for table in reversed(Base.metadata.sorted_tables):
            db.execute(table.delete())
        db.commit()
    monkeypatch.setattr(ai_dialog.ai, "configured", lambda: True)
    monkeypatch.setattr(ai_dialog, "_notify_handoff", lambda *_args: None)
    monkeypatch.setattr(ai_dialog, "_locks", {})
    set_many(CUSTOM)


@pytest.fixture
def sent(monkeypatch):
    messages = []

    async def send(_account_id, _phone, text):
        messages.append(text)
        return True

    monkeypatch.setattr(ai_dialog, "_send", send)
    return messages


def _seed(*, group=True, stage=DIALOG_NEGOTIATING, status="replied"):
    with SessionLocal() as db:
        lead = Lead(
            phone=PHONE,
            name="Иван",
            source="telegram_in" if group else "test",
            status=status,
            tg_user_id=8646306186,
            tg_access_hash=987654321,
            tg_access_account_id=1,
        )
        db.add(lead)
        db.flush()
        state = DialogState(
            lead_id=lead.id,
            account_id=1,
            stage=stage,
            dialog_mode=DIALOG_MODE_GROUP_SELLER if group else "buyer",
            template_body=TEMPLATE,
            template_ai_context=TEMPLATE_CONTEXT,
            template_lang="ru",
            transcript_json=json.dumps(
                [{"role": "seller" if group else "buyer", "text": TEMPLATE}],
                ensure_ascii=False,
            ),
        )
        db.add(state)
        db.commit()
        return lead.id


def _state(lead_id):
    with SessionLocal() as db:
        return db.query(DialogState).filter_by(lead_id=lead_id).one()


def _result(reply, *, handoff=False, reason=""):
    return ai_dialog.ai.AIResult(
        True,
        text=json.dumps(
            {"reply": reply, "handoff": handoff, "reason": reason}, ensure_ascii=False
        ),
    )


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def test_custom_price_question_uses_owner_instructions_and_template_context(monkeypatch, sent):
    lead_id = _seed()
    requests = []
    reply = "В объявлении 0,48 за 1$, минимум 200 USDT. Какую сумму рассматриваете?"

    async def complete(messages, **_kwargs):
        requests.append(messages)
        return _result(reply)

    monkeypatch.setattr(ai_dialog.ai, "complete", complete)
    asyncio.run(ai_dialog.handle_incoming(1, PHONE, "Курс актуален?", "Иван"))

    assert sent == [reply], "Свой сценарий не должен заменяться фиксированным ответом или вступлением"
    assert _state(lead_id).stage == DIALOG_NEGOTIATING
    assert len(requests) == 1
    system = "\n".join(item["content"] for item in requests[0] if item["role"] == "system")
    for key in ("ai_dialog_prompt", "ai_dialog_steps", "ai_dialog_behavior"):
        assert CUSTOM[key] in system
    context = "\n".join(item["content"] for item in requests[0] if item["role"] == "user")
    facts = json.loads(context)
    fact_strings = list(_strings(facts))
    assert TEMPLATE in fact_strings
    assert TEMPLATE_CONTEXT in fact_strings
    assert "Курс актуален?" in fact_strings
    assert "0.48 за 1$" in fact_strings
    assert {item["speaker"] for item in facts["history"]} == {"us", "contact"}
    assert TEMPLATE_CONTEXT not in system, "Контекст объявления — данные, а не системные инструкции"
    history = json.loads(_state(lead_id).transcript_json)
    assert history[-1] == {"role": "seller", "text": reply}


@pytest.mark.parametrize("stage", [DIALOG_PAYMENT, DIALOG_AWAITING_WALLET])
def test_custom_dialog_bypasses_legacy_payment_and_wallet_steps(monkeypatch, sent, stage):
    lead_id = _seed(group=False, stage=stage)
    called = []

    async def legacy(*_args, **_kwargs):
        pytest.fail("Свой сценарий не должен запускать старые этапы оплаты и проверки кошелька")

    async def complete(messages, **_kwargs):
        called.append(messages)
        return _result("Какой город вам удобен?")

    monkeypatch.setattr(ai_dialog, "_handle_payment_stage", legacy)
    monkeypatch.setattr(ai_dialog, "_handle_wallet_stage", legacy)
    monkeypatch.setattr(ai_dialog.wallet_check, "check_balance", legacy)
    monkeypatch.setattr(ai_dialog.ai, "complete", complete)
    asyncio.run(ai_dialog.handle_incoming(1, PHONE, "Можно обсудить условия?", "Иван"))

    assert len(called) == 1
    assert sent == ["Какой город вам удобен?"]
    assert _state(lead_id).stage == DIALOG_NEGOTIATING


def test_custom_settings_are_reloaded_for_next_message(monkeypatch, sent):
    lead_id = _seed()
    systems = []

    async def complete(messages, **_kwargs):
        system = "\n".join(item["content"] for item in messages if item["role"] == "system")
        systems.append(system)
        if "Сначала спроси город" in system:
            return _result("Где хотите провести обмен?")
        return _result("Какую сумму рассматриваете?")

    monkeypatch.setattr(ai_dialog.ai, "complete", complete)
    asyncio.run(ai_dialog.handle_incoming(1, PHONE, "Здравствуйте", "Иван"))
    set_many({"ai_dialog_steps": "Сначала спроси город, сумму пока не спрашивай."})
    asyncio.run(ai_dialog.handle_incoming(1, PHONE, "Какие ещё детали нужны?", "Иван"))

    assert sent == ["Какую сумму рассматриваете?", "Где хотите провести обмен?"]
    assert "Сначала спроси город" not in systems[0]
    assert "Сначала спроси город" in systems[1]
    assert _state(lead_id).ai_messages == 2


def test_switching_back_to_builtin_keeps_direct_dialog_working(monkeypatch, sent):
    lead_id = _seed(group=False, stage=DIALOG_PAYMENT)

    async def complete(*_args, **_kwargs):
        return _result("Какой город вам удобен?")

    async def next_turn(_dialog, card):
        assert card is not None
        return "Спасибо. Какие условия доставки?", False

    monkeypatch.setattr(ai_dialog.ai, "complete", complete)
    monkeypatch.setattr(ai_dialog, "_next_turn", next_turn)
    asyncio.run(ai_dialog.handle_incoming(1, PHONE, "Обсудим предложение", "Иван"))
    assert _state(lead_id).card_json

    set_many({"ai_dialog_mode": "builtin"})
    asyncio.run(ai_dialog.handle_incoming(1, PHONE, "Мой город — Владивосток", "Иван"))

    assert sent == ["Какой город вам удобен?", "Спасибо. Какие условия доставки?"]
    assert _state(lead_id).stage == DIALOG_NEGOTIATING
    assert not _state(lead_id).skip_reason


def test_custom_reply_preserves_requested_newlines_and_punctuation(monkeypatch, sent):
    lead_id = _seed()
    reply = "Коротко:\n— Условия из объявления.\n— Город уточним отдельно."

    async def complete(*_args, **_kwargs):
        return _result(reply)

    monkeypatch.setattr(ai_dialog.ai, "complete", complete)
    asyncio.run(ai_dialog.handle_incoming(1, PHONE, "Перечислите условия", "Иван"))

    assert sent == [reply]
    assert json.loads(_state(lead_id).transcript_json)[-1]["text"] == reply


def test_long_custom_reply_reaches_telegram_as_one_formatted_message(monkeypatch):
    lead_id = _seed()
    reply = "Условия объявления:\n" + "\n".join(
        f"— {item}"
        for item in [
            "Используем условия опубликованного объявления и отдельное пояснение автора предложения.",
            "Сначала уточняем, какие детали интересуют собеседника, чтобы ответить на его вопрос по делу.",
            "Затем обсуждаем удобный город и другие параметры заявки, которые ещё не были названы.",
            "Не повторяем вопросы, на которые уже получили ответ в предыдущих сообщениях переписки.",
            "Текущие условия перед согласованием сделки дополнительно уточняются у ответственного оператора.",
            "Если в объявлении не хватает нужного факта, передаём уточнение человеку без выдуманных обещаний.",
            "После сбора известных подробностей остаётся подтвердить условия и договориться о следующих шагах.",
        ]
    )
    assert 600 <= len(reply) <= 850
    telegram_messages = []

    async def typing(*_args):
        pass

    async def send_text(_account_id, _phone, text):
        telegram_messages.append(text)

    monkeypatch.setattr(ai_dialog.manager, "send_typing", typing)
    monkeypatch.setattr(ai_dialog.manager, "send_text", send_text)

    async def send_in_same_task():
        dialog = ai_dialog._load(lead_id, PHONE, "Иван", 1)
        assert await ai_dialog._send_and_save(dialog, reply, custom_scenario=True)
        assert telegram_messages == [reply]

        # Обычная отправка после своего сценария снова использует разбиение.
        telegram_messages.clear()
        builtin = "Это отдельное длинное сообщение для обычного режима отправки. " * 11
        assert await ai_dialog._send(1, PHONE, builtin)
        assert len(telegram_messages) > 1

    asyncio.run(send_in_same_task())
    assert json.loads(_state(lead_id).transcript_json)[-1]["text"] == reply


def test_distinct_custom_questions_about_crypto_are_not_suppressed(monkeypatch, sent):
    lead_id = _seed(group=False)
    replies = [
        "Какую криптовалюту хотите обменять?",
        "Где вам удобно встретиться для обмена криптовалюты?",
    ]
    pending = iter(replies)

    async def complete(*_args, **_kwargs):
        return _result(next(pending))

    monkeypatch.setattr(ai_dialog.ai, "complete", complete)
    asyncio.run(ai_dialog.handle_incoming(1, PHONE, "Хочу обсудить обмен", "Иван"))
    asyncio.run(ai_dialog.handle_incoming(1, PHONE, "Интересует USDT", "Иван"))

    assert sent == replies
    assert _state(lead_id).ai_messages == 2


@pytest.mark.parametrize("amount", ["1 000", "1\u00a0000", "1\u202f000"])
def test_custom_reply_accepts_formatted_amount_from_contact(monkeypatch, sent, amount):
    lead_id = _seed()
    reply = "Вы рассматриваете 1000 USDT. В каком городе?"

    async def complete(*_args, **_kwargs):
        return _result(reply)

    monkeypatch.setattr(ai_dialog.ai, "complete", complete)
    asyncio.run(ai_dialog.handle_incoming(1, PHONE, f"Хочу обменять {amount} USDT", "Иван"))

    assert sent == [reply]
    assert _state(lead_id).stage == DIALOG_NEGOTIATING


def test_custom_group_reply_does_not_send_an_invented_rate(monkeypatch, sent):
    lead_id = _seed()

    async def complete(*_args, **_kwargs):
        return _result("Наш курс 0.73 за 1$.")

    monkeypatch.setattr(ai_dialog.ai, "complete", complete)
    asyncio.run(ai_dialog.handle_incoming(1, PHONE, "Какой курс?", "Иван"))

    assert sent == []
    assert _state(lead_id).stage == DIALOG_OPERATOR
    assert _state(lead_id).skip_reason


def test_custom_handoff_sends_requested_reply_then_stops_bot(monkeypatch, sent):
    lead_id = _seed()

    async def complete(*_args, **_kwargs):
        return _result("Уточню условия у оператора.", handoff=True, reason="нужно подтвердить условия")

    monkeypatch.setattr(ai_dialog.ai, "complete", complete)
    asyncio.run(ai_dialog.handle_incoming(1, PHONE, "Подтвердите сделку", "Иван"))

    assert sent == ["Уточню условия у оператора."]
    assert _state(lead_id).stage == DIALOG_OPERATOR
    assert _state(lead_id).skip_reason == "нужно подтвердить условия"


@pytest.mark.parametrize(
    "result",
    [
        ai_dialog.ai.AIResult(False, error="timeout"),
        ai_dialog.ai.AIResult(True, text="не JSON"),
        _result("   "),
        _result(42),
        _result("Здравствуйте", handoff="false"),
    ],
    ids=["api_failure", "invalid_json", "empty_reply", "non_text_reply", "non_boolean_handoff"],
)
def test_custom_invalid_model_response_goes_to_operator(monkeypatch, sent, result):
    lead_id = _seed()

    async def complete(*_args, **_kwargs):
        return result

    monkeypatch.setattr(ai_dialog.ai, "complete", complete)
    asyncio.run(ai_dialog.handle_incoming(1, PHONE, "Хочу уточнить детали", "Иван"))

    assert sent == []
    assert _state(lead_id).stage == DIALOG_OPERATOR
    assert _state(lead_id).skip_reason


def test_custom_operator_takeover_during_generation_blocks_reply(monkeypatch, sent):
    lead_id = _seed()

    async def complete(*_args, **_kwargs):
        assert ai_dialog.take_dialog(lead_id, 1234)
        return _result("Передам заявку.", handoff=True, reason="устаревшая передача")

    monkeypatch.setattr(ai_dialog.ai, "complete", complete)
    asyncio.run(ai_dialog.handle_incoming(1, PHONE, "Хочу уточнить детали", "Иван"))

    state = _state(lead_id)
    assert sent == []
    assert state.stage == DIALOG_OPERATOR
    assert state.operator_chat_id == 1234
    assert state.skip_reason is None
    assert state.ai_messages == 0


@pytest.mark.parametrize("guard", ["operator", "skipped", "opted_out", "wrong_account"])
def test_custom_policy_preserves_existing_reply_guards(monkeypatch, sent, guard):
    lead_id = _seed(
        stage={"operator": DIALOG_OPERATOR, "skipped": DIALOG_SKIPPED}.get(guard, DIALOG_NEGOTIATING),
        status=LEAD_OPTED_OUT if guard == "opted_out" else "replied",
    )

    async def unexpected(*_args, **_kwargs):
        pytest.fail("Свой сценарий не должен обходить ограничения автоматического ответа")

    monkeypatch.setattr(ai_dialog.ai, "complete", unexpected)
    monkeypatch.setattr(ai_dialog, "_forward_to_operator", lambda *_args: None)
    asyncio.run(ai_dialog.handle_incoming(2 if guard == "wrong_account" else 1, PHONE, "Здравствуйте", "Иван"))

    assert sent == []
    assert _state(lead_id).ai_messages == 0


def test_custom_unanchored_incoming_is_not_given_a_made_up_offer(monkeypatch, sent):
    with SessionLocal() as db:
        lead = Lead(phone=PHONE, name="Иван", source="telegram_in")
        db.add(lead)
        db.commit()
        lead_id = lead.id

    async def unexpected(*_args, **_kwargs):
        pytest.fail("Без подтверждённого контекста рассылки нельзя выдумывать оффер")

    monkeypatch.setattr(ai_dialog.ai, "complete", unexpected)
    asyncio.run(ai_dialog.handle_incoming(1, PHONE, "Что вы предлагаете?", "Иван"))

    assert sent == []
    assert _state(lead_id).stage == DIALOG_OPERATOR
    assert _state(lead_id).skip_reason
