from __future__ import annotations

import asyncio

import pytest

from app.db import Base, SessionLocal, init_db
from app.models import (
    CHAT_APPROVED,
    CHAT_PENDING,
    CHAT_REJECTED,
    CHAT_SENT,
    GROUP_ACTIVE,
    GROUP_DONE,
    GROUP_SEND_SENT,
    Account,
    GroupOutreach,
    GroupSendLog,
    ParsedChat,
    ParseJob,
    Template,
    TemplateVersion,
)
from app.services import chat_eval, group_sender, parser


@pytest.fixture(autouse=True)
def clean_db():
    init_db()
    with SessionLocal() as db:
        for table in reversed(Base.metadata.sorted_tables):
            db.execute(table.delete())
        db.commit()
    yield


def _account(label: str = "parser") -> int:
    with SessionLocal() as db:
        row = Account(label=label, status="connected")
        db.add(row)
        db.commit()
        return row.id


# --------------------------------------------------------------- keywords --
def test_parse_keywords_splits_and_dedupes():
    words = parser.parse_keywords("крипта, обмен ; арбитраж\nкрипта")
    assert words == ["крипта", "обмен", "арбитраж"]


def test_parse_keywords_ignores_blank():
    assert parser.parse_keywords(" , ; \n ") == []


def test_parse_negatives_lowercases():
    assert parser.parse_negatives("Скам, СПАМ") == ["скам", "спам"]


# ------------------------------------------------------------- язык чата --
def test_guess_language_cyrillic_is_russian():
    assert chat_eval.guess_language(["Привет, как у вас дела?"]) == "ru"


def test_guess_language_ukrainian_by_letters():
    assert chat_eval.guess_language(["Привіт, як справи у вас?"]) == "uk"


def test_guess_language_latin_words():
    assert chat_eval.guess_language(["hello the team and you for this"]) == "en"
    assert chat_eval.guess_language(["hola, el equipo para los clientes"]) == "es"


def test_guess_language_scripts():
    assert chat_eval.guess_language(["مرحبا بكم في المجموعة"]) == "ar"
    assert chat_eval.guess_language(["你好，欢迎加入"]) == "zh"


def test_guess_language_empty():
    assert chat_eval.guess_language(["   "]) is None


def test_language_name_falls_back_to_code():
    assert chat_eval.language_name("en") == "английский"
    assert chat_eval.language_name("xx") == "xx"


# ------------------------------------------------------------ оценка ИИ ----
def test_evaluate_without_ai_returns_heuristic(monkeypatch):
    monkeypatch.setattr(chat_eval.ai, "configured", lambda: False)
    result = asyncio.run(
        chat_eval.evaluate_chat(
            title="Чат", about=None, messages=["Привет всем"], keywords="крипта"
        )
    )
    assert result["ok"] is False
    assert result["lang"] == "ru"
    assert result["score"] == 0


def test_evaluate_parses_ai_json(monkeypatch):
    monkeypatch.setattr(chat_eval.ai, "configured", lambda: True)

    async def fake_complete(*_args, **_kwargs):
        class R:
            ok = True
            text = '{"lang":"es","topic":"крипта","score":78,"reason":"живой чат"}'
            error = ""

            def as_json(self):
                import json

                return json.loads(self.text)

        return R()

    monkeypatch.setattr(chat_eval.ai, "complete", fake_complete)
    result = asyncio.run(
        chat_eval.evaluate_chat(
            title="Crypto", about="hablamos", messages=["hola"], min_score=45
        )
    )
    assert result["ok"] is True
    assert result["lang"] == "es"
    assert result["score"] == 78
    assert result["passed"] is True


def test_evaluate_clamps_and_rejects_bad_score(monkeypatch):
    monkeypatch.setattr(chat_eval.ai, "configured", lambda: True)

    async def fake_complete(*_args, **_kwargs):
        class R:
            ok = True
            text = '{"lang":"ru","topic":"x","score":"не число","reason":"r"}'
            error = ""

            def as_json(self):
                import json

                return json.loads(self.text)

        return R()

    monkeypatch.setattr(chat_eval.ai, "complete", fake_complete)
    result = asyncio.run(
        chat_eval.evaluate_chat(title="x", about=None, messages=["привет"])
    )
    assert result["score"] == 0


