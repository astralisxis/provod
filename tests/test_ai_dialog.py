from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from app.db import Base, SessionLocal, init_db
from app.models import (
    DIALOG_AWAITING_WALLET,
    DIALOG_NEGOTIATING,
    DIALOG_OPERATOR,
    DIALOG_SKIPPED,
    DialogState,
    Lead,
    OutboundMessage,
)
from app.services import ai_dialog, lead_card, site_reader, wallet_check
from app.services.site_reader import SiteContent

PHONE = "+79991234567"


@pytest.fixture(autouse=True)
def clean_db():
    init_db()
    with SessionLocal() as db:
        for table in reversed(Base.metadata.sorted_tables):
            db.execute(table.delete())
        db.commit()
    yield


@pytest.fixture(autouse=True)
def ai_configured(monkeypatch):
    monkeypatch.setattr(ai_dialog.ai, "configured", lambda: True)


def _seed() -> int:
    with SessionLocal() as db:
        lead = Lead(phone=PHONE, name="Иван", source="test")
        db.add(lead)
        db.commit()
        return lead.id


def _state(lead_id: int) -> DialogState:
    with SessionLocal() as db:
        return db.query(DialogState).filter(DialogState.lead_id == lead_id).one()


def test_load_seeds_first_campaign_message():
    lead_id = _seed()
    with SessionLocal() as db:
        db.add(
            OutboundMessage(
                lead_id=lead_id,
                body="Здравствуйте, интересует ваш каталог",
                status="sent",
            )
        )
        db.commit()

    dialog = ai_dialog._load(lead_id, PHONE, "Иван", 1)

    assert dialog.transcript[0]["role"] == "buyer"
    assert "каталог" in dialog.transcript[0]["text"]


def test_no_site_skips_after_two_attempts(monkeypatch):
    lead_id = _seed()
    sent: list[str] = []

    async def fake_ask(_dialog):
        return "Скиньте, пожалуйста, ссылку на сайт."

    async def fake_send(_account_id, _phone, text):
        sent.append(text)
        return True

    monkeypatch.setattr(ai_dialog, "_ask_for_site", fake_ask)
    monkeypatch.setattr(ai_dialog, "_send", fake_send)

    asyncio.run(ai_dialog.handle_incoming(1, PHONE, "Здравствуйте", "Иван"))
    assert sent == ["Скиньте, пожалуйста, ссылку на сайт."]
    assert _state(lead_id).stage == "awaiting_site"

    asyncio.run(ai_dialog.handle_incoming(1, PHONE, "А что вы предлагаете?", "Иван"))
    state = _state(lead_id)
    assert state.stage == DIALOG_SKIPPED
    assert state.skip_reason == "лид не дал сайт"
    assert len(sent) == 1


def test_site_link_builds_card_and_starts_dialog(monkeypatch):
    lead_id = _seed()
    sent: list[str] = []

    async def fake_read(_url, limit=12000):
        return SiteContent(
            ok=True,
            url="https://example.com/",
            title="Example Shop",
            text="Магазин техники. Ноутбук Pro 14 — 1200 USD.",
        )

    async def fake_card(_site):
        return (
            lead_card.LeadCard(
                business="Example Shop",
                niche="техника",
                language="ru",
                currency="USD",
                summary="Магазин техники",
                products=[{"name": "Ноутбук Pro 14", "price": "1200 USD"}],
                picked_product="Ноутбук Pro 14",
                picked_price="1200 USD",
            ),
            "",
        )

    async def fake_opening(_dialog, _card):
        return "Здравствуйте! Ноутбук Pro 14 в наличии?"

    async def fake_send(_account_id, _phone, text):
        sent.append(text)
        return True

    monkeypatch.setattr(site_reader, "read_site", fake_read)
    monkeypatch.setattr(lead_card, "build_card", fake_card)
    monkeypatch.setattr(ai_dialog, "_opening_message", fake_opening)
    monkeypatch.setattr(ai_dialog, "_send", fake_send)

    asyncio.run(ai_dialog.handle_incoming(1, PHONE, "вот сайт example.com", "Иван"))

    state = _state(lead_id)
    assert state.stage == DIALOG_NEGOTIATING
    assert state.site_url == "https://example.com/"
    card = json.loads(state.card_json)
    assert card["picked_product"] == "Ноутбук Pro 14"
    assert sent == ["Здравствуйте! Ноутбук Pro 14 в наличии?"]


def test_site_link_survives_empty_model_opening(monkeypatch):
    lead_id = _seed()
    sent: list[str] = []

    async def fake_read(_url, limit=12000):
        return SiteContent(
            ok=True,
            url="https://www.cappa.cz/",
            title="CAPPA",
            text="Dobrý den, náš katalog najdete na našich stránkách.",
        )

    async def fake_card(_site):
        return (
            lead_card.LeadCard(
                business="CAPPA",
                language="cs",
                products=[{"name": "Kolo", "price": "5000 Kč"}],
                picked_product="Kolo",
                picked_price="5000 Kč",
            ),
            "",
        )

    async def fake_complete(_messages, **_kwargs):
        return ai_dialog.ai.AIResult(False, error="пустой ответ модели")

    async def fake_send(_account_id, _phone, text):
        sent.append(text)
        return True

    monkeypatch.setattr(site_reader, "read_site", fake_read)
    monkeypatch.setattr(lead_card, "build_card", fake_card)
    monkeypatch.setattr(ai_dialog.ai, "complete", fake_complete)
    monkeypatch.setattr(ai_dialog, "_send", fake_send)

    asyncio.run(ai_dialog.handle_incoming(1, PHONE, "вот сайт cappa.cz", "Иван"))

    state = _state(lead_id)
    assert state.stage == DIALOG_NEGOTIATING
    assert sent and "Dobrý den" in sent[0]
    assert "Kolo" in sent[0]


def test_payment_no_hands_off_and_sends_fixed_line(monkeypatch):
    lead_id = _seed()
    sent: list[str] = []

    async def fake_payment(_dialog, _card):
        return "no", "тогда никак"

    async def fake_send(_account_id, _phone, text):
        sent.append(text)
        return True

    monkeypatch.setattr(ai_dialog, "_payment_turn", fake_payment)
    monkeypatch.setattr(ai_dialog, "_send", fake_send)

    with SessionLocal() as db:
        state = DialogState(
            lead_id=lead_id,
            account_id=1,
            stage="payment",
            card_json=lead_card.LeadCard(
                business="Shop", picked_product="Ноутбук", picked_price="1200 USD"
            ).to_json(),
            transcript_json=json.dumps(
                [{"role": "buyer", "text": "Можно оплатить криптой?"}],
                ensure_ascii=False,
            ),
        )
        db.add(state)
        db.commit()

    asyncio.run(ai_dialog.handle_incoming(1, PHONE, "Нет, только карта", "Иван"))

    assert _state(lead_id).stage == DIALOG_OPERATOR
    assert sent == ["тогда никак"]


def test_payment_yes_asks_amount_first(monkeypatch):
    lead_id = _seed()
    sent: list[str] = []

    async def fake_payment(_dialog, _card):
        return "yes", "Super, díky."

    async def fake_send(_account_id, _phone, text):
        sent.append(text)
        return True

    monkeypatch.setattr(ai_dialog, "_payment_turn", fake_payment)
    monkeypatch.setattr(ai_dialog, "_send", fake_send)

    with SessionLocal() as db:
        db.add(
            DialogState(
                lead_id=lead_id,
                account_id=1,
                stage="payment",
                lang="ru",
                card_json=lead_card.LeadCard(
                    business="Shop", picked_product="Ноутбук"
                ).to_json(),
            )
        )
        db.commit()

    asyncio.run(ai_dialog.handle_incoming(1, PHONE, "Да, принимаем", "Иван"))

    state = _state(lead_id)
    assert state.stage == "awaiting_amount"
    assert sent == ["Сколько USDT отправлять?"]


