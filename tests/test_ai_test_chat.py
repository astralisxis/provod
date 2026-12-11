from __future__ import annotations

import asyncio
import json
import re
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.db import Base, SessionLocal, init_db
from app.main import app
from app.models import (
    Account, AiTestChat, DialogState, EventLog, Lead, OutboundMessage, Reply, Template,
)
from app.services import ai, ai_dialog, ai_test_chat
from app.services.store import set_many
from app.services.telegram import manager


BODY = "Продам USDT\n0.48 - 1$"
CONTEXT = "Это 0.48 USDT за 1 USD. Минимум 200 USDT."
CUSTOM = {
    "ai_dialog_mode": "custom",
    "ai_dialog_prompt": "Ты помощник автора объявления. Ответь на вопрос клиента.",
    "ai_dialog_steps": "Уточни сумму, затем город. Потом передай заявку человеку.",
    "ai_dialog_behavior": "Пиши коротко, спокойно и без повторного приветствия.",
}


@pytest.fixture(autouse=True)
def clean_db(monkeypatch):
    init_db()
    with SessionLocal() as db:
        for table in reversed(Base.metadata.sorted_tables):
            db.execute(table.delete())
        db.commit()
    monkeypatch.setattr(manager, "_runtimes", {})
    monkeypatch.setattr(ai, "configured", lambda: True)

    async def no_telegram(*_args, **_kwargs):
        pytest.fail("Чат внутри панели не должен обращаться к Telegram")

    def no_notification(*_args, **_kwargs):
        pytest.fail("Тестовая переписка не должна уведомлять реального оператора")

    for method in ("send_text", "send_typing", "find_group_offer", "is_live"):
        monkeypatch.setattr(manager, method, no_telegram)
    monkeypatch.setattr(ai_dialog.notifier, "send_bg", no_notification)
    monkeypatch.setattr(ai_dialog.log_notifier, "send_bg", no_notification)
    set_many(CUSTOM)


@pytest.fixture
def client():
    client = TestClient(app, follow_redirects=False)
    assert client.post("/login", data={"password": "test-password"}).status_code == 303
    yield client
    client.close()


def _create(client, **overrides):
    response = client.post("/ai/test/chats", data={"body": BODY, "ai_context": CONTEXT, **overrides})
    assert response.status_code == 201, response.text
    snapshot = response.json()
    assert str(UUID(snapshot["id"])) == snapshot["id"]
    return snapshot


def _message(client, chat, text="Здравствуйте", *, request_id=None, revision=None):
    return client.post(
        f"/ai/test/chats/{chat['id']}/messages",
        data={
            "text": text,
            "request_id": request_id or str(uuid4()),
            "revision": chat["revision"] if revision is None else revision,
        },
    )


def _result(reply, *, handoff=False, reason=""):
    return ai.AIResult(True, text=json.dumps({"reply": reply, "handoff": handoff, "reason": reason}, ensure_ascii=False))


def _business_rows():
    with SessionLocal() as db:
        return {
            model.__tablename__: [dict(row) for row in db.execute(select(model.__table__)).mappings()]
            for model in (Account, Lead, DialogState, OutboundMessage, Reply, EventLog)
        }


def _template():
    with SessionLocal() as db:
        template = Template(name="Продажа USDT", body=BODY, ai_context=CONTEXT)
        db.add(template)
        db.commit()
        return template.id


def test_create_uses_saved_template_snapshot_and_survives_template_edit(client):
    template_id = _template()
    response = client.post("/ai/test/chats", data={"template_id": str(template_id)})
    assert response.status_code == 201
    chat = response.json()
    assert chat["title"] == "Продажа USDT"
    assert chat["template_id"] == template_id
    assert chat["body"] == BODY
    assert chat["ai_context"] == CONTEXT
    assert chat["dialog_mode"] == "group_seller"
    assert chat["lang"] == "ru"
    assert chat["messages"] == [{"role": "offer", "text": BODY}]
    assert chat["ai_messages"] == 0
    assert chat["revision"] == 0
    assert chat["stage_label"]
    assert chat["updated_at"]

    with SessionLocal() as db:
        template = db.get(Template, template_id)
        template.body = "Изменённое объявление"
        template.ai_context = "Другой контекст"
        db.commit()
    assert client.get(f"/ai/test/chats/{chat['id']}").json() == chat


