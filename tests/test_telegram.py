from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from telethon.errors import PhoneNumberUnoccupiedError

from sqlalchemy import select

from app.db import Base, SessionLocal, init_db
from app.models import (
    LEAD_IN_WORK,
    Lead,
)
from app.services.telegram import (
    AccountRuntime,
    _proxy_dict,
    _split_text,
    check_proxy_url,
    mask_proxy,
    manager,
)


@pytest.fixture(autouse=True)
def clean_db():
    init_db()
    with SessionLocal() as db:
        for table in reversed(Base.metadata.sorted_tables):
            db.execute(table.delete())
        db.commit()
    yield


class FakeClient:
    def __init__(self, result=None, error: Exception | None = None, connected: bool = True):
        self.result = result
        self.error = error
        self.connected = connected

    def is_connected(self) -> bool:
        return self.connected

    async def is_user_authorized(self) -> bool:
        return True

    async def __call__(self, request):
        if self.error is not None:
            raise self.error
        return self.result


def test_split_text_keeps_short_message():
    assert _split_text("привет") == ["привет"]
    assert _split_text("   ") == []


def test_split_text_breaks_long_message():
    text = "\n".join(["x" * 3000, "y" * 3000])
    chunks = _split_text(text, limit=4096)
    assert len(chunks) == 2
    assert all(len(chunk) <= 4096 for chunk in chunks)


def test_proxy_dict_socks5():
    proxy = _proxy_dict("socks5://user:p%40ss@127.0.0.1:9050")
    assert proxy == {
        "proxy_type": "socks5",
        "addr": "127.0.0.1",
        "port": 9050,
        "rdns": True,
        "username": "user",
        "password": "p@ss",
    }


def test_proxy_dict_rejects_unknown_scheme():
    with pytest.raises(ValueError):
        _proxy_dict("ftp://127.0.0.1:21")


def test_check_proxy_url_without_host():
    ok, message = asyncio.run(check_proxy_url("socks5://"))
    assert ok is False
    assert "хост" in message.lower()


def test_resolve_phone_returns_user_fields():
    user = SimpleNamespace(
        id=123,
        access_hash=456,
        username="seller",
        first_name="Иван",
        last_name=None,
        phone="79991234567",
    )
    result = asyncio.run(
        manager._resolve_phone(
            FakeClient(SimpleNamespace(users=[user])), "+79991234567"
        )
    )
    assert result["exists"] is True
    assert result["user_id"] == 123
    assert result["access_hash"] == 456
    assert result["username"] == "seller"


def test_resolve_phone_empty_is_not_missing():
    """Пустой ответ не доказывает, что номера нет (приватность/лимиты)."""
    result = asyncio.run(
        manager._resolve_phone(
            FakeClient(SimpleNamespace(users=[])), "+79991234567"
        )
    )
    assert result["exists"] is None
    assert result.get("error")


def test_resolve_phone_explicit_unoccupied_is_missing():
    result = asyncio.run(
        manager._resolve_phone(
            FakeClient(error=PhoneNumberUnoccupiedError(request=None)),
            "+79991234567",
        )
    )
    assert result == {"exists": False, "error": "PHONE_NOT_OCCUPIED"}


class _PeerOnlyClient:
    def __init__(self, user_id: int):
        self.user_id = user_id
        self.requests: list[str] = []

    async def __call__(self, request):
        self.requests.append(type(request).__name__)
        if type(request).__name__ == "ResolvePhoneRequest":
            return SimpleNamespace(
                users=[],
                peer=SimpleNamespace(user_id=self.user_id, access_hash=None),
            )
        return None


def test_resolve_phone_uses_peer_when_users_empty():
    result = asyncio.run(
        manager._resolve_phone(_PeerOnlyClient(555), "+79991234567")
    )
    assert result["exists"] is True
    assert result["user_id"] == 555


class _ImportedOnlyClient:
    def __init__(self, user_id: int):
        self.user_id = user_id
        self.requests: list[str] = []

    async def __call__(self, request):
        name = type(request).__name__
        self.requests.append(name)
        if name == "ResolvePhoneRequest":
            return SimpleNamespace(users=[], peer=None)
        if name == "ImportContactsRequest":
            return SimpleNamespace(
                users=[],
                imported=[SimpleNamespace(user_id=self.user_id, client_id=1)],
                retry_contacts=[],
            )
        return None


def test_resolve_phone_confirms_imported_without_user_object():
    result = asyncio.run(
        manager._resolve_phone(_ImportedOnlyClient(777), "+79991234567")
    )
    assert result["exists"] is True
    assert result["user_id"] == 777


class _ImportConfirmClient:
    def __init__(self, user=None, retry=None):
        self.user = user
        self.retry = retry
        self.requests: list[str] = []

    async def __call__(self, request):
        name = type(request).__name__
        self.requests.append(name)
        if name == "ResolvePhoneRequest":
            return SimpleNamespace(users=[])
        if name == "ImportContactsRequest":
            users = [self.user] if self.user is not None else []
            return SimpleNamespace(users=users, retry_contacts=self.retry or [])
        return None


def test_resolve_phone_confirms_existing_number_via_import():
    user = SimpleNamespace(
        id=123,
        access_hash=456,
        username="seller",
        first_name="Иван",
        last_name=None,
        phone="79991234567",
    )
    client = _ImportConfirmClient(user=user)
    result = asyncio.run(manager._resolve_phone(client, "+79991234567"))
    assert result["exists"] is True
    assert result["user_id"] == 123
    assert "ImportContactsRequest" in client.requests
    assert "DeleteContactsRequest" in client.requests