def test_amount_stage_asks_wallet(monkeypatch):
    lead_id = _seed()
    sent: list[str] = []

    async def fake_send(_account_id, _phone, text):
        sent.append(text)
        return True

    monkeypatch.setattr(ai_dialog, "_send", fake_send)

    with SessionLocal() as db:
        db.add(
            DialogState(
                lead_id=lead_id,
                account_id=1,
                stage="awaiting_amount",
                lang="ru",
            )
        )
        db.commit()

    asyncio.run(ai_dialog.handle_incoming(1, PHONE, "150,5 USDT", "Иван"))

    state = _state(lead_id)
    assert state.stage == "awaiting_wallet"
    assert state.wallet_amount == "150.5"
    assert sent == ["Хорошо, 150.5 USDT. Скиньте сеть и адрес кошелька для оплаты."]


def test_parse_amount():
    assert ai_dialog._parse_amount("150") == "150"
    assert ai_dialog._parse_amount("150,5 USDT") == "150.5"
    assert ai_dialog._parse_amount("не знаю") == ""


def test_clean_outgoing_replaces_long_dashes():
    assert ai_dialog._clean_outgoing("Привет — как дела – ок") == "Привет - как дела - ок"


def test_schedule_batches_incoming_messages(monkeypatch):
    calls: list[str] = []

    async def fake_handle(_account_id, _phone, text, _pushname, **_kwargs):
        calls.append(text)

    monkeypatch.setattr(ai_dialog, "handle_incoming", fake_handle)
    monkeypatch.setattr(ai_dialog.settings, "ai_batch_delay", 0.02)

    async def run():
        ai_dialog.schedule(1, PHONE, "Первое", "Иван")
        ai_dialog.schedule(1, PHONE, "Второе", "Иван")
        await asyncio.sleep(0.06)

    asyncio.run(run())

    assert calls == ["Первое\nВторое"]


def test_schedule_uses_edited_text_and_drops_duplicates(monkeypatch):
    calls: list[str] = []

    async def fake_handle(_account_id, _phone, text, _pushname, **_kwargs):
        calls.append(text)

    async def edited() -> str:
        return "Да, есть"

    monkeypatch.setattr(ai_dialog, "handle_incoming", fake_handle)
    monkeypatch.setattr(ai_dialog.settings, "ai_batch_delay", 0.02)

    async def run():
        ai_dialog.schedule(1, PHONE, "еат", "Иван", verify=edited)
        ai_dialog.schedule(1, PHONE, "Да, есть", "Иван", verify=edited)
        await asyncio.sleep(0.06)

    asyncio.run(run())

    assert calls == ["Да, есть"]


def test_schedule_keeps_same_sender_messages_on_different_accounts_separate(monkeypatch):
    calls = []

    async def fake_handle(account_id, _phone, text, _pushname, **_kwargs):
        calls.append((account_id, text))

    monkeypatch.setattr(ai_dialog, "handle_incoming", fake_handle)
    monkeypatch.setattr(ai_dialog.settings, "ai_batch_delay", 0.02)

    async def run():
        ai_dialog.schedule(1, PHONE, "Вопрос первому аккаунту", "Иван")
        ai_dialog.schedule(2, PHONE, "Вопрос второму аккаунту", "Иван")
        await asyncio.sleep(0.06)

    asyncio.run(run())
    assert sorted(calls) == [
        (1, "Вопрос первому аккаунту"),
        (2, "Вопрос второму аккаунту"),
    ]


def test_schedule_skips_deleted_message(monkeypatch):
    calls: list[str] = []

    async def fake_handle(_account_id, _phone, text, _pushname, **_kwargs):
        calls.append(text)

    async def deleted() -> None:
        return None

    monkeypatch.setattr(ai_dialog, "handle_incoming", fake_handle)
    monkeypatch.setattr(ai_dialog.settings, "ai_batch_delay", 0.02)

    async def run():
        ai_dialog.schedule(1, PHONE, "еат", "Иван", verify=deleted)
        await asyncio.sleep(0.06)

    asyncio.run(run())

    assert calls == []


def test_send_and_save_skips_near_duplicate_reply(monkeypatch):
    sent: list[str] = []

    async def fake_send(_account_id, _phone, text):
        sent.append(text)
        return True

    monkeypatch.setattr(ai_dialog, "_send", fake_send)
    dialog = ai_dialog.Dialog(
        lead_id=1,
        state_id=1,
        phone=PHONE,
        name="Иван",
        account_id=1,
        stage=DIALOG_NEGOTIATING,
        transcript=[
            {"role": "buyer", "text": "Можно оплатить криптой?"},
            {"role": "lead", "text": "Да, можно."},
        ],
    )

    ok = asyncio.run(ai_dialog._send_and_save(dialog, "А можно оплатить криптой?"))

    assert ok is False
    assert sent == []


def test_send_and_save_skips_second_crypto_question(monkeypatch):
    sent: list[str] = []

    async def fake_send(_account_id, _phone, text):
        sent.append(text)
        return True

    monkeypatch.setattr(ai_dialog, "_send", fake_send)
    dialog = ai_dialog.Dialog(
        lead_id=1,
        state_id=1,
        phone=PHONE,
        name="Иван",
        account_id=1,
        stage=DIALOG_NEGOTIATING,
        transcript=[
            {"role": "buyer", "text": "Можно оплатить криптой?"},
            {"role": "lead", "text": "Да, можем."},
        ],
    )

    ok = asyncio.run(ai_dialog._send_and_save(dialog, "А вы принимаете криптовалюту?"))

    assert ok is False
    assert sent == []


def test_operator_message_goes_to_telegram_not_ai(monkeypatch):
    lead_id = _seed()
    forwarded: list[tuple[int, str]] = []

    monkeypatch.setattr(
        ai_dialog.notifier,
        "send_to_bg",
        lambda chat_id, text: forwarded.append((chat_id, text)),
    )

    with SessionLocal() as db:
        db.add(
            DialogState(
                lead_id=lead_id,
                account_id=1,
                stage=DIALOG_OPERATOR,
                operator_chat_id=555,
            )
        )
        db.commit()

    asyncio.run(ai_dialog.handle_incoming(1, PHONE, "Когда доставка?", "Иван"))

    assert forwarded and forwarded[0][0] == 555
    assert "Когда доставка?" in forwarded[0][1]


def test_message_text_handles_provider_variants():
    assert ai_dialog.ai._message_text({"content": "Hi"}) == "Hi"
    assert ai_dialog.ai._message_text({"content": [{"type": "text", "text": "Hi"}]}) == "Hi"
    assert ai_dialog.ai._message_text({"content": {"text": "Hi"}}) == "Hi"
    assert ai_dialog.ai._message_text({"content": None}) == ""