def test_rephrase_returns_none_without_ai(monkeypatch):
    monkeypatch.setattr(chat_eval.ai, "configured", lambda: False)
    assert asyncio.run(chat_eval.rephrase_query("крипта", [])) is None


def test_rephrase_rejects_repeat(monkeypatch):
    monkeypatch.setattr(chat_eval.ai, "configured", lambda: True)

    async def fake_complete(*_args, **_kwargs):
        class R:
            ok = True
            text = '{"query":"крипта"}'
            error = ""

            def as_json(self):
                import json

                return json.loads(self.text)

        return R()

    monkeypatch.setattr(chat_eval.ai, "complete", fake_complete)
    assert asyncio.run(chat_eval.rephrase_query("крипта", ["крипта"])) is None


# ----------------------------------------------------------- парсер: прогон --
def _fake_search(monkeypatch, results):
    calls: list[str] = []

    async def fake_search_chats(account_id, query, limit=40):
        calls.append(query)
        return results.get(query, [])

    async def fake_about(account_id, chat_id, access_hash):
        return {"about": "тематический чат", "members": 500}

    async def fake_activity(account_id, chat_id, access_hash, limit=60, *, recent_days=7):
        from datetime import datetime, timezone
        return {
            "messages": ["Привет, обсуждаем обмен крипты"] * 5,
            "latest_message_at": datetime.now(timezone.utc),
            "recent_messages": 5,
            "unique_authors": 3,
            "sampled_messages": 5,
            "recent_days": recent_days,
        }

    monkeypatch.setattr(parser.manager, "search_chats", fake_search_chats)
    monkeypatch.setattr(parser.manager, "chat_about", fake_about)
    monkeypatch.setattr(parser.manager, "chat_activity", fake_activity)
    return calls


def _fake_eval(monkeypatch, lang="ru", score=70):
    async def fake_evaluate(**kwargs):
        return {
            "ok": True,
            "lang": lang,
            "topic": "крипта",
            "score": score,
            "reason": "подходит",
            "passed": score >= kwargs.get("min_score", 45),
        }

    monkeypatch.setattr(chat_eval, "evaluate_chat", fake_evaluate)


def _job(account_id: int, **kwargs) -> int:
    with SessionLocal() as db:
        job = ParseJob(
            title="крипта",
            keywords="крипта",
            account_id=account_id,
            target_chats=kwargs.get("target_chats", 5),
            min_score=kwargs.get("min_score", 45),
            max_rewrites=kwargs.get("max_rewrites", 1),
        )
        db.add(job)
        db.commit()
        return job.id


def test_parser_saves_only_passing_chats(monkeypatch):
    account_id = _account()
    _fake_search(
        monkeypatch,
        {
            "крипта": [
                {"chat_id": 1, "title": "Крипта RU", "kind": "group", "username": "ru"},
                {"chat_id": 2, "title": "Крипта канал", "kind": "channel"},
            ]
        },
    )
    _fake_eval(monkeypatch, score=70)
    job_id = _job(account_id)

    asyncio.run(parser._parse_job(job_id))

    with SessionLocal() as db:
        rows = {row.chat_id: row for row in db.query(ParsedChat).all()}
        # Группа одобрена к рассмотрению.
        assert rows[1].status == CHAT_PENDING
        assert rows[1].lang == "ru"
        # Канал не сохраняется вовсе: парсер берёт только чаты.
        assert 2 not in rows
        job = db.get(ParseJob, job_id)
        assert job.saved_total == 1


def test_parser_rejects_low_score(monkeypatch):
    account_id = _account()
    _fake_search(
        monkeypatch,
        {"крипта": [{"chat_id": 5, "title": "Низкий", "kind": "group"}]},
    )
    _fake_eval(monkeypatch, score=10)
    job_id = _job(account_id, min_score=45)

    asyncio.run(parser._parse_job(job_id))

    with SessionLocal() as db:
        row = db.query(ParsedChat).one()
        assert row.status == CHAT_REJECTED