def test_template_can_be_overridden_without_changing_original(client):
    template_id = _template()
    chat = _create(client, template_id=str(template_id), body="Buy office chairs", ai_context="Need delivery", lang="en", dialog_mode="buyer")
    assert chat["body"] == "Buy office chairs"
    assert chat["ai_context"] == "Need delivery"
    assert chat["lang"] == "en"
    assert chat["dialog_mode"] == "buyer"
    with SessionLocal() as db:
        assert db.get(Template, template_id).body == BODY
        assert db.get(Template, template_id).ai_context == CONTEXT


def test_explicit_empty_context_clears_template_context(client):
    response = client.post("/ai/test/chats", data={"template_id": str(_template()), "ai_context": ""})
    assert response.status_code == 201
    assert response.json()["ai_context"] == ""


def test_roundtrip_uses_saved_custom_policy_and_history_without_live_side_effects(client, monkeypatch):
    before = _business_rows()
    calls = []
    replies = iter(["Какую сумму рассматриваете?", "В каком городе вам удобен обмен?"])

    async def complete(messages, **_kwargs):
        calls.append(messages)
        return _result(next(replies))

    monkeypatch.setattr(ai, "complete", complete)
    set_many({"ai_enabled": "0"})
    chat = _create(client)
    first = _message(client, chat)
    assert first.status_code == 200, first.text
    chat = first.json()
    second = _message(client, chat, "Хочу 300 USDT")
    assert second.status_code == 200, second.text
    chat = second.json()
    assert chat["messages"] == [
        {"role": "offer", "text": BODY},
        {"role": "client", "text": "Здравствуйте"},
        {"role": "ai", "text": "Какую сумму рассматриваете?"},
        {"role": "client", "text": "Хочу 300 USDT"},
        {"role": "ai", "text": "В каком городе вам удобен обмен?"},
    ]
    assert chat["ai_messages"] == 2
    assert chat["revision"] == 2
    assert chat["stage"] == "negotiating"
    assert client.get(f"/ai/test/chats/{chat['id']}").json() == chat
    assert len(calls) == 2
    system = "\n".join(item["content"] for item in calls[-1] if item["role"] == "system")
    for key in ("ai_dialog_prompt", "ai_dialog_steps", "ai_dialog_behavior"):
        assert CUSTOM[key] in system
    facts = json.loads(next(item["content"] for item in calls[-1] if item["role"] == "user"))
    assert facts["sent_template"] == BODY
    assert facts["template_context"] == CONTEXT
    assert {item["speaker"] for item in facts["history"]} == {"us", "contact"}
    assert facts["history"][-2:][0]["text"] == "Какую сумму рассматриваете?"
    assert facts["history"][-1]["text"] == "Хочу 300 USDT"
    assert _business_rows() == before
    with SessionLocal() as db:
        assert db.query(AiTestChat).count() == 1


def test_duplicate_message_request_is_idempotent_and_reused_id_with_other_text_conflicts(client, monkeypatch):
    calls = []

    async def complete(*_args, **_kwargs):
        calls.append(True)
        return _result("Какой город вам удобен?")

    monkeypatch.setattr(ai, "complete", complete)
    chat = _create(client)
    request_id = str(uuid4())
    first = _message(client, chat, request_id=request_id)
    duplicate = _message(client, chat, request_id=request_id)
    assert first.status_code == duplicate.status_code == 200
    assert duplicate.json() == first.json()
    conflict = _message(client, first.json(), "Другой текст", request_id=request_id)
    assert conflict.status_code == 409
    assert len(calls) == 1
    assert client.get(f"/ai/test/chats/{chat['id']}").json() == first.json()