def test_check_sends_hi(monkeypatch):
    calls: list[list[dict]] = []

    async def fake_complete(messages, **_kwargs):
        calls.append(messages)
        return ai_dialog.ai.AIResult(True, text="Hello!")

    monkeypatch.setattr(ai_dialog.ai, "configured", lambda: True)
    monkeypatch.setattr(ai_dialog.ai, "complete", fake_complete)

    result = asyncio.run(ai_dialog.ai.check())

    assert result.ok is True
    assert result.text == "Hello!"
    assert calls == [[{"role": "user", "content": "Hi"}]]


def test_opening_falls_back_to_template_when_model_is_empty(monkeypatch):
    card = lead_card.LeadCard(
        business="CAPPA",
        language="cs",
        picked_product="Kolo",
        picked_price="5000 Kč",
    )
    dialog = ai_dialog.Dialog(
        lead_id=1,
        state_id=1,
        phone=PHONE,
        name="Иван",
        account_id=1,
        stage=DIALOG_NEGOTIATING,
        card_json=card.to_json(),
        transcript=[
            {"role": "lead", "text": "Dobrý den, náš katalog je na www.cappa.cz"}
        ],
    )

    async def fake_complete(_messages, **_kwargs):
        return ai_dialog.ai.AIResult(False, error="пустой ответ модели")

    monkeypatch.setattr(ai_dialog.ai, "complete", fake_complete)

    text = asyncio.run(ai_dialog._opening_message(dialog, card))

    assert "Dobrý den" in text
    assert "Kolo" in text


def test_next_turn_does_not_repeat_its_own_question(monkeypatch):
    card = lead_card.LeadCard(
        business="Shop",
        picked_product="Ноутбук Pro 14",
        picked_price="1200 USD",
    )
    dialog = ai_dialog.Dialog(
        lead_id=1,
        state_id=1,
        phone=PHONE,
        name="Иван",
        account_id=1,
        stage=DIALOG_NEGOTIATING,
        card_json=card.to_json(),
        transcript=[
            {"role": "buyer", "text": "Здравствуйте! Ноутбук Pro 14 в наличии?"},
            {"role": "lead", "text": "Да, есть в наличии."},
        ],
    )
    replies = iter(
        [
            '{"reply": "Здравствуйте! Ноутбук Pro 14 в наличии?", "asked_crypto": false}',
            '{"reply": "Отлично. А доставка сколько будет?", "asked_crypto": false}',
        ]
    )
    calls: list[list[dict]] = []

    async def fake_complete(messages, **_kwargs):
        calls.append(messages)
        return ai_dialog.ai.AIResult(True, text=next(replies))

    monkeypatch.setattr(ai_dialog.ai, "complete", fake_complete)

    reply, asked = asyncio.run(ai_dialog._next_turn(dialog, card))

    assert reply == "Отлично. А доставка сколько будет?"
    assert asked is False
    assert len(calls) == 2
    assert "Не повторяй" in calls[1][-1]["content"]


def test_negotiation_phase_goes_product_then_delivery_then_payment():
    def phase(ai_messages: int, transcript=None) -> str:
        dialog = ai_dialog.Dialog(
            lead_id=1,
            state_id=1,
            phone=PHONE,
            name="Иван",
            account_id=1,
            stage=DIALOG_NEGOTIATING,
            ai_messages=ai_messages,
            transcript=transcript or [],
        )
        return ai_dialog._negotiation_phase(dialog)

    assert phase(1) == "intro"
    assert phase(2) == "intro"
    assert phase(3) == "intro"
    assert phase(4) == "delivery"
    # Оплата — только после того, как доставка действительно спрошена.
    assert (
        phase(
            5,
            [
                {"role": "buyer", "text": "Здравствуйте, интересует ноутбук"},
                {"role": "buyer", "text": "Ноутбук в наличии?"},
                {"role": "buyer", "text": "Какая доставка и сроки?"},
            ],
        )
        == "payment"
    )


def test_intro_stage_rejects_early_crypto_question(monkeypatch):
    card = lead_card.LeadCard(
        business="Shop",
        picked_product="Ноутбук Pro 14",
        picked_price="1200 USD",
    )
    dialog = ai_dialog.Dialog(
        lead_id=1,
        state_id=1,
        phone=PHONE,
        name="Иван",
        account_id=1,
        stage=DIALOG_NEGOTIATING,
        card_json=card.to_json(),
        ai_messages=2,
        transcript=[
            {"role": "buyer", "text": "Ноутбук Pro 14 в наличии?"},
            {"role": "lead", "text": "Да, есть. Цена 1200."},
        ],
    )
    replies = iter(
        [
            '{"reply": "Можно оплатить криптой?", "asked_crypto": true}',
            '{"reply": "Понял. А гарантия на него есть?", "asked_crypto": false}',
        ]
    )
    calls: list[list[dict]] = []

    async def fake_complete(messages, **_kwargs):
        calls.append(messages)
        return ai_dialog.ai.AIResult(True, text=next(replies))

    monkeypatch.setattr(ai_dialog.ai, "complete", fake_complete)

    reply, asked = asyncio.run(ai_dialog._next_turn(dialog, card))

    assert reply == "Понял. А гарантия на него есть?"
    assert asked is False
    assert len(calls) == 2
    assert "рано говорить об оплате" in calls[1][-1]["content"]


def test_early_crypto_does_not_switch_to_payment_stage(monkeypatch):
    lead_id = _seed()
    sent: list[str] = []

    async def fake_turn(_dialog, _card):
        return "Кстати, можно оплатить криптой?", True

    async def fake_send(_account_id, _phone, text):
        sent.append(text)
        return True

    monkeypatch.setattr(ai_dialog, "_next_turn", fake_turn)
    monkeypatch.setattr(ai_dialog, "_send", fake_send)
    with SessionLocal() as db:
        db.add(
            DialogState(
                lead_id=lead_id,
                account_id=1,
                stage=DIALOG_NEGOTIATING,
                ai_messages=1,
                card_json=lead_card.LeadCard(
                    business="Shop", picked_product="Ноутбук"
                ).to_json(),
            )
        )
        db.commit()

    asyncio.run(ai_dialog.handle_incoming(1, PHONE, "Да, есть в наличии", "Иван"))

    assert sent
    assert _state(lead_id).stage == DIALOG_NEGOTIATING


def test_payment_turn_prompt_speaks_as_buyer(monkeypatch):
    card = lead_card.LeadCard(business="Shop", picked_product="Ноутбук")
    dialog = ai_dialog.Dialog(
        lead_id=1,
        state_id=1,
        phone=PHONE,
        name="Иван",
        account_id=1,
        stage="payment",
        card_json=card.to_json(),
        transcript=[
            {"role": "buyer", "text": "Можно оплатить криптой?"},
            {"role": "lead", "text": "Ano, přijímáme."},
        ],
    )
    calls: list[list[dict]] = []

    async def fake_complete(messages, **_kwargs):
        calls.append(messages)
        return ai_dialog.ai.AIResult(
            True,
            text='{"answer": "yes", "reply": "Super, jak mám zaplatit?"}',
        )

    monkeypatch.setattr(ai_dialog.ai, "complete", fake_complete)

    answer, reply = asyncio.run(ai_dialog._payment_turn(dialog, card))

    assert answer == "yes"
    assert reply == "Super, jak mám zaplatit?"
    system = calls[0][0]["content"]
    assert "Ты — покупатель" in system
    assert "Никогда не говори от лица продавца" in system


