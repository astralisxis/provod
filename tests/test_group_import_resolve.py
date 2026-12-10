from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import pytest
from telethon.errors import FloodWaitError, UsernameNotOccupiedError
from telethon.tl.types import (
    Channel, ChannelForbidden, Chat, ChatBannedRights, ChatForbidden,
    ChatInviteAlready, ChatInvitePeek, ChatPhotoEmpty, User,
)

from app.services.telegram import AccountRuntime, manager


def _group(**kwargs):
    fields = dict(
        id=12345, title="Крипто-обсуждения", photo=ChatPhotoEmpty(), date=None,
        megagroup=True, access_hash=98765, username="crypto_group", participants_count=50,
    )
    return Channel(**(fields | kwargs))


def _basic(**kwargs):
    fields = dict(id=123, title="Закрытая группа", photo=ChatPhotoEmpty(),
                  participants_count=12, date=None, version=1)
    return Chat(**(fields | kwargs))


class Client:
    def __init__(self, chat=None, checked=None, error=None):
        self.chat = chat
        self.checked = checked
        self.error = error
        self.entities = []
        self.requests = []

    def is_connected(self):
        return True

    async def get_entity(self, target):
        self.entities.append(target)
        if self.error:
            raise self.error
        return self.chat

    async def __call__(self, request):
        self.requests.append(request)
        assert type(request).__name__ == "CheckChatInviteRequest", "Импорт не должен вступать в группы"
        if self.error:
            raise self.error
        return self.checked


def _runtime(monkeypatch, client):
    runtime = AccountRuntime(account_id=7, status="connected", client=client)
    monkeypatch.setattr(manager, "runtime", lambda account_id: runtime)
    return runtime


def test_public_group_import_reads_metadata_without_join(monkeypatch):
    client = Client(chat=_group(left=True))
    _runtime(monkeypatch, client)

    result = asyncio.run(manager.resolve_group_ref(7, "@crypto_group"))

    assert result == {
        "chat_id": 12345, "access_hash": 98765, "title": "Крипто-обсуждения",
        "username": "crypto_group", "kind": "group", "members": 50,
        "can_write": True, "joined": False,
    }
    assert client.entities == ["@crypto_group"]
    assert client.requests == []


def test_existing_private_group_import_only_checks_invitation(monkeypatch):
    client = Client(checked=ChatInviteAlready(_basic()))
    _runtime(monkeypatch, client)

    result = asyncio.run(manager.resolve_group_ref(7, "+inviteHash"))

    assert result["chat_id"] == -123
    assert result["access_hash"] is None
    assert result["username"] is None
    assert result["joined"] is True
    assert client.entities == []
    assert len(client.requests) == 1
    assert client.requests[0].hash == "inviteHash"


@pytest.mark.parametrize("checked", [None, ChatInvitePeek(_group(left=True), datetime.now(timezone.utc))])
def test_private_invitation_requiring_membership_is_rejected(monkeypatch, checked):
    client = Client(checked=checked)
    _runtime(monkeypatch, client)

    with pytest.raises(ValueError, match="уже быть участником"):
        asyncio.run(manager.resolve_group_ref(7, "+privateHash"))
    assert len(client.requests) == 1


@pytest.mark.parametrize("entity", [
    User(id=42, first_name="Личный профиль"),
    _group(broadcast=True, megagroup=False),
    _group(megagroup=False),
    ChatForbidden(id=99, title="Нет доступа"),
    ChannelForbidden(id=99, access_hash=12, title="Нет доступа", megagroup=True),
    _basic(deactivated=True),
    _group(min=True),
    _group(access_hash=None),
])
def test_import_rejects_non_groups_and_inaccessible_entities(monkeypatch, entity):
    client = Client(chat=entity)
    _runtime(monkeypatch, client)

    with pytest.raises(ValueError):
        asyncio.run(manager.resolve_group_ref(7, "@target"))
    assert client.requests == []


@pytest.mark.parametrize("ref,target", [("-10012345", -10012345), ("-123", -123), ("12345", 12345)])
def test_numeric_group_id_is_resolved_in_selected_session(monkeypatch, ref, target):
    client = Client(chat=_basic())
    _runtime(monkeypatch, client)

    assert asyncio.run(manager.resolve_group_ref(7, ref))["chat_id"] == -123
    assert client.entities == [target]


@pytest.mark.parametrize("field,flag", [
    ("banned_rights", "send_messages"),
    ("banned_rights", "send_plain"),
    ("default_banned_rights", "send_messages"),
    ("default_banned_rights", "send_plain"),
    ("banned_rights", "view_messages"),
])
def test_import_preserves_read_only_group_restrictions(monkeypatch, field, flag):
    rights = ChatBannedRights(until_date=None, **{flag: True})
    client = Client(chat=_group(**{field: rights}))
    _runtime(monkeypatch, client)

    result = asyncio.run(manager.resolve_group_ref(7, "@crypto_group"))
    assert result["can_write"] is False


@pytest.mark.parametrize("ref", ["@crypto_group", "+privateHash"])
def test_import_propagates_floodwait_for_batch_to_pause(monkeypatch, ref):
    error = FloodWaitError(request=None, capture=23)
    _runtime(monkeypatch, Client(error=error))

    with pytest.raises(FloodWaitError) as raised:
        asyncio.run(manager.resolve_group_ref(7, ref))
    assert raised.value is error


def test_import_reports_telegram_resolve_error(monkeypatch):
    _runtime(monkeypatch, Client(error=UsernameNotOccupiedError(request=None)))

    with pytest.raises(RuntimeError, match="UsernameNotOccupiedError"):
        asyncio.run(manager.resolve_group_ref(7, "@not_existing"))


def test_import_requires_connected_account(monkeypatch):
    runtime = _runtime(monkeypatch, Client(chat=_group()))
    runtime.status = "disconnected"
    with pytest.raises(RuntimeError, match="не подключён"):
        asyncio.run(manager.resolve_group_ref(7, "@crypto_group"))