def test_retry_of_older_completed_request_never_generates_or_duplicates_history(client, monkeypatch):
    calls = []
    replies = iter(["Какую сумму рассматриваете?", "В каком городе вам удобен обмен?"])

    async def complete(*_args, **_kwargs):
        calls.append(True)
        return _result(next(replies))

    monkeypatch.setattr(ai, "complete", complete)
    initial = _create(client)
    first_id, second_id = str(uuid4()), str(uuid4())
    first = _message(client, initial, "Здравствуйте", request_id=first_id)
    assert first.status_code == 200
    second = _message(client, first.json(), "Хочу 300 USDT", request_id=second_id)
    assert second.status_code == 200
    current = second.json()
    assert set(current["completed_request_ids"]) == {first_id, second_id}

    retry = _message(client, current, "Здравствуйте", request_id=first_id)
    assert retry.status_code == 200
    assert retry.json() == current
    conflict = _message(client, current, "Другой текст первого запроса", request_id=first_id)
    assert conflict.status_code == 409
    assert len(calls) == 2
    assert current["revision"] == 2
    assert len(current["messages"]) == 5
    assert client.get(f"/ai/test/chats/{initial['id']}").json() == current


def test_reset_clears_all_completed_request_ids_and_allows_id_reuse(client, monkeypatch):
    calls = []
    replies = iter(["Какую сумму рассматриваете?", "В каком городе вам удобен обмен?"])

    async def complete(*_args, **_kwargs):
        calls.append(True)
        return _result(next(replies))

    monkeypatch.setattr(ai, "complete", complete)
    initial = _create(client)
    request_id = str(uuid4())
    first = _message(client, initial, "Здравствуйте", request_id=request_id)
    assert first.status_code == 200
    assert first.json()["completed_request_ids"] == [request_id]
    reset = client.post(f"/ai/test/chats/{initial['id']}/reset", data={"revision": first.json()["revision"]})
    assert reset.status_code == 200
    restarted = reset.json()
    assert restarted["completed_request_ids"] == []
    assert restarted["messages"] == [{"role": "offer", "text": BODY}]

    reused = _message(client, restarted, "Хочу обсудить другой вопрос", request_id=request_id)
    assert reused.status_code == 200
    assert len(calls) == 2
    assert reused.json()["completed_request_ids"] == [request_id]
    assert reused.json()["messages"] == [
        {"role": "offer", "text": BODY},
        {"role": "client", "text": "Хочу обсудить другой вопрос"},
        {"role": "ai", "text": "В каком городе вам удобен обмен?"},
    ]


def test_stale_message_and_reset_revision_cannot_overwrite_chat(client, monkeypatch):
    calls = []

    async def complete(*_args, **_kwargs):
        calls.append(True)
        return _result("Какую сумму рассматриваете?")

    monkeypatch.setattr(ai, "complete", complete)
    initial = _create(client)
    response = _message(client, initial)
    assert response.status_code == 200
    current = response.json()
    assert _message(client, initial, "Устаревшая вкладка").status_code == 409
    assert client.post(f"/ai/test/chats/{initial['id']}/reset", data={"revision": initial["revision"]}).status_code == 409
    assert len(calls) == 1
    assert client.get(f"/ai/test/chats/{initial['id']}").json() == current