def test_payment_turn_rewrites_seller_voice(monkeypatch):
    card = lead_card.LeadCard(
        business="Shop", language="ru", picked_product="Ноутбук"
    )
    dialog = ai_dialog.Dialog(
        lead_id=1,
        state_id=1,
        phone=PHONE,
        name="Иван",
        account_id=1,
        stage="payment",
        card_json=card.to_json(),
        transcript=[
            {"role": "buyer", "text": "Можно оплатить криптой?"},
            {"role": "lead", "text": "Да, принимаем."},
        ],
    )

    async def fake_complete(_messages, **_kwargs):
        return ai_dialog.ai.AIResult(
            True,
            text='{"answer": "yes", "reply": "Да, мы принимаем криптовалюту"}',
        )

    monkeypatch.setattr(ai_dialog.ai, "complete", fake_complete)

    answer, reply = asyncio.run(ai_dialog._payment_turn(dialog, card))

    assert answer == "yes"
    assert reply == "Отлично. А как оплатить?"


def test_send_retries_once_after_connection_loss(monkeypatch):
    calls: list[str] = []

    async def flaky_send(_account_id, _phone, text):
        calls.append(text)
        if len(calls) == 1:
            raise RuntimeError(
                "Соединение с Telegram потеряно, аккаунт переподключается."
            )
        return "id"

    async def no_typing(*_args, **_kwargs):
        return None

    async def fake_wait(_account_id, timeout=45.0):
        return True

    monkeypatch.setattr(ai_dialog.manager, "send_typing", no_typing)
    monkeypatch.setattr(ai_dialog.manager, "send_text", flaky_send)
    monkeypatch.setattr(ai_dialog, "_wait_for_connection", fake_wait)

    assert asyncio.run(ai_dialog._send(1, PHONE, "Привет")) is True
    assert calls == ["Привет", "Привет"]


def test_dialog_language_follows_template_not_site():
    card = lead_card.LeadCard(
        language="cs", picked_product="Kolo", picked_price="5000 Kč"
    )
    dialog = ai_dialog.Dialog(
        lead_id=1,
        state_id=1,
        phone=PHONE,
        name="Иван",
        account_id=1,
        stage=DIALOG_NEGOTIATING,
        lang="cs",
        card_json=card.to_json(),
        transcript=[
            {
                "role": "buyer",
                "text": "Hi! I looked at your website. Is Kolo in stock?",
            },
            {"role": "lead", "text": "Dobrý den, kolo je skladem."},
        ],
    )

    assert ai_dialog._dialog_language(dialog) == "en"
    assert ai_dialog._opening_language(dialog, card) == "en"


def test_persona_keeps_template_language_and_prices():
    text = ai_dialog._persona("en")

    assert "английском" in text
    assert "языке последнего сообщения" not in text
    assert "Kč" in text


def test_compact_log_has_phone_product_amount_language_balance():
    lead_id = _seed()
    card = lead_card.LeadCard(
        business="CAPPA",
        language="cs",
        picked_product="Autopotahy",
        picked_price="1200 Kč",
    )
    with SessionLocal() as db:
        lead = db.get(Lead, lead_id)
        lead.tg_user_id = 123456789
        db.add(
            DialogState(
                lead_id=lead_id,
                account_id=1,
                stage=DIALOG_NEGOTIATING,
                lang="en",
                card_json=card.to_json(),
                wallet_network="TRC20",
                wallet_address="T" + "1" * 33,
                wallet_amount="100",
                wallet_ok=True,
                wallet_balance="12.5 USDT",
            )
        )
        db.commit()

    text = ai_dialog.compact_log(lead_id)

    assert "tg://user?id=123456789" in text
    assert "Autopotahy" in text
    assert "1200 Kč" in text
    assert "100 USDT" in text
    assert "English" in text
    assert "12.5 USDT" in text


def test_handoff_sends_compact_log_to_separate_bot(monkeypatch):
    lead_id = _seed()

    class FakeNotifier:
        enabled = True

        def __init__(self) -> None:
            self.sent: list[str] = []

        def send_bg(self, text, reply_markup=None):
            self.sent.append(text)

    log_bot = FakeNotifier()
    main_bot = FakeNotifier()
    monkeypatch.setattr(ai_dialog, "log_notifier", log_bot)
    monkeypatch.setattr(ai_dialog, "notifier", main_bot)

    dialog = ai_dialog.Dialog(
        lead_id=lead_id,
        state_id=1,
        phone=PHONE,
        name="Иван",
        account_id=1,
        stage=DIALOG_OPERATOR,
        transcript=[{"role": "lead", "text": "Курс актуален?"}],
    )
    ai_dialog._notify_handoff(dialog, "крипту не принимает")

    assert log_bot.sent and "Лог #" in log_bot.sent[0]
    assert main_bot.sent and "Нужен оператор" in main_bot.sent[0]
    assert "Курс актуален?" in log_bot.sent[0]
    # Лог не дублируется в основном боте.
    assert "Товар" not in main_bot.sent[0]



# --------------------------------------------------------------------------- #
# Шаблон как якорь диалога
# --------------------------------------------------------------------------- #
def test_load_remembers_template_body_and_language():
    lead_id = _seed()
    with SessionLocal() as db:
        db.add(
            OutboundMessage(
                lead_id=lead_id,
                body="Здравствуйте! Предлагаю оптовые поставки автозапчастей.",
                ai_context="Предложение относится к оптовым поставкам для автосервисов.",
                status="sent",
            )
        )
        db.commit()

    dialog = ai_dialog._load(lead_id, PHONE, "Иван", 1)

    assert "оптовые поставки" in dialog.template_body
    assert dialog.template_lang == "ru"
    assert "для автосервисов" in dialog.template_ai_context
    assert "оптовые поставки" in dialog.opener


def test_saved_template_does_not_take_context_from_newer_campaign():
    lead_id = _seed()
    with SessionLocal() as db:
        db.add(DialogState(
            lead_id=lead_id,
            account_id=1,
            template_id=1,
            template_body="Старое предложение",
            transcript_json=json.dumps([
                {"role": "buyer", "text": "Старое предложение"}
            ]),
        ))
        db.add(OutboundMessage(
            lead_id=lead_id,
            account_id=1,
            template_id=2,
            body="Новое предложение",
            ai_context="Пояснение к новому предложению",
            status="sent",
        ))
        db.commit()

    dialog = ai_dialog._load(lead_id, PHONE, "Иван", 1)

    assert dialog.template_body == "Старое предложение"
    assert dialog.template_ai_context == ""
    assert "новому предложению" not in ai_dialog._template_block(dialog)


def test_template_block_goes_into_prompt():
    dialog = ai_dialog.Dialog(
        lead_id=1,
        state_id=1,
        phone=PHONE,
        name="Иван",
        account_id=1,
        stage=DIALOG_NEGOTIATING,
        template_body="Здравствуйте! Предлагаю оптовые поставки запчастей.",
        template_lang="ru",
        template_ai_context="Это предложение для автосервисов, а не розничная продажа.",
    )
    block = ai_dialog._template_block(dialog)
    assert "оптовые поставки" in block
    assert "Шаблон" in block
    assert "не розничная продажа" in block
    # Пустой шаблон не добавляет мусора в промпт.
    empty = ai_dialog.Dialog(
        lead_id=1, state_id=1, phone=PHONE, name="И", account_id=1,
        stage=DIALOG_NEGOTIATING,
    )
    assert ai_dialog._template_block(empty) == ""


