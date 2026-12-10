from __future__ import annotations

import asyncio
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from telethon.errors import FloodWaitError
from telethon.tl.types import (
    Channel,
    Chat,
    ChatPhotoEmpty,
    InputUser,
    messages,
)

from app.db import Base, SessionLocal, init_db
from app.models import (
    GROUP_SEND_FAILED,
    GROUP_SEND_SENT,
    GroupOutreach,
    GroupSendLog,
    ParsedChat,
    Template,
)
from app.services.telegram import AccountRuntime, manager
from app.utils import utcnow


@pytest.fixture(autouse=True)
def clean_db(monkeypatch):
    init_db()
    with SessionLocal() as db:
        for table in reversed(Base.metadata.sorted_tables):
            db.execute(table.delete())
        db.commit()
    manager._common_chat_cooldown_until.clear()
    manager._common_chat_keys.clear()
    manager._common_chat_locks.clear()
    yield
    manager._common_chat_cooldown_until.clear()
    manager._common_chat_keys.clear()
    manager._common_chat_locks.clear()


def _channel(chat_id: int, *, broadcast=False, megagroup=True, **kwargs):
    return Channel(
        id=chat_id,
        title=f"Группа {chat_id}",
        photo=ChatPhotoEmpty(),
        date=None,
        megagroup=megagroup,
        broadcast=broadcast,
        access_hash=chat_id * 10,
        **kwargs,
    )


def _chat(chat_id: int, *, left=False):
    return Chat(
        id=chat_id,
        title=f"Чат {chat_id}",
        photo=ChatPhotoEmpty(),
        participants_count=10,
        date=None,
        version=1,
        left=left,
    )


def _add_offer(
    chat_id: int,
    *,
    account_id=7,
    body="Предложение",
    title=None,
    access_hash=None,
    kind="group",
    sent_at=None,
    status=GROUP_SEND_SENT,
    with_template=True,
    ai_context=None,
):
    with SessionLocal() as db:
        template_id = None
        outreach_id = None
        if with_template:
            template = Template(name="Offer", body="Текущий шаблон", ai_context=ai_context)
            db.add(template)
            db.flush()
            template_id = template.id
            outreach = GroupOutreach(
                name="Рассылка", account_id=account_id, template_id=template_id
            )
            db.add(outreach)
            db.flush()
            outreach_id = outreach.id
        parsed = ParsedChat(
            chat_id=chat_id,
            access_hash=access_hash,
            kind=kind,
            title=title or f"Группа {chat_id}",
        )
        db.add(parsed)
        db.flush()
        log_row = GroupSendLog(
            outreach_id=outreach_id,
            chat_pk=parsed.id,
            chat_title=title or f"Группа {chat_id}",
            account_id=account_id,
            lang="ru",
            body=body,
            ai_context=ai_context,
            status=status,
            created_at=sent_at or utcnow(),
        )
        db.add(log_row)
        db.commit()
        return log_row.id


class CommonChatsClient:
    def __init__(self, pages=None, error=None):
        self.pages = pages or {}
        self.error = error
        self.requests = []

    def is_connected(self):
        return True

    async def __call__(self, request):
        self.requests.append(request)
        assert type(request).__name__ == "GetCommonChatsRequest"
        assert isinstance(request.user_id, InputUser)
        assert request.user_id.user_id == 5001
        assert request.user_id.access_hash == 7123
        if self.error:
            raise self.error
        return self.pages.get(request.max_id, messages.Chats(chats=[]))


def _runtime(monkeypatch, client):
    runtime = AccountRuntime(account_id=7, status="connected", client=client)
    monkeypatch.setattr(manager, "runtime", lambda account_id: runtime)
    return runtime


def test_returns_latest_successful_offer_from_mutual_group(monkeypatch):
    older = utcnow() - timedelta(minutes=10)
    _add_offer(101, body="Первое предложение", access_hash=1010, sent_at=older)
    latest_id = _add_offer(
        101, body="Последнее объявление", title="Крипто-барахолка",
        access_hash=1010, sent_at=utcnow(), ai_context="Курс указан за один доллар",
    )
    _add_offer(202, body="Другой оффер", access_hash=2020, sent_at=utcnow() - timedelta(minutes=2))
    _add_offer(303, body="Другой аккаунт", access_hash=3030, account_id=8)
    _add_offer(404, body="Неудачная отправка", access_hash=4040, status=GROUP_SEND_FAILED)
    _add_offer(505, body="   ", access_hash=5050)
    _add_offer(606, body="Канал", access_hash=6060, kind="channel")

    client = CommonChatsClient({
        0: messages.Chats(chats=[_channel(202), _channel(101)]),
    })
    _runtime(monkeypatch, client)

    result = asyncio.run(manager.find_group_offer(7, 5001, 7123))

    assert result["log_id"] == latest_id
    assert result["chat_id"] == 101
    assert result["chat_title"] == "Крипто-барахолка"
    assert result["body"] == "Последнее объявление"
    assert result["ai_context"] == "Курс указан за один доллар"
    assert result["lang"] == "ru"
    assert result["template_id"] is not None
    assert result["outreach_id"] is not None
    assert result["sent_at"]
    assert len(client.requests) == 1