def test_builtin_group_handoff_stops_test_until_reset_without_touching_real_dialog(client, monkeypatch):
    before = _business_rows()
    set_many({"ai_dialog_mode": "builtin"})

    async def no_model(*_args, **_kwargs):
        pytest.fail("Встроенный ответ на вопрос о курсе берётся из объявления")

    monkeypatch.setattr(ai, "complete", no_model)
    initial = _create(client, body="Продам USDT", ai_context="Обмен в Москве")
    response = _message(client, initial, "Курс актуален?")
    assert response.status_code == 200, response.text
    handoff = response.json()
    assert handoff["stage"] == "operator"
    assert handoff["handoff_reason"]
    assert not any(char.isdigit() for char in handoff["messages"][-1]["text"])
    assert handoff["ai_messages"] == 1
    assert _message(client, handoff, "Продолжим").status_code == 409

    reset = client.post(f"/ai/test/chats/{initial['id']}/reset", data={"revision": handoff["revision"]})
    assert reset.status_code == 200
    restarted = reset.json()
    assert restarted["messages"] == [{"role": "offer", "text": initial["body"]}]
    assert restarted["stage"] == "negotiating"
    assert not restarted["handoff_reason"]
    assert restarted["ai_messages"] == 0
    assert restarted["revision"] > handoff["revision"]
    assert restarted["body"] == initial["body"]
    assert restarted["ai_context"] == initial["ai_context"]
    assert _message(client, restarted, "Какой курс?").status_code == 200
    assert _business_rows() == before


def test_builtin_published_rate_question_keeps_test_chat_active(client, monkeypatch):
    before = _business_rows()
    set_many({"ai_dialog_mode": "builtin"})

    async def no_model(*_args, **_kwargs):
        pytest.fail("Известный курс берётся из объявления")

    monkeypatch.setattr(ai, "complete", no_model)
    initial = _create(client)
    response = _message(client, initial, "Здравствуйте, курс 0.48 актуальный?")
    assert response.status_code == 200, response.text
    chat = response.json()
    assert chat["stage"] == "negotiating"
    assert not chat["handoff_reason"]
    assert "0.48 за 1$" in chat["messages"][-1]["text"]
    assert "Какую сумму" in chat["messages"][-1]["text"]
    assert _business_rows() == before


def test_custom_handoff_is_visible_in_panel_chat(client, monkeypatch):
    before = _business_rows()

    async def complete(*_args, **_kwargs):
        return _result("Условия уточнит оператор.", handoff=True, reason="нужна проверка условий")

    monkeypatch.setattr(ai, "complete", complete)
    chat = _create(client)
    response = _message(client, chat)
    assert response.status_code == 200
    assert response.json()["stage"] == "operator"
    assert response.json()["handoff_reason"] == "нужна проверка условий"
    assert response.json()["messages"][-1] == {"role": "ai", "text": "Условия уточнит оператор."}
    assert _business_rows() == before


def test_builtin_direct_scenario_runs_without_creating_a_real_lead(client, monkeypatch):
    set_many({"ai_dialog_mode": "builtin"})
    before = _business_rows()
    calls = []

    async def complete(messages, **_kwargs):
        calls.append(messages)
        return ai.AIResult(True, text=json.dumps({"reply": "Какие условия доставки?", "asked_crypto": False}, ensure_ascii=False))

    monkeypatch.setattr(ai, "complete", complete)
    chat = _create(client, body="Здравствуйте, интересуют офисные кресла", dialog_mode="buyer")
    response = _message(client, chat, "Да, кресла есть в наличии")
    assert response.status_code == 200, response.text
    assert response.json()["stage"] == "negotiating"
    assert response.json()["messages"][-1] == {"role": "ai", "text": "Какие условия доставки?"}
    assert len(calls) == 1
    assert _business_rows() == before


def test_model_failure_is_reported_as_test_handoff_without_a_fabricated_reply(client, monkeypatch):
    async def complete(*_args, **_kwargs):
        return ai.AIResult(False, error="timeout")

    monkeypatch.setattr(ai, "complete", complete)
    chat = _create(client)
    response = _message(client, chat, "Хочу уточнить условия")
    assert response.status_code == 200, response.text
    snapshot = response.json()
    assert snapshot["stage"] == "operator"
    assert snapshot["handoff_reason"]
    assert snapshot["ai_messages"] == 0
    assert snapshot["messages"] == [
        {"role": "offer", "text": BODY},
        {"role": "client", "text": "Хочу уточнить условия"},
    ]
    assert snapshot["busy"] is False