def test_parser_applies_negatives(monkeypatch):
    account_id = _account()
    _fake_search(
        monkeypatch,
        {"крипта": [{"chat_id": 9, "title": "Крипта СКАМ", "kind": "group"}]},
    )
    _fake_eval(monkeypatch, score=90)
    with SessionLocal() as db:
        job = ParseJob(
            title="x", keywords="крипта", negatives="скам", account_id=account_id
        )
        db.add(job)
        db.commit()
        job_id = job.id

    asyncio.run(parser._parse_job(job_id))

    with SessionLocal() as db:
        row = db.query(ParsedChat).one()
        assert row.status == CHAT_REJECTED
        assert "минус" in (row.reason or "")


def test_parser_asks_ai_for_new_query_when_empty(monkeypatch):
    account_id = _account()
    calls = _fake_search(monkeypatch, {})
    _fake_eval(monkeypatch, score=70)

    asked: list[str] = []

    async def fake_rephrase(keywords, tried, notes=""):
        asked.append(keywords)
        return "обмен криптовалюты"

    monkeypatch.setattr(chat_eval, "rephrase_query", fake_rephrase)
    job_id = _job(account_id, max_rewrites=1)

    asyncio.run(parser._parse_job(job_id))

    assert asked, "ИИ должен был получить запрос на переформулировку"
    assert "обмен криптовалюты" in calls
    with SessionLocal() as db:
        job = db.get(ParseJob, job_id)
        assert "обмен криптовалюты" in job.rewritten_json


def test_parser_stops_at_target(monkeypatch):
    account_id = _account()
    _fake_search(
        monkeypatch,
        {
            "крипта": [
                {"chat_id": i, "title": f"Чат {i}", "kind": "group"} for i in range(1, 8)
            ]
        },
    )
    _fake_eval(monkeypatch, score=80)
    job_id = _job(account_id, target_chats=3)

    asyncio.run(parser._parse_job(job_id))

    with SessionLocal() as db:
        saved = db.query(ParsedChat).filter_by(status=CHAT_PENDING).count()
        assert saved == 3


def test_start_rejects_missing_account(monkeypatch):
    with SessionLocal() as db:
        job = ParseJob(title="x", keywords="крипта", account_id=None)
        db.add(job)
        db.commit()
        job_id = job.id
    ok, message = asyncio.run(parser.start(job_id))
    assert ok is False
    assert "аккаунт" in message.lower()


def test_start_rejects_empty_keywords():
    account_id = _account()
    with SessionLocal() as db:
        job = ParseJob(title="x", keywords=" ", account_id=account_id)
        db.add(job)
        db.commit()
        job_id = job.id
    ok, message = asyncio.run(parser.start(job_id))
    assert ok is False
    assert "ключев" in message.lower()


def test_mark_and_delete_chats():
    account_id = _account()
    with SessionLocal() as db:
        job = ParseJob(title="x", keywords="k", account_id=account_id)
        db.add(job)
        db.flush()
        chat = ParsedChat(job_id=job.id, chat_id=11, title="A", status=CHAT_PENDING)
        db.add(chat)
        db.commit()
        chat_id = chat.id

    assert parser.mark([chat_id], CHAT_APPROVED) == 1
    with SessionLocal() as db:
        assert db.get(ParsedChat, chat_id).status == CHAT_APPROVED
    assert parser.delete([chat_id]) == 1


def test_parser_counts():
    account_id = _account()
    with SessionLocal() as db:
        job = ParseJob(title="x", keywords="k", account_id=account_id)
        db.add(job)
        db.flush()
        db.add_all(
            [
                ParsedChat(job_id=job.id, chat_id=1, title="a", status=CHAT_PENDING),
                ParsedChat(job_id=job.id, chat_id=2, title="b", status=CHAT_APPROVED),
                ParsedChat(job_id=job.id, chat_id=3, title="c", status=CHAT_REJECTED),
            ]
        )
        db.commit()
    counts = parser.counts()
    assert counts["all"] == 3
    assert counts[CHAT_PENDING] == 1
    assert counts[CHAT_APPROVED] == 1