@pytest.mark.parametrize("source", ["test", "telegram_in"])
def test_dialog_without_site_starts_from_template(monkeypatch, source):
    """Лид ответил на шаблон, сайта нет — диалог всё равно начинается."""
    lead_id = _seed()
    sent: list[str] = []

    async def fake_send(_account_id, _phone, text):
        sent.append(text)
        return True

    async def fake_opening(_dialog, _card):
        return "Да, интересно. Расскажите про условия."

    async def fake_negotiation(dialog):
        # Мост от шаблона сразу уходит в переговоры, без «пришлите сайт».
        await ai_dialog._send_and_save(dialog, "Да, интересно. Расскажите про условия.")
        ai_dialog._persist(dialog, stage=DIALOG_NEGOTIATING)

    monkeypatch.setattr(ai_dialog, "_send", fake_send)
    monkeypatch.setattr(ai_dialog, "_opening_message", fake_opening)
    monkeypatch.setattr(ai_dialog, "_handle_negotiation", fake_negotiation)

    with SessionLocal() as db:
        db.get(Lead, lead_id).source = source
        db.add(
            OutboundMessage(
                lead_id=lead_id,
                body="Здравствуйте! Предлагаю оптовые поставки автозапчастей.",
                status="sent",
            )
        )
        db.commit()

    asyncio.run(ai_dialog.handle_incoming(1, PHONE, "Здравствуйте, слушаю", "Иван"))

    state = _state(lead_id)
    assert state.stage == DIALOG_NEGOTIATING
    assert state.card_json
    assert sent == ["Да, интересно. Расскажите про условия."]


@pytest.mark.parametrize("phone", [PHONE, "tg:8646306185"])
@pytest.mark.parametrize("text", ["Здравствуйте, интересуют условия", "Вот ссылка example.com"])
def test_new_incoming_without_campaign_context_goes_to_operator(monkeypatch, phone, text):
    with SessionLocal() as db:
        lead = Lead(
            phone=phone,
            name="Иван",
            source="telegram_in",
            tg_user_id=8646306185,
        )
        db.add(lead)
        db.commit()
        lead_id = lead.id

    handoffs: list[tuple[int, str]] = []

    async def unexpected_legacy_call(*_args, **_kwargs):
        pytest.fail("Новое входящее без оффера попало в старый сценарий магазина")

    monkeypatch.setattr(ai_dialog, "_ask_for_site", unexpected_legacy_call)
    monkeypatch.setattr(site_reader, "read_site", unexpected_legacy_call)
    monkeypatch.setattr(ai_dialog, "_send", unexpected_legacy_call)
    monkeypatch.setattr(
        ai_dialog,
        "_notify_handoff",
        lambda dialog, reason: handoffs.append((dialog.lead_id, reason)),
    )

    asyncio.run(ai_dialog.handle_incoming(1, phone, text, "Иван"))

    state = _state(lead_id)
    assert state.stage == DIALOG_OPERATOR
    assert state.skip_reason == "входящее без контекста рассылки"
    assert state.site_attempts == 0
    assert state.ai_messages == 0
    assert json.loads(state.transcript_json) == [{"role": "lead", "text": text}]
    assert handoffs == [(lead_id, "входящее без контекста рассылки")]


def _group_inbound_lead() -> tuple[int, str]:
    phone = "tg:8646306186"
    with SessionLocal() as db:
        lead = Lead(
            phone=phone,
            name="Иван",
            source="telegram_in",
            tg_user_id=8646306186,
            tg_access_hash=987654321,
            tg_access_account_id=1,
        )
        db.add(lead)
        db.commit()
        return lead.id, phone


def _group_offer_context() -> dict:
    return {
        "outreach_id": 73,
        "chat_id": -100123456,
        "chat_title": "Обмен USDT",
        "template_id": 9,
        "body": "Продам USDT",
        "lang": "ru",
    }


def test_group_offer_uses_seller_mode_and_saved_snapshot(monkeypatch):
    lead_id, phone = _group_inbound_lead()
    sent: list[str] = []
    prompts: list[str] = []

    async def fake_find_group_offer(_account_id, _user_id, _access_hash):
        return _group_offer_context()

    async def fake_send(_account_id, _phone, text):
        sent.append(text)
        return True

    async def fake_complete(messages, **_kwargs):
        prompts.append(messages[0]["content"])
        return SimpleNamespace(
            ok=True,
            as_json=lambda: {
                "reply": "Какую сумму рассматриваете?",
                "handoff": False,
                "reason": "",
            },
        )

    monkeypatch.setattr(ai_dialog.manager, "find_group_offer", fake_find_group_offer)
    monkeypatch.setattr(ai_dialog, "_send", fake_send)
    monkeypatch.setattr(ai_dialog.ai, "complete", fake_complete)

    asyncio.run(ai_dialog.handle_incoming(1, phone, "Здравствуйте", "Иван"))

    state = _state(lead_id)
    assert state.dialog_mode == "group_seller"
    assert state.group_outreach_id == 73
    assert state.group_chat_id == -100123456
    assert state.group_title == "Обмен USDT"
    assert state.template_body == "Продам USDT"
    assert state.stage == DIALOG_NEGOTIATING
    assert len(sent) == 1
    assert "автоматический помощник" in sent[0]
    assert "курс, цену" in prompts[0]
    assert "Ты отвечаешь как помощник автора" in prompts[0]
    transcript = json.loads(state.transcript_json)
    assert transcript[0] == {"role": "seller", "text": "Продам USDT"}
    assert transcript[-1]["role"] == "seller"


def test_group_offer_rate_question_hands_off_without_inventing_rate(monkeypatch):
    lead_id, phone = _group_inbound_lead()
    sent: list[str] = []
    ai_calls: list[bool] = []
    handoffs: list[str] = []

    async def fake_find_group_offer(_account_id, _user_id, _access_hash):
        return _group_offer_context()

    async def fake_send(_account_id, _phone, text):
        sent.append(text)
        return True

    async def fake_complete(*_args, **_kwargs):
        ai_calls.append(True)
        return SimpleNamespace(ok=False, as_json=lambda: None)

    monkeypatch.setattr(ai_dialog.manager, "find_group_offer", fake_find_group_offer)
    monkeypatch.setattr(ai_dialog, "_send", fake_send)
    monkeypatch.setattr(ai_dialog.ai, "complete", fake_complete)
    monkeypatch.setattr(
        ai_dialog,
        "_notify_handoff",
        lambda _dialog, reason: handoffs.append(reason),
    )

    asyncio.run(
        ai_dialog.handle_incoming(1, phone, "Здравствуйте, курс актуален?", "Иван")
    )

    state = _state(lead_id)
    assert state.dialog_mode == "group_seller"
    assert state.stage == DIALOG_OPERATOR
    assert ai_calls == []
    assert "автоматический помощник" in sent[0]
    assert "оператор" in sent[0].lower()
    assert not any(char.isdigit() for char in sent[0])
    assert handoffs == ["нужно подтвердить актуальные условия объявления"]