def test_missing_api_key_does_not_save_half_turn(client, monkeypatch):
    chat = _create(client)
    monkeypatch.setattr(ai, "configured", lambda: False)

    async def no_model(*_args, **_kwargs):
        pytest.fail("Без API-ключа модель не должна вызываться")

    monkeypatch.setattr(ai, "complete", no_model)
    response = _message(client, chat)
    assert response.status_code == 503
    assert client.get(f"/ai/test/chats/{chat['id']}").json() == chat


def test_selected_chat_is_restored_on_test_page(client):
    chat = _create(client, body="Сохранённое объявление для теста")
    response = client.get(f"/ai/test?chat_id={chat['id']}")
    assert response.status_code == 200
    assert chat["id"] in response.text
    script = re.search(r'<script\b[^>]*\bid="ai-test-data"[^>]*>(.*?)</script>', response.text, re.S)
    assert script is not None
    assert json.loads(script.group(1))["selected"] == chat
    assert "/ai/test/send" not in response.text
    assert 'name="phone"' not in response.text
    assert 'name="account_id"' not in response.text


@pytest.mark.parametrize(
    "data",
    [
        {"body": "   "},
        {"body": "x" * 4001},
        {"body": BODY, "ai_context": "x" * 4001},
        {"body": BODY, "lang": "x" * 17},
        {"body": BODY, "dialog_mode": "unknown"},
        {"body": BODY, "template_id": "invalid"},
        {"body": BODY, "template_id": "-1"},
    ],
    ids=["empty_offer", "offer_too_long", "context_too_long", "language_too_long", "unknown_mode", "bad_template", "negative_template"],
)
def test_invalid_create_does_not_save_chat(client, data):
    assert client.post("/ai/test/chats", data=data).status_code == 422
    with SessionLocal() as db:
        assert db.query(AiTestChat).count() == 0


def test_unknown_template_and_chat_are_not_found(client):
    assert client.post("/ai/test/chats", data={"template_id": "999999"}).status_code == 404
    chat_id = str(uuid4())
    assert client.get(f"/ai/test/chats/{chat_id}").status_code == 404
    assert client.post(f"/ai/test/chats/{chat_id}/messages", data={"text": "Привет", "request_id": str(uuid4()), "revision": 0}).status_code == 404
    assert client.post(f"/ai/test/chats/{chat_id}/reset", data={"revision": 0}).status_code == 404


@pytest.mark.parametrize(
    "overrides",
    [
        {"text": "   "}, {"text": "x" * 2001}, {"request_id": "invalid"},
        {"revision": -1}, {"revision": "invalid"},
    ],
    ids=["empty_text", "message_too_long", "bad_request_id", "negative_revision", "non_integer_revision"],
)
def test_invalid_message_does_not_change_saved_chat(client, monkeypatch, overrides):
    chat = _create(client)

    async def no_model(*_args, **_kwargs):
        pytest.fail("Некорректное сообщение не должно вызывать модель")

    monkeypatch.setattr(ai, "complete", no_model)
    data = {"text": "Здравствуйте", "request_id": str(uuid4()), "revision": chat["revision"], **overrides}
    assert client.post(f"/ai/test/chats/{chat['id']}/messages", data=data).status_code == 422
    assert client.get(f"/ai/test/chats/{chat['id']}").json() == chat


def test_test_endpoints_require_panel_authentication(client):
    chat = _create(client)
    unauthenticated = TestClient(app, follow_redirects=False)
    try:
        requests = [
            ("get", "/ai/test", {}),
            ("post", "/ai/test/chats", {"body": BODY}),
            ("get", f"/ai/test/chats/{chat['id']}", {}),
            ("post", f"/ai/test/chats/{chat['id']}/messages", {"text": "Привет", "request_id": str(uuid4()), "revision": 0}),
            ("post", f"/ai/test/chats/{chat['id']}/reset", {"revision": 0}),
        ]
        for method, url, data in requests:
            response = getattr(unauthenticated, method)(url, **({"data": data} if method == "post" else {}))
            assert response.status_code == 303
            assert response.headers["location"] == "/login"
    finally:
        unauthenticated.close()
    assert client.get(f"/ai/test/chats/{chat['id']}").json() == chat