# --------------------------------------------------------- автосендер ------
def _template(body: str = "Привет, {{name}}!") -> int:
    with SessionLocal() as db:
        row = Template(name="t", body=body)
        db.add(row)
        db.commit()
        return row.id


def _outreach(account_id: int, template_id: int, **kwargs) -> int:
    with SessionLocal() as db:
        row = GroupOutreach(
            name="g",
            account_id=account_id,
            template_id=template_id,
            status=kwargs.get("status", GROUP_ACTIVE),
            min_score=kwargs.get("min_score", 0),
            langs=kwargs.get("langs", ""),
            daily_limit=kwargs.get("daily_limit", 10),
            interval_min=1,
            interval_max=2,
            auto_join=kwargs.get("auto_join", False),
            translate_fallback=kwargs.get("translate_fallback", False),
        )
        db.add(row)
        db.commit()
        return row.id


def _chat(lang: str = "ru", score: int = 80) -> int:
    account_id = _account("chat-owner")
    with SessionLocal() as db:
        job = ParseJob(title="x", keywords="k", account_id=account_id)
        db.add(job)
        db.flush()
        chat = ParsedChat(
            job_id=job.id,
            chat_id=999,
            access_hash=12345,
            title="Чат",
            lang=lang,
            score=score,
            status=CHAT_APPROVED,
            can_write=True,
        )
        db.add(chat)
        db.commit()
        return chat.id


def test_body_for_lang_prefers_manual_version():
    template_id = _template("Base {{name}}")
    with SessionLocal() as db:
        db.add(
            TemplateVersion(
                template_id=template_id, lang="en", body="Hello {{name}}", source="manual"
            )
        )
        db.commit()
        template = db.get(Template, template_id)
        body, source = group_sender.body_for_lang(template, "en", False)
    assert body == "Hello {{name}}"
    assert source == "manual"


def test_body_for_lang_missing_without_ai():
    template_id = _template("Base text")
    with SessionLocal() as db:
        template = db.get(Template, template_id)
        body, source = group_sender.body_for_lang(template, "de", False)
    assert body == ""
    assert source == "missing"


def test_body_for_lang_uses_base_when_already_right_language():
    template_id = _template("Здравствуйте! Подскажите, актуально ли предложение?")
    with SessionLocal() as db:
        template = db.get(Template, template_id)
        body, source = group_sender.body_for_lang(template, "ru", False)
    assert source == "base"
    assert "Здравствуйте" in body


def test_body_for_lang_uses_ai_and_caches(monkeypatch):
    template_id = _template("Base {{name}}")
    calls: list[str] = []

    async def fake_translate(body, lang, source_lang=None):
        calls.append(lang)
        return f"AI {lang} {body}", ""

    monkeypatch.setattr(chat_eval, "translate_template", fake_translate)
    with SessionLocal() as db:
        template = db.get(Template, template_id)
        body, source = group_sender.body_for_lang(template, "de", True)
        assert source == "auto"
        assert body.startswith("AI de")
        again, source2 = group_sender.body_for_lang(template, "de", True)
    assert source2 == "auto"
    assert again == body
    assert calls == ["de"], "повторный перевод должен браться из кэша"


def test_pending_chats_filters_by_lang():
    account_id = _account()
    template_id = _template()
    _chat("ru")
    _chat("en")
    outreach_id = _outreach(account_id, template_id, langs="ru")
    with SessionLocal() as db:
        outreach = db.get(GroupOutreach, outreach_id)
    rows = group_sender.pending_chats(outreach)
    assert len(rows) == 1
    assert rows[0].lang == "ru"