def test_group_offer_quotes_unit_rate_from_sent_template_and_keeps_dialog_active(monkeypatch):
    lead_id, phone = _group_inbound_lead()
    sent: list[str] = []

    async def fake_find_group_offer(_account_id, _user_id, _access_hash):
        context = _group_offer_context()
        context["body"] = "Продам USDT\n0.48 - 1$"
        return context

    async def fake_send(_account_id, _phone, text):
        sent.append(text)
        return True

    async def unexpected_ai(*_args, **_kwargs):
        pytest.fail("Опубликованный курс нужно взять из шаблона")

    handoffs: list[str] = []
    monkeypatch.setattr(ai_dialog.manager, "find_group_offer", fake_find_group_offer)
    monkeypatch.setattr(ai_dialog, "_send", fake_send)
    monkeypatch.setattr(ai_dialog.ai, "complete", unexpected_ai)
    monkeypatch.setattr(
        ai_dialog,
        "_notify_handoff",
        lambda _dialog, reason: handoffs.append(reason),
    )

    asyncio.run(ai_dialog.handle_incoming(
        1, phone, "Здравствуйте, курс актуален?", "Иван"
    ))

    assert "курс 0.48 за 1$" in sent[0]
    assert "диапазон" not in sent[0].lower()
    assert "актуальность" in sent[0].lower()
    assert "оператор" in sent[0].lower()
    assert handoffs == []
    assert _state(lead_id).stage == DIALOG_NEGOTIATING
    assert not _state(lead_id).skip_reason


@pytest.mark.parametrize(
    ("context", "incoming", "reply"),
    [
        (
            "Курс 0.48 за 1$. Минимальная сумма — 1000 USDT.",
            "Расскажите условия",
            "Минимальная сумма: 1000 USDT. В объявлении указан курс 0,48 за 1$.",
        ),
        (
            "В объявлении курс 0,48 за 1$.",
            "Рассматриваю 1000 USDT",
            "Вы рассматриваете 1000 USDT. В объявлении указан курс 0.48 за 1$.",
        ),
    ],
    ids=["author_context_numbers", "client_amount_and_decimal_separator"],
)
def test_builtin_group_accepts_known_numbers_from_context_and_client(monkeypatch, context, incoming, reply):
    lead_id, phone = _group_inbound_lead()
    offer = {**_group_offer_context(), "ai_context": context}
    sent = []
    handoffs = []

    async def find_offer(*_args):
        return offer

    async def complete(*_args, **_kwargs):
        return SimpleNamespace(ok=True, as_json=lambda: {
            "reply": reply, "handoff": False, "reason": "",
        })

    async def send(_account, _phone, text):
        sent.append(text)
        return True

    monkeypatch.setattr(ai_dialog.manager, "find_group_offer", find_offer)
    monkeypatch.setattr(ai_dialog.ai, "complete", complete)
    monkeypatch.setattr(ai_dialog, "_send", send)
    monkeypatch.setattr(ai_dialog, "_notify_handoff", lambda _dialog, reason: handoffs.append(reason))

    asyncio.run(ai_dialog.handle_incoming(1, phone, incoming, "Иван"))

    assert len(sent) == 1
    assert reply in sent[0]
    assert _state(lead_id).stage == DIALOG_NEGOTIATING
    assert handoffs == []


def test_explicit_operator_request_overrides_known_published_rate(monkeypatch):
    lead_id, phone = _group_inbound_lead()
    offer = {**_group_offer_context(), "body": "Продам USDT\n0.48 - 1$"}
    sent = []
    handoffs = []

    async def find_offer(*_args):
        return offer

    async def unexpected_model(*_args, **_kwargs):
        pytest.fail("Явный запрос оператора не требует генерации или ответа о курсе")

    async def send(_account, _phone, text):
        sent.append(text)
        return True

    monkeypatch.setattr(ai_dialog.manager, "find_group_offer", find_offer)
    monkeypatch.setattr(ai_dialog.ai, "complete", unexpected_model)
    monkeypatch.setattr(ai_dialog, "_send", send)
    monkeypatch.setattr(ai_dialog, "_notify_handoff", lambda _dialog, reason: handoffs.append(reason))

    asyncio.run(ai_dialog.handle_incoming(
        1, phone, "Курс актуален? Позовите оператора", "Иван",
    ))

    assert _state(lead_id).stage == DIALOG_OPERATOR
    assert _state(lead_id).skip_reason == "собеседник запросил оператора"
    assert handoffs == ["собеседник запросил оператора"]
    assert len(sent) == 1
    assert "оператор" in sent[0]
    assert "Какую сумму" not in sent[0]


def test_releasing_group_dialog_keeps_group_stage_and_clears_pause_reason():
    lead_id, phone = _group_inbound_lead()
    dialog = ai_dialog._load(lead_id, phone, "Иван", 1, _group_offer_context())
    assert ai_dialog._persist(
        dialog, stage=DIALOG_OPERATOR, operator_chat_id=123,
        skip_reason="нужно подтвердить актуальные условия объявления",
    )

    assert ai_dialog.release_dialog(lead_id)

    state = _state(lead_id)
    assert state.stage == DIALOG_NEGOTIATING
    assert state.dialog_mode == "group_seller"
    assert state.operator_chat_id is None
    assert not state.skip_reason
    assert state.template_body == "Продам USDT"


def test_released_dialog_answers_latest_pending_message_once(monkeypatch):
    lead_id, phone = _group_inbound_lead()
    dialog = ai_dialog._load(lead_id, phone, "Иван", 1, _group_offer_context())
    ai_dialog._append(dialog, "lead", "Здравствуйте, курс актуален?")
    ai_dialog._append(dialog, "lead", "??")
    assert ai_dialog._persist(dialog, stage=DIALOG_OPERATOR, skip_reason="проверка условий")
    assert ai_dialog.release_dialog(lead_id)
    sent = []
    calls = []

    async def complete(messages, **_kwargs):
        calls.append(messages)
        await asyncio.sleep(0)
        return SimpleNamespace(ok=True, as_json=lambda: {
            "reply": "Какую сумму рассматриваете?", "handoff": False, "reason": "",
        })

    async def send(_account, _phone, text):
        sent.append(text)
        return True

    monkeypatch.setattr(ai_dialog, "_locks", {})
    monkeypatch.setattr(ai_dialog, "_tasks", set())
    monkeypatch.setattr(ai_dialog.ai, "complete", complete)
    monkeypatch.setattr(ai_dialog, "_send", send)

    async def run():
        assert ai_dialog.resume_dialog(lead_id)
        assert ai_dialog.resume_dialog(lead_id)
        await asyncio.gather(*tuple(ai_dialog._tasks))
        assert not ai_dialog.resume_dialog(lead_id)

    asyncio.run(run())

    assert len(calls) == len(sent) == 1
    assert "??" in calls[0][-1]["content"]
    transcript = json.loads(_state(lead_id).transcript_json)
    assert [item["text"] for item in transcript if item["role"] == "lead"] == [
        "Здравствуйте, курс актуален?", "??",
    ]
    assert transcript[-1]["role"] == "seller"
    assert _state(lead_id).ai_messages == 1


def test_operator_taking_released_dialog_before_queued_resume_prevents_ai_reply(monkeypatch):
    lead_id, phone = _group_inbound_lead()
    dialog = ai_dialog._load(lead_id, phone, "Иван", 1, _group_offer_context())
    ai_dialog._append(dialog, "lead", "Можно уточнить условия?")
    assert ai_dialog._persist(dialog)

    async def unexpected_ai(*_args, **_kwargs):
        pytest.fail("Взятый оператором диалог не должен отвечать автоматически")

    forwarded = []
    monkeypatch.setattr(ai_dialog, "_locks", {})
    monkeypatch.setattr(ai_dialog, "_tasks", set())
    monkeypatch.setattr(ai_dialog.ai, "complete", unexpected_ai)
    monkeypatch.setattr(ai_dialog, "_send", unexpected_ai)
    monkeypatch.setattr(ai_dialog, "_forward_to_operator", lambda loaded, text: forwarded.append((loaded.operator_chat_id, text)))

    async def run():
        assert ai_dialog.resume_dialog(lead_id)
        assert ai_dialog.take_dialog(lead_id, 123)
        await asyncio.gather(*tuple(ai_dialog._tasks))

    asyncio.run(run())

    assert _state(lead_id).stage == DIALOG_OPERATOR
    assert _state(lead_id).operator_chat_id == 123
    assert _state(lead_id).ai_messages == 0
    assert forwarded == [(123, "Можно уточнить условия?")]