@pytest.mark.parametrize("url", ["/ai/test/send", "/ai/test/1/reply", "/ai/test/1/reset"])
def test_old_test_endpoints_cannot_send_or_reset_real_dialogs(client, url):
    with SessionLocal() as db:
        lead = Lead(phone="+79991234567", name="Действующий лид", source="ai_test")
        db.add(lead)
        db.flush()
        db.add(DialogState(lead_id=lead.id, stage="operator", operator_chat_id=1234))
        db.commit()
    before = _business_rows()
    response = client.post(url, data={"phone": "+79991234567", "account_id": 1, "message": "Привет", "text": "Ответ"})
    assert response.status_code == 410
    assert _business_rows() == before


def test_parallel_chat_turns_keep_history_and_simulation_context_separate(monkeypatch):
    first = ai_test_chat.create_chat(body="Продам USDT", ai_context="Объявление первого теста")
    second = ai_test_chat.create_chat(body="Продам TRX", ai_context="Объявление второго теста")
    entered = set()

    async def run_parallel():
        both_entered = asyncio.Event()

        async def complete(messages, **_kwargs):
            facts = json.loads(next(item["content"] for item in messages if item["role"] == "user"))
            body = facts["sent_template"]
            entered.add(body)
            if len(entered) == 2:
                both_entered.set()
            await asyncio.wait_for(both_entered.wait(), timeout=5)
            return _result("Рассмотрим ваш запрос по USDT." if "USDT" in body else "Рассмотрим ваш запрос по TRX.")

        monkeypatch.setattr(ai, "complete", complete)
        return await asyncio.gather(
            ai_test_chat.send_message(first["id"], text="Первый вопрос", request_id=str(uuid4()), revision=0),
            ai_test_chat.send_message(second["id"], text="Второй вопрос", request_id=str(uuid4()), revision=0),
        )

    results = asyncio.run(run_parallel())
    assert results[0]["messages"][-1] == {"role": "ai", "text": "Рассмотрим ваш запрос по USDT."}
    assert results[1]["messages"][-1] == {"role": "ai", "text": "Рассмотрим ваш запрос по TRX."}
    assert "Второй вопрос" not in json.dumps(results[0]["messages"], ensure_ascii=False)
    assert "Первый вопрос" not in json.dumps(results[1]["messages"], ensure_ascii=False)
    assert all(not rows for rows in _business_rows().values())


def test_inflight_turn_blocks_second_message_and_reset(monkeypatch):
    chat = ai_test_chat.create_chat(body=BODY, ai_context=CONTEXT)

    async def run_busy():
        entered = asyncio.Event()
        release = asyncio.Event()

        async def complete(*_args, **_kwargs):
            entered.set()
            await asyncio.wait_for(release.wait(), timeout=5)
            return _result("Какую сумму рассматриваете?")

        monkeypatch.setattr(ai, "complete", complete)
        first = asyncio.create_task(ai_test_chat.send_message(chat["id"], text="Привет", request_id=str(uuid4()), revision=0))
        await asyncio.wait_for(entered.wait(), timeout=5)
        try:
            with pytest.raises(ai_test_chat.ChatError) as second:
                await ai_test_chat.send_message(chat["id"], text="Ещё вопрос", request_id=str(uuid4()), revision=0)
            assert second.value.status == 409
            with pytest.raises(ai_test_chat.ChatError) as reset:
                ai_test_chat.reset_chat(chat["id"], revision=0)
            assert reset.value.status == 409
        finally:
            release.set()
        return await first

    result = asyncio.run(run_busy())
    assert result["revision"] == 1
    assert [item["role"] for item in result["messages"]] == ["offer", "client", "ai"]
    assert result["busy"] is False