def test_resolve_phone_ambiguous_import_is_not_missing():
    client = _ImportConfirmClient(retry=[777])
    result = asyncio.run(manager._resolve_phone(client, "+79991234567"))
    assert result["exists"] is None
    assert result.get("error")




def test_ensure_peer_rejects_unresolvable_number(monkeypatch):
    class FailingClient:
        async def get_input_entity(self, user_id):
            raise RuntimeError("no entity")

    async def fake_resolve(client, phone):
        return {"exists": False, "error": "PHONE_NOT_OCCUPIED"}

    with SessionLocal() as db:
        db.add(Lead(phone="+79990000009", status=LEAD_IN_WORK))
        db.commit()

    monkeypatch.setattr(manager, "_resolve_phone", fake_resolve)
    with pytest.raises(ValueError, match="PHONE_NOT_OCCUPIED"):
        asyncio.run(manager._ensure_peer(FailingClient(), 1, "+79990000009"))


def test_ensure_peer_stores_identity_after_first_send(monkeypatch):
    class Client:
        async def get_input_entity(self, user_id):
            raise RuntimeError("no entity")

    async def fake_resolve(client, phone):
        return {
            "exists": True,
            "user_id": 4242,
            "access_hash": 8484,
            "username": "seller",
        }

    with SessionLocal() as db:
        db.add(Lead(phone="+79990000010", status=LEAD_IN_WORK))
        db.commit()

    monkeypatch.setattr(manager, "_resolve_phone", fake_resolve)
    peer = asyncio.run(manager._ensure_peer(Client(), 1, "+79990000010"))
    assert getattr(peer, "user_id", None) == 4242
    assert getattr(peer, "access_hash", None) == 8484

    with SessionLocal() as db:
        lead = db.scalar(select_lead("+79990000010"))
        assert lead.tg_user_id == 4242
        assert lead.tg_access_hash == 8484
        assert lead.tg_access_account_id == 1
        assert lead.tg_username == "seller"


def select_lead(phone: str):
    from sqlalchemy import select

    return select(Lead).where(Lead.phone == phone)

def test_mask_proxy_hides_credentials_even_with_invalid_port():
    assert mask_proxy("socks5://secret:password@localhost:invalid") == "<некорректный прокси>"


def test_hidden_phone_incoming_can_receive_reply(monkeypatch):
    from app.services import ai_dialog
    from telethon.tl.types import InputPeerUser

    sent = []

    class Client:
        def is_connected(self):
            return True

        async def get_input_entity(self, peer):
            raise ValueError("not cached")

        async def send_message(self, peer, text, **kwargs):
            sent.append((peer.user_id, peer.access_hash, text))
            return SimpleNamespace(id=27)

    async def fail_phone(*args):
        pytest.fail("Telegram ID нельзя искать как номер телефона")

    runtime = AccountRuntime(account_id=1, status="connected", client=Client())
    monkeypatch.setattr(manager, "runtime", lambda account_id: runtime)
    monkeypatch.setattr(manager, "_resolve_phone", fail_phone)
    monkeypatch.setattr(ai_dialog, "schedule", lambda *args, **kwargs: None)

    async def scenario():
        await manager._handle_incoming(
            runtime, sender_id=8646306185, phone=None, text="Уточните условия",
            pushname="Иван", username=None, input_chat=InputPeerUser(8646306185, 9876),
        )
        return await manager.send_text(1, "tg:8646306185", "Здравствуйте!")

    assert asyncio.run(scenario()) == 27
    assert sent == [(8646306185, 9876, "Здравствуйте!")]


def test_ensure_peer_uses_sender_account_session(monkeypatch):
    from telethon.tl.types import InputPeerUser

    class Client:
        async def get_input_entity(self, peer):
            assert peer.user_id == 1001
            return InputPeerUser(1001, 222)

    with SessionLocal() as db:
        db.add(Lead(phone="tg:1001", tg_user_id=1001, tg_access_hash=111, tg_access_account_id=2))
        db.commit()
    peer = asyncio.run(manager._ensure_peer(Client(), 1, "tg:1001"))
    assert peer.user_id == 1001
    assert peer.access_hash == 222


def test_hidden_phone_never_uses_other_account_hash_or_phone_resolution(monkeypatch):
    class Client:
        async def get_input_entity(self, peer):
            raise ValueError("not cached")

    async def fail_phone(*args):
        pytest.fail("Telegram ID нельзя искать как номер телефона")

    monkeypatch.setattr(manager, "_resolve_phone", fail_phone)
    with SessionLocal() as db:
        db.add(Lead(phone="tg:1001", tg_user_id=1001, tg_access_hash=111, tg_access_account_id=2))
        db.commit()
    with pytest.raises(ValueError, match="Telegram-получателя"):
        asyncio.run(manager._ensure_peer(Client(), 1, "tg:1001"))


@pytest.mark.parametrize("resolved_id", [1001, 2002])
def test_hidden_phone_username_must_match_original_sender(monkeypatch, resolved_id):
    from telethon.tl.types import InputPeerUser

    class Client:
        async def get_input_entity(self, peer):
            raise ValueError("not cached")

    async def fake_peer(client, peer):
        assert peer == {"kind": "user", "username": "lead"}
        return InputPeerUser(resolved_id, 999)

    monkeypatch.setattr(manager, "_resolve_peer", fake_peer)
    with SessionLocal() as db:
        db.add(Lead(phone="tg:1001", tg_user_id=1001, tg_username="lead"))
        db.commit()
    if resolved_id == 1001:
        peer = asyncio.run(manager._ensure_peer(Client(), 1, "tg:1001"))
        assert peer.user_id == 1001
    else:
        with pytest.raises(ValueError, match="Telegram-получателя"):
            asyncio.run(manager._ensure_peer(Client(), 1, "tg:1001"))