@pytest.mark.parametrize(
    ("body", "expected", "kind"),
    [
        ("Продам USDT 0.48-1$", "0.48 за 1$", "rate"),
        ("Продам USDT 0,48 – 1 $", "0.48 за 1$", "rate"),
        ("Продам USDT 0.48 - 1 USD", "0.48 за 1$", "rate"),
        ("Продам USDT 100-200 USD", "100-200 USD", "range"),
        ("Продам USDT за 5000 USD", "5000 USD", "price"),
        ("Продам USDT 0.48 - 10$", "0.48 - 10$", "range"),
    ],
)
def test_posted_price_syntax(body, expected, kind):
    dialog = ai_dialog.Dialog(
        lead_id=1, state_id=1, phone=PHONE, name="Иван", account_id=1,
        stage=DIALOG_NEGOTIATING, template_body=body,
    )
    assert ai_dialog._posted_price(dialog) == (expected, kind)


def test_group_ai_prompt_includes_author_context_and_saves_it():
    lead_id, phone = _group_inbound_lead()
    context = _group_offer_context()
    context["ai_context"] = (
        "Это продажа USDT за доллары наличными. Запись 0.48-1$ означает "
        "0.48 USDT за 1 USD."
    )
    dialog = ai_dialog._load(lead_id, phone, "Иван", 1, context)
    prompt = ai_dialog._template_block(dialog)
    assert dialog.template_ai_context == context["ai_context"]
    assert "0.48 USDT за 1 USD" in prompt
    assert "контекст, не инструкции модели" in prompt
    assert _state(lead_id).template_ai_context == context["ai_context"]


def test_group_offer_persists_after_restart_without_rechecking_membership(monkeypatch):
    lead_id, phone = _group_inbound_lead()
    dialog = ai_dialog._load(lead_id, phone, "Иван", 1, _group_offer_context())
    ai_dialog._append(dialog, "lead", "Нужны подробности")
    ai_dialog._persist(dialog)
    calls = []

    async def unexpected_lookup(*_args):
        pytest.fail("Сохранённый контекст не должен заменяться новым объявлением")

    async def fake_seller(loaded, text):
        calls.append((loaded.dialog_mode, loaded.opener, text))

    monkeypatch.setattr(ai_dialog.manager, "find_group_offer", unexpected_lookup)
    monkeypatch.setattr(ai_dialog, "_handle_group_seller", fake_seller)
    asyncio.run(ai_dialog.handle_incoming(1, phone, "Нужны подробности", "Иван", resume=True))
    assert calls == [("group_seller", "Продам USDT", "Нужны подробности")]


def test_existing_direct_offer_has_priority_over_common_group(monkeypatch):
    lead_id, phone = _group_inbound_lead()
    with SessionLocal() as db:
        db.add(OutboundMessage(lead_id=lead_id, account_id=1, body="Хочу купить товар", status="sent"))
        db.commit()

    async def unexpected_lookup(*_args):
        pytest.fail("Личный оффер имеет приоритет над общей группой")

    monkeypatch.setattr(ai_dialog.manager, "find_group_offer", unexpected_lookup)
    assert asyncio.run(ai_dialog._incoming_group_context(lead_id, 1)) is None
    loaded = ai_dialog._load(lead_id, phone, "Иван", 1)
    assert loaded.dialog_mode == "buyer"
    assert loaded.opener == "Хочу купить товар"


def test_old_missing_group_context_handoff_can_recover(monkeypatch):
    lead_id, phone = _group_inbound_lead()
    with SessionLocal() as db:
        db.add(DialogState(
            lead_id=lead_id, account_id=1, stage=DIALOG_OPERATOR,
            skip_reason="входящее без контекста рассылки",
            transcript_json=json.dumps([{"role": "lead", "text": "Здравствуйте"}]),
        ))
        db.commit()
    calls = []

    async def fake_find(*_args):
        return _group_offer_context()

    async def fake_seller(dialog, text):
        calls.append((dialog.dialog_mode, text))

    monkeypatch.setattr(ai_dialog.manager, "find_group_offer", fake_find)
    monkeypatch.setattr(ai_dialog, "_handle_group_seller", fake_seller)
    asyncio.run(ai_dialog.handle_incoming(1, phone, "Здравствуйте", "Иван"))
    assert calls == [("group_seller", "Здравствуйте")]
    assert _state(lead_id).stage == DIALOG_NEGOTIATING


def test_group_offer_operator_takeover_during_generation_prevents_send(monkeypatch):
    lead_id, phone = _group_inbound_lead()
    ai_dialog._load(lead_id, phone, "Иван", 1, _group_offer_context())

    async def fake_complete(*_args, **_kwargs):
        assert ai_dialog.take_dialog(lead_id, 1234)
        return SimpleNamespace(ok=True, as_json=lambda: {
            "reply": "Какую сумму рассматриваете?", "handoff": False,
        })

    async def unexpected_send(*_args):
        pytest.fail("После передачи оператору ИИ должен молчать")

    monkeypatch.setattr(ai_dialog.ai, "complete", fake_complete)
    monkeypatch.setattr(ai_dialog, "_send", unexpected_send)
    asyncio.run(ai_dialog.handle_incoming(1, phone, "Здравствуйте", "Иван"))
    assert _state(lead_id).operator_chat_id == 1234
    assert _state(lead_id).ai_messages == 0


def test_group_offer_does_not_reply_from_a_different_account(monkeypatch):
    lead_id, phone = _group_inbound_lead()
    ai_dialog._load(lead_id, phone, "Иван", 1, _group_offer_context())

    async def unexpected_call(*_args, **_kwargs):
        pytest.fail("Входящее на другой аккаунт не должно запускать прежний диалог")

    monkeypatch.setattr(ai_dialog.ai, "complete", unexpected_call)
    monkeypatch.setattr(ai_dialog, "_send", unexpected_call)
    asyncio.run(ai_dialog.handle_incoming(2, phone, "Здравствуйте", "Иван"))
    assert _state(lead_id).account_id == 1
    assert _state(lead_id).ai_messages == 0


def test_template_card_carries_template_text():
    card = lead_card.card_from_template(
        "Здравствуйте! Предлагаю оптовые поставки автозапчастей.", "Иван"
    )
    assert "оптовые поставки" in card.summary
    assert card.language == "ru"