def test_sender_sends_and_marks_chat(monkeypatch):
    account_id = _account()
    template_id = _template("Привет, {{name}}!")
    chat_id = _chat("ru")
    outreach_id = _outreach(account_id, template_id)

    sent: list[tuple] = []

    async def fake_send(acc, chat, access, text):
        sent.append((acc, chat, text))
        return 1

    monkeypatch.setattr(group_sender.manager, "is_connected", lambda _id: True)
    monkeypatch.setattr(group_sender.manager, "send_chat_text", fake_send)

    with SessionLocal() as db:
        outreach = db.get(GroupOutreach, outreach_id)
    result = asyncio.run(group_sender._process_one(outreach))
    assert result is True
    assert sent and sent[0][2] == "Привет, Чат!"

    with SessionLocal() as db:
        assert db.get(ParsedChat, chat_id).status == CHAT_SENT
        log = db.query(GroupSendLog).one()
        assert log.status == GROUP_SEND_SENT
        assert db.get(GroupOutreach, outreach_id).sent_total == 1


def test_sender_skips_chat_without_translation(monkeypatch):
    account_id = _account()
    template_id = _template("Только русский")
    chat_id = _chat("de")
    outreach_id = _outreach(account_id, template_id, translate_fallback=False)

    async def boom(*_args, **_kwargs):
        raise AssertionError("отправки быть не должно")

    monkeypatch.setattr(group_sender.manager, "is_connected", lambda _id: True)
    monkeypatch.setattr(group_sender.manager, "send_chat_text", boom)

    with SessionLocal() as db:
        outreach = db.get(GroupOutreach, outreach_id)
    result = asyncio.run(group_sender._process_one(outreach))
    assert result is False
    with SessionLocal() as db:
        assert db.get(ParsedChat, chat_id).status == CHAT_APPROVED
        log = db.query(GroupSendLog).one()
        assert "нет перевода" in (log.error or "")


def test_sender_respects_daily_limit(monkeypatch):
    account_id = _account()
    template_id = _template()
    _chat("ru")
    outreach_id = _outreach(account_id, template_id, daily_limit=1)
    monkeypatch.setattr(group_sender.manager, "is_connected", lambda _id: True)

    with SessionLocal() as db:
        db.add(
            GroupSendLog(
                outreach_id=outreach_id,
                chat_title="x",
                status=GROUP_SEND_SENT,
            )
        )
        db.commit()
        outreach = db.get(GroupOutreach, outreach_id)

    result = asyncio.run(group_sender._process_one(outreach))
    assert result is False
    assert "лимит" in group_sender.state.message.lower()


def test_sender_marks_done_when_queue_empty(monkeypatch):
    account_id = _account()
    template_id = _template()
    outreach_id = _outreach(account_id, template_id)
    monkeypatch.setattr(group_sender.manager, "is_connected", lambda _id: True)
    with SessionLocal() as db:
        outreach = db.get(GroupOutreach, outreach_id)
    asyncio.run(group_sender._process_one(outreach))
    with SessionLocal() as db:
        assert db.get(GroupOutreach, outreach_id).status == GROUP_DONE


def test_sender_failure_is_logged(monkeypatch):
    account_id = _account()
    template_id = _template()
    chat_id = _chat("ru")
    outreach_id = _outreach(account_id, template_id)

    async def failing(*_args, **_kwargs):
        raise RuntimeError("FloodWait 999 секунд")

    monkeypatch.setattr(group_sender.manager, "is_connected", lambda _id: True)
    monkeypatch.setattr(group_sender.manager, "send_chat_text", failing)

    with SessionLocal() as db:
        outreach = db.get(GroupOutreach, outreach_id)
    asyncio.run(group_sender._process_one(outreach))

    with SessionLocal() as db:
        log = db.query(GroupSendLog).one()
        assert "FloodWait" in (log.error or "")
        assert db.get(GroupOutreach, outreach_id).failed_total == 1
        assert db.get(ParsedChat, chat_id).last_error


def test_parse_langs():
    assert group_sender.parse_langs("ru, EN ; es") == ["ru", "en", "es"]
    assert group_sender.parse_langs("") == []