def test_paginates_until_latest_sent_group_is_found(monkeypatch):
    _add_offer(101, body="Поздно найденный оффер", access_hash=1010)
    client = CommonChatsClient({
        0: messages.ChatsSlice(
            count=101,
            chats=[_channel(900 - index) for index in range(100)],
        ),
        800: messages.ChatsSlice(count=101, chats=[_channel(101)]),
    })
    _runtime(monkeypatch, client)

    result = asyncio.run(manager.find_group_offer(7, 5001, 7123))

    assert result is not None
    assert result["body"] == "Поздно найденный оффер"
    assert [request.max_id for request in client.requests] == [0, 800]


def test_prefers_newer_send_in_later_common_chats_page(monkeypatch):
    _add_offer(901, body="Старый оффер", access_hash=9010,
               sent_at=utcnow() - timedelta(hours=1))
    _add_offer(101, body="Свежий оффер", access_hash=1010)
    client = CommonChatsClient({
        0: messages.ChatsSlice(count=2, chats=[_channel(901)]),
        900: messages.ChatsSlice(count=2, chats=[_channel(101)]),
    })
    _runtime(monkeypatch, client)

    result = asyncio.run(manager.find_group_offer(7, 5001, 7123))
    assert result["body"] == "Свежий оффер"
    assert [request.max_id for request in client.requests] == [0, 900]


def test_cached_common_groups_use_fresh_offer_snapshot(monkeypatch):
    _add_offer(101, body="Прежний оффер", access_hash=1010)
    client = CommonChatsClient({0: messages.Chats(chats=[_channel(101)])})
    _runtime(monkeypatch, client)

    assert asyncio.run(manager.find_group_offer(7, 5001, 7123))["body"] == "Прежний оффер"
    _add_offer(101, body="Обновлённый оффер", access_hash=1010)
    assert asyncio.run(manager.find_group_offer(7, 5001, 7123))["body"] == "Обновлённый оффер"
    assert len(client.requests) == 1


def test_offers_from_another_account_are_not_matched(monkeypatch):
    _add_offer(101, access_hash=1010, account_id=8)
    client = CommonChatsClient({0: messages.Chats(chats=[_channel(101)])})
    _runtime(monkeypatch, client)
    assert asyncio.run(manager.find_group_offer(7, 5001, 7123)) is None
    assert client.requests == []


def test_basic_chat_matches_signed_id_without_colliding_with_channel(monkeypatch):
    _add_offer(-501, body="Основной чат", access_hash=None)
    _add_offer(502, body="Supergroup", access_hash=5020)
    client = CommonChatsClient({
        0: messages.Chats(chats=[_channel(501), _chat(502)]),
    })
    _runtime(monkeypatch, client)

    result = asyncio.run(manager.find_group_offer(7, 5001, 7123))

    assert result is None


def test_basic_group_offer_matches_actual_common_chat(monkeypatch):
    _add_offer(-501, body="Предложение в обычной группе", access_hash=None)
    client = CommonChatsClient({0: messages.Chats(chats=[_chat(501)])})
    _runtime(monkeypatch, client)

    result = asyncio.run(manager.find_group_offer(7, 5001, 7123))

    assert result["chat_id"] == -501
    assert result["body"] == "Предложение в обычной группе"


def test_left_common_chat_is_not_accepted(monkeypatch):
    _add_offer(101, body="Старое предложение", access_hash=1010)
    client = CommonChatsClient({0: messages.Chats(chats=[_channel(101, left=True)])})
    _runtime(monkeypatch, client)

    assert asyncio.run(manager.find_group_offer(7, 5001, 7123)) is None


def test_empty_history_does_not_query_telegram(monkeypatch):
    client = CommonChatsClient()
    _runtime(monkeypatch, client)

    assert asyncio.run(manager.find_group_offer(7, 5001, 7123)) is None
    assert client.requests == []


def test_missing_sender_hash_fails_closed_without_request(monkeypatch):
    _add_offer(101, access_hash=1010)
    client = CommonChatsClient()
    _runtime(monkeypatch, client)

    assert asyncio.run(manager.find_group_offer(7, 5001)) is None
    assert client.requests == []


def test_flood_wait_sets_account_cooldown(monkeypatch):
    _add_offer(101, access_hash=1010)
    error = FloodWaitError(request=None, capture=60)
    client = CommonChatsClient(error=error)
    _runtime(monkeypatch, client)

    assert asyncio.run(manager.find_group_offer(7, 5001, 7123)) is None
    assert manager._common_chat_cooldown_until[7] > 0
    client.error = None
    assert asyncio.run(manager.find_group_offer(7, 5001, 7123)) is None
    assert len(client.requests) == 1


def test_unavailable_account_returns_none(monkeypatch):
    client = CommonChatsClient()
    runtime = _runtime(monkeypatch, client)
    runtime.status = "disconnected"
    assert asyncio.run(manager.find_group_offer(7, 5001, 7123)) is None
    assert client.requests == []