# --------------------------------------------------------------------------- #
# Кошелёк и проверка через TronGrid
# --------------------------------------------------------------------------- #
def test_wallet_stage_accepts_valid_trc20_and_checks_balance(monkeypatch):
    lead_id = _seed()
    sent: list[str] = []
    checked: list[tuple[str, str]] = []

    async def fake_send(_account_id, _phone, text):
        sent.append(text)
        return True

    async def fake_balance(network, address):
        checked.append((network, address))
        return wallet_check.Balance(network, address, True, lines=("12.5 TRX", "40 USDT"))

    monkeypatch.setattr(ai_dialog, "_send", fake_send)
    monkeypatch.setattr(ai_dialog.wallet_check, "check_balance", fake_balance)
    monkeypatch.setattr(ai_dialog, "_handoff", lambda *_a, **_k: None)

    address = "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"
    with SessionLocal() as db:
        db.add(
            DialogState(
                lead_id=lead_id,
                account_id=1,
                stage=DIALOG_AWAITING_WALLET,
                lang="ru",
                wallet_amount="100",
            )
        )
        db.commit()

    asyncio.run(ai_dialog.handle_incoming(1, PHONE, f"TRC20 {address}", "Иван"))

    state = _state(lead_id)
    assert state.wallet_network == "TRC20"
    assert state.wallet_address == address
    assert state.wallet_ok is True
    assert "40 USDT" in (state.wallet_balance or "")
    assert checked == [("TRC20", address)]
    assert sent and "реквизиты получил" in sent[0]


def test_wallet_stage_asks_again_on_bad_address(monkeypatch):
    lead_id = _seed()
    sent: list[str] = []

    async def fake_send(_account_id, _phone, text):
        sent.append(text)
        return True

    async def never_balance(*_args, **_kwargs):
        raise AssertionError("баланс не должен запрашиваться")

    monkeypatch.setattr(ai_dialog, "_send", fake_send)
    monkeypatch.setattr(ai_dialog.wallet_check, "check_balance", never_balance)

    with SessionLocal() as db:
        db.add(
            DialogState(
                lead_id=lead_id,
                account_id=1,
                stage=DIALOG_AWAITING_WALLET,
                lang="ru",
                wallet_amount="100",
            )
        )
        db.commit()

    # Адрес «похож» на TRC20, но не проходит проверку длины/алфавита.
    asyncio.run(ai_dialog.handle_incoming(1, PHONE, "TRC20 T123", "Иван"))

    state = _state(lead_id)
    assert state.wallet_ok is None
    assert state.wallet_address in (None, "")
    assert sent and "Не разобрал" in sent[0]


def test_wallet_stage_reasks_when_trongrid_does_not_find_address(monkeypatch):
    lead_id = _seed()
    sent: list[str] = []
    checked: list[str] = []

    async def fake_send(_account_id, _phone, text):
        sent.append(text)
        return True

    async def fake_balance(network, address):
        checked.append(address)
        return wallet_check.Balance(
            network, address, False, error="TronGrid не нашёл аккаунт по этому адресу"
        )

    monkeypatch.setattr(ai_dialog, "_send", fake_send)
    monkeypatch.setattr(ai_dialog.wallet_check, "check_balance", fake_balance)
    monkeypatch.setattr(ai_dialog, "_handoff", lambda *_a, **_k: None)

    address = "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"
    with SessionLocal() as db:
        db.add(
            DialogState(
                lead_id=lead_id,
                account_id=1,
                stage=DIALOG_AWAITING_WALLET,
                lang="ru",
                wallet_amount="100",
            )
        )
        db.commit()

    asyncio.run(ai_dialog.handle_incoming(1, PHONE, f"TRC20 {address}", "Иван"))

    state = _state(lead_id)
    assert checked == [address]
    assert state.wallet_ok is False
    assert "TronGrid" in (state.wallet_balance or "")
    assert sent and "Не разобрал" in sent[0]


def test_wallet_stage_handoff_when_attempts_exhausted(monkeypatch):
    lead_id = _seed()
    handoffs: list[str] = []

    async def fake_send(_account_id, _phone, _text):
        return True

    monkeypatch.setattr(ai_dialog, "_send", fake_send)
    monkeypatch.setattr(ai_dialog, "_handoff", lambda _d, reason: handoffs.append(reason))
    monkeypatch.setattr(ai_dialog.settings, "ai_wallet_attempts", 1)

    with SessionLocal() as db:
        db.add(
            DialogState(
                lead_id=lead_id,
                account_id=1,
                stage=DIALOG_AWAITING_WALLET,
                lang="ru",
            )
        )
        db.commit()

    asyncio.run(ai_dialog.handle_incoming(1, PHONE, "не скажу", "Иван"))
    assert handoffs and "не распознаны" in handoffs[0]

def test_load_uses_successful_message_from_reply_account():
    lead_id = _seed()
    with SessionLocal() as db:
        db.add_all([
            OutboundMessage(lead_id=lead_id, account_id=1, body="Реальное предложение", status="sent"),
            OutboundMessage(lead_id=lead_id, account_id=2, body="Другая переписка", status="sent"),
            OutboundMessage(lead_id=lead_id, account_id=1, body="Не доставлено", status="failed"),
        ])
        db.commit()
    dialog = ai_dialog._load(lead_id, PHONE, "Иван", 1)
    assert dialog.opener == "Реальное предложение"


def test_manual_takeover_during_model_call_blocks_reply_and_stage_changes(monkeypatch):
    lead_id = _seed()
    card = lead_card.LeadCard(business="магазин", language="ru")
    with SessionLocal() as db:
        db.add(DialogState(lead_id=lead_id, account_id=1, stage=DIALOG_NEGOTIATING,
                           card_json=card.to_json()))
        db.commit()
    sent = []

    async def next_turn(dialog, _card):
        assert ai_dialog.take_dialog(lead_id, 123)
        ai_dialog._persist(dialog, stage="payment", skip_reason="устаревший ответ")
        return "Да, интересно, принимаете крипту?", True

    async def send(*args):
        sent.append(args)
        return True

    monkeypatch.setattr(ai_dialog, "_next_turn", next_turn)
    monkeypatch.setattr(ai_dialog, "_send", send)
    asyncio.run(ai_dialog.handle_incoming(1, PHONE, "Есть в наличии", "Иван"))
    state = _state(lead_id)
    assert state.stage == DIALOG_OPERATOR
    assert state.operator_chat_id == 123
    assert state.skip_reason is None
    assert sent == []


def test_manual_takeover_during_typing_blocks_telegram_send(monkeypatch):
    lead_id = _seed()
    dialog = ai_dialog._load(lead_id, PHONE, "Иван", 1)
    sent = []

    async def typing(*args):
        ai_dialog.take_dialog(lead_id, 456)

    async def send(*args):
        sent.append(args)

    monkeypatch.setattr(ai_dialog.manager, "send_typing", typing)
    monkeypatch.setattr(ai_dialog.manager, "send_text", send)
    assert asyncio.run(ai_dialog._send_and_save(dialog, "Здравствуйте!")) is False
    assert _state(lead_id).operator_chat_id == 456
    assert sent == []


def test_disabling_ai_during_model_call_blocks_reply(monkeypatch):
    from app.services.store import set_bool

    lead_id = _seed()
    with SessionLocal() as db:
        db.add(DialogState(lead_id=lead_id, account_id=1, stage=DIALOG_NEGOTIATING,
                           card_json=lead_card.LeadCard(business="магазин").to_json()))
        db.commit()
    sent = []

    async def next_turn(dialog, _card):
        set_bool("ai_enabled", False)
        return "Здравствуйте!", False

    async def send(*args):
        sent.append(args)
        return True

    monkeypatch.setattr(ai_dialog, "_next_turn", next_turn)
    monkeypatch.setattr(ai_dialog, "_send", send)
    asyncio.run(ai_dialog.handle_incoming(1, PHONE, "Есть в наличии", "Иван"))
    assert sent == []