def test_start_creates_running_task(monkeypatch):
    """Запуск из работающего цикла обязан создать задачу и начать прогон.

    Раньше start() вызывался из синхронного маршрута: asyncio.ensure_future
    не имел активного цикла, корутина терялась («never awaited»), а
    state.running оставался включённым — панель опрашивала статус вечно.
    """
    account_id = _account()
    _fake_search(monkeypatch, {"крипта": []})
    _fake_eval(monkeypatch, score=10)

    async def fake_rephrase(*_args, **_kwargs):
        return None

    monkeypatch.setattr(chat_eval, "rephrase_query", fake_rephrase)
    monkeypatch.setattr(parser.manager, "is_connected", lambda _id: True)
    job_id = _job(account_id, max_rewrites=0)

    async def scenario():
        ok, message = await parser.start(job_id)
        assert ok is True, message
        assert parser._task is not None
        # Прогон доходит до конца и снимает флаг.
        await asyncio.wait_for(parser._task, timeout=5)

    asyncio.run(scenario())

    assert parser.state.running is False
    with SessionLocal() as db:
        job = db.get(ParseJob, job_id)
        assert job.status == "done"
        assert job.started_at is not None


def test_start_twice_is_rejected_while_running(monkeypatch):
    account_id = _account()
    _fake_search(monkeypatch, {"крипта": []})
    _fake_eval(monkeypatch, score=10)

    async def fake_rephrase(*_args, **_kwargs):
        return None

    monkeypatch.setattr(chat_eval, "rephrase_query", fake_rephrase)
    monkeypatch.setattr(parser.manager, "is_connected", lambda _id: True)
    job_id = _job(account_id, max_rewrites=0)

    async def scenario():
        ok, _ = await parser.start(job_id)
        assert ok is True
        second_ok, message = await parser.start(job_id)
        assert second_ok is False
        assert "уже работает" in message.lower()
        if parser._task is not None:
            parser._task.cancel()
            with suppress(asyncio.CancelledError):
                await parser._task

    from contextlib import suppress

    asyncio.run(scenario())
    parser.state.running = False
    parser._task = None

# --------------------------------------------------------------------------- #
# Поиск идёт по всему Telegram, а не по диалогам аккаунта
# --------------------------------------------------------------------------- #
class _FakeSearchClient:
    """Метаданные содержат и локальные, и глобальные результаты."""

    def __init__(self):
        self.requests = []

    def is_connected(self) -> bool:
        return True

    async def __call__(self, request):
        from types import SimpleNamespace as NS
        from telethon.tl.types import PeerChannel, PeerUser

        self.requests.append(request)
        assert type(request).__name__ == "SearchRequest"
        groups = [
            _fake_chat(10, "Мой старый чат", megagroup=True),
            _fake_chat(11, "Крипта обмен", megagroup=True),
            _fake_chat(12, "Арбитраж чат", megagroup=True),
            _fake_chat(13, "Крипта новости", broadcast=True),
            _fake_chat(14, "Посторонние метаданные", megagroup=True),
        ]
        return NS(
            chats=groups,
            my_results=[PeerChannel(10)],
            results=[PeerChannel(i) for i in (10, 11, 12, 13, 11)] + [PeerUser(11)],
            users=[],
        )


def _fake_chat(chat_id: int, title: str, *, megagroup: bool = False, broadcast: bool = False):
    from types import SimpleNamespace

    return SimpleNamespace(
        id=chat_id,
        title=title,
        username=f"chat{chat_id}",
        access_hash=chat_id * 10,
        megagroup=megagroup,
        broadcast=broadcast,
        participants_count=500,
        chat=False,
    )


def _runtime_for(client) -> None:
    from app.services.telegram import manager

    runtime = manager.runtime(1)
    runtime.client = client
    runtime.status = "connected"
    runtime.account_id = 1


@pytest.fixture(autouse=True)
def clean_manager():
    """Не оставляем поддельные подключённые аккаунты в глобальном менеджере.

    Иначе следующий тест (например, проверка username) увидит «подключённый»
    аккаунт и пойдёт не по той ветке.
    """
    from app.services.telegram import manager

    yield
    manager._runtimes.clear()
    parser.state.running = False
    parser._task = None


def test_search_chats_uses_global_search_and_drops_channels():
    from app.services.telegram import manager

    client = _FakeSearchClient()
    _runtime_for(client)

    results = asyncio.run(manager.search_chats(1, "крипта", limit=40))

    assert len(client.requests) == 1
    assert client.requests[0].q == "крипта"
    assert client.requests[0].limit == 40
    ids = {row["chat_id"] for row in results}
    assert ids == {11, 12}, f"канал должен быть отброшен, получено {ids}"
    assert all(row["kind"] == "group" for row in results)


def test_search_chats_returns_empty_for_blank_query():
    from app.services.telegram import manager

    client = _FakeSearchClient()
    _runtime_for(client)
    assert asyncio.run(manager.search_chats(1, "   ")) == []
    assert client.requests == []

def test_search_chats_can_include_global_channels_explicitly():
    from app.services.telegram import manager

    client = _FakeSearchClient()
    _runtime_for(client)
    rows = asyncio.run(manager.search_chats(1, "крипта", groups_only=False))
    assert {row["chat_id"] for row in rows} == {11, 12, 13}


def test_search_failure_is_reported_as_job_error(monkeypatch):
    account_id = _account()
    job_id = _job(account_id, max_rewrites=3)

    async def failing(*args, **kwargs):
        raise RuntimeError("SEARCH_QUERY_EMPTY or network failure")

    monkeypatch.setattr(parser.manager, "search_chats", failing)
    asyncio.run(parser._run(job_id))
    with SessionLocal() as db:
        job = db.get(ParseJob, job_id)
        assert job.status == "error"
        assert "network failure" in job.last_error
        assert not job.rewritten_json


def test_rewrites_use_description_negatives_and_progress(monkeypatch):
    account_id = _account()
    calls = _fake_search(monkeypatch, {
        "крипта": [{"chat_id": 81, "title": "Первый", "kind": "group"}],
        "обмен": [{"chat_id": 82, "title": "Второй", "kind": "group"}],
    })
    _fake_eval(monkeypatch, score=10)

    async def rephrase(*args, **kwargs):
        return "обмен"

    async def about(*args, **kwargs):
        return {"about": "скам", "members": 100}

    monkeypatch.setattr(chat_eval, "rephrase_query", rephrase)
    monkeypatch.setattr(parser.manager, "chat_about", about)
    with SessionLocal() as db:
        job = ParseJob(title="x", keywords="крипта", negatives="скам",
                       account_id=account_id, max_rewrites=2)
        db.add(job)
        db.commit()
        job_id = job.id
    asyncio.run(parser._parse_job(job_id))
    assert calls == ["крипта", "обмен"]  # повтор ИИ не создаёт ещё один запрос
    assert parser.state.queries == calls
    with SessionLocal() as db:
        rows = db.query(ParsedChat).all()
        assert len(rows) == 2
        assert all(row.status == CHAT_REJECTED and "минус" in row.reason for row in rows)
        job = db.get(ParseJob, job_id)
        assert job.found_total == 2
        assert job.saved_total == 0


def test_rerun_preserves_operator_approval(monkeypatch):
    account_id = _account()
    job_id = _job(account_id, max_rewrites=0)
    with SessionLocal() as db:
        db.add(ParsedChat(chat_id=83, title="Старый", status=CHAT_APPROVED))
        db.commit()
    _fake_search(monkeypatch, {"крипта": [{"chat_id": 83, "title": "Новый", "kind": "group"}]})
    _fake_eval(monkeypatch, score=10)
    asyncio.run(parser._parse_job(job_id))
    with SessionLocal() as db:
        row = db.query(ParsedChat).one()
        assert row.title == "Новый"
        assert row.status == CHAT_APPROVED


def test_stop_before_first_step_finishes_and_blocks_restart(monkeypatch):
    from contextlib import suppress

    account_id = _account()
    job_id = _job(account_id)
    monkeypatch.setattr(parser.manager, "is_connected", lambda _id: True)

    async def scenario():
        ok, _ = await parser.start(job_id)
        assert ok
        task = parser._task
        parser.stop()
        ok, _ = await parser.start(job_id)
        assert not ok
        with suppress(asyncio.CancelledError):
            await task
        assert not parser.state.running
        assert parser._task is None
        with SessionLocal() as db:
            assert db.get(ParseJob, job_id).status == "stopped"

    asyncio.run(scenario())


def test_join_chats_runs_in_existing_event_loop(monkeypatch):
    calls = []

    async def scenario():
        loop = asyncio.get_running_loop()

        async def join(chat_id, account_id):
            assert asyncio.get_running_loop() is loop
            calls.append((chat_id, account_id))

        monkeypatch.setattr(parser, "_join_one", join)
        assert await parser.join_chats([1, 2], 7) == (2, 0, [])

    asyncio.run(scenario())
    assert calls == [(1, 7), (2, 7)]


@pytest.mark.parametrize("resolved_id", [11, 99])
def test_chat_access_hash_resolves_for_target_account(resolved_id):
    from app.services.telegram import manager

    class Client(_FakeSearchClient):
        async def get_entity(self, username):
            assert username == "@public_group"
            return _fake_chat(resolved_id, "Группа", megagroup=True)

    _runtime_for(Client())
    if resolved_id == 11:
        assert asyncio.run(manager.chat_access_hash(1, 11, "public_group")) == 110
    else:
        with pytest.raises(RuntimeError, match="другому чату"):
            asyncio.run(manager.chat_access_hash(1, 11, "public_group"))


def test_join_resolves_hash_for_different_account(monkeypatch):
    account_id = _account()
    with SessionLocal() as db:
        chat = ParsedChat(chat_id=85, title="Чат", username="public_group",
                          account_id=account_id, access_hash=111)
        db.add(chat)
        db.commit()
        chat_pk = chat.id
    calls = []

    async def resolve(target_account, chat_id, username):
        calls.append((target_account, chat_id, username))
        return 222

    async def join(target_account, chat_id, access_hash):
        assert access_hash == 222

    monkeypatch.setattr(parser.manager, "chat_access_hash", resolve)
    monkeypatch.setattr(parser.manager, "join_chat", join)
    asyncio.run(parser._join_one(chat_pk, 999))
    assert calls == [(999, 85, "public_group")]
    with SessionLocal() as db:
        row = db.get(ParsedChat, chat_pk)
        assert row.access_hash == 111
        assert row.joined_by == 999


def test_existing_approved_chats_do_not_exhaust_new_chat_target(monkeypatch):
    account_id = _account()
    with SessionLocal() as db:
        db.add(ParsedChat(chat_id=90, title="Одобрен", status=CHAT_APPROVED))
        db.commit()
    _fake_search(monkeypatch, {"крипта": [
        {"chat_id": key, "title": str(key), "kind": "group"} for key in (90, 91)
    ]})
    _fake_eval(monkeypatch, score=80)
    job_id = _job(account_id, target_chats=1, max_rewrites=0)
    asyncio.run(parser._parse_job(job_id))
    with SessionLocal() as db:
        assert db.query(ParsedChat).filter_by(chat_id=91, status=CHAT_PENDING).count() == 1
        assert db.get(ParseJob, job_id).saved_total == 1
        assert db.get(ParseJob, job_id).found_total == 2


def test_groups_with_banned_messages_are_not_selected(monkeypatch):
    account_id = _account()
    _fake_search(monkeypatch, {"крипта": [
        {"chat_id": 92, "title": "Читать можно", "kind": "group", "can_write": False}
    ]})
    _fake_eval(monkeypatch, score=80)
    job_id = _job(account_id, max_rewrites=0)
    asyncio.run(parser._parse_job(job_id))
    with SessionLocal() as db:
        row = db.query(ParsedChat).one()
        assert not row.can_write
        assert row.status == CHAT_REJECTED
