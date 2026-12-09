from __future__ import annotations

import sqlite3
from io import BytesIO

import pytest
from fastapi.testclient import TestClient

from app.db import Base, SessionLocal, init_db
from app.main import app
from app.models import Account, ProfilePack
from app.services import session_import
from app.web import routes


@pytest.fixture(autouse=True)
def clean_db():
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


def test_accounts_page_renders_import_blocks(client: TestClient):
    response = client.get("/accounts")
    assert response.status_code == 200
    assert "Массовый импорт" in response.text
    assert "Импорт TData" in response.text


def test_accounts_page_renders_cleanup_status(client: TestClient):
    with SessionLocal() as db:
        db.add(Account(label="Partial", cleanup_status="partial"))
        db.commit()
    response = client.get("/accounts")
    assert response.status_code == 200
    assert "Частично" in response.text


def test_profiles_page_renders_empty(client: TestClient):
    response = client.get("/profiles")
    assert response.status_code == 200
    assert "Паки-личности" in response.text


def test_create_pack_and_open_detail(client: TestClient):
    response = client.post(
        "/profiles",
        data={
            "title": "Анна, 24",
            "first_name": "Анна",
            "last_name": "Смирнова",
            "bio": "Люблю кофе и музыку",
            "username": "@anna_test",
            "story_caption": "Утро",
            "language": "de",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    with SessionLocal() as db:
        pack = db.query(ProfilePack).one()
        assert pack.username == "anna_test"
        assert pack.language == "de"
        pack_id = pack.id
    detail = client.get(f"/profiles/{pack_id}")
    assert detail.status_code == 200
    assert "Анна, 24" in detail.text
    assert "Применить к аккаунту" in detail.text
    assert "Фото профиля" in detail.text
    assert "Фото для историй" in detail.text
    assert 'value="de" selected' in detail.text


def test_ai_generate_fills_empty_names_and_language(client: TestClient, monkeypatch):
    with SessionLocal() as db:
        pack = ProfilePack(title="Без названия", language="en")
        db.add(pack)
        db.commit()
        pack_id = pack.id

    async def fake_generate(_pack, _photo_count, hints="", username_checker=None):
        return {
            "ok": True,
            "fields": {
                "first_name": "Anna",
                "last_name": "Smith",
                "username": "anna_smith",
                "bio": "Coffee and music",
                "story_caption": "Morning",
            },
        }

    monkeypatch.setattr(routes.profile_ai, "generate_fields", fake_generate)
    response = client.post(
        f"/profiles/{pack_id}/ai-generate", follow_redirects=False
    )
    assert response.status_code == 303

    with SessionLocal() as db:
        pack = db.get(ProfilePack, pack_id)
        assert pack.first_name == "Anna"
        assert pack.last_name == "Smith"
        assert pack.username == "anna_smith"
        assert pack.title == "Anna Smith"


def test_photo_upload_saves_selected_files(client: TestClient):
    with SessionLocal() as db:
        pack = ProfilePack(title="Фото")
        db.add(pack)
        db.commit()
        pack_id = pack.id

    png = bytes.fromhex(
        "89504e470d0a1a0a0000000d4948445200000001000000010806000000"
        "1f15c4890000000d49444154789c6360000002000154a24f5d00000000"
        "49454e44ae426082"
    )
    response = client.post(
        f"/profiles/{pack_id}/photos",
        files=[("photos", ("a.png", png, "image/png"))],
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert "ok=" in response.headers["location"]
    with SessionLocal() as db:
        pack = db.get(ProfilePack, pack_id)
        assert len(pack.photos) == 1
        assert pack.photos[0].filename.endswith(".png")
        assert pack.photos[0].kind == "profile"


def test_story_photo_upload_keeps_separate_pack(client: TestClient):
    with SessionLocal() as db:
        pack = ProfilePack(title="Истории")
        db.add(pack)
        db.commit()
        pack_id = pack.id

    png = bytes.fromhex(
        "89504e470d0a1a0a0000000d4948445200000001000000010806000000"
        "1f15c4890000000d49444154789c6360000002000154a24f5d00000000"
        "49454e44ae426082"
    )
    response = client.post(
        f"/profiles/{pack_id}/photos",
        data={"kind": "story"},
        files=[("photos", ("story.png", png, "image/png"))],
        follow_redirects=False,
    )
    assert response.status_code == 303
    with SessionLocal() as db:
        pack = db.get(ProfilePack, pack_id)
        assert len(pack.profile_photos) == 0
        assert len(pack.story_photos) == 1
        assert pack.story_photos[0].kind == "story"
        assert pack.story_photos[0].is_main is True


def test_account_detail_shows_behavior_and_cleanup(client: TestClient):
    with SessionLocal() as db:
        account = Account(label="Test")
        db.add(account)
        db.commit()
        account_id = account.id
    response = client.get(f"/accounts/{account_id}")
    assert response.status_code == 200
    assert "Автоочистка" in response.text
    assert "Поведение" in response.text


def test_missing_profile_media_returns_404(client: TestClient):
    response = client.get("/media/profiles/nope.jpg")
    assert response.status_code == 404


def _write_session(path):
    connection = sqlite3.connect(path)
    try:
        connection.execute("CREATE TABLE sessions (dc_id INTEGER, auth_key BLOB)")
        connection.commit()
    finally:
        connection.close()


def test_validate_session_file_accepts_telethon_sqlite(tmp_path):
    path = tmp_path / "acc.session"
    _write_session(path)
    # Дополняем до минимального размера: валидатор отсекает слишком мелкие.
    with path.open("ab") as handle:
        handle.write(b"\0" * 4096)
    assert session_import.validate_session_file(path) is None


def test_validate_session_rejects_plain_file(tmp_path):
    path = tmp_path / "bad.session"
    path.write_bytes(b"not a session" * 500)
    assert session_import.validate_session_file(path) is not None


def test_import_session_bytes_writes_account_session(tmp_path, monkeypatch):
    monkeypatch.setattr(session_import.settings, "data_dir", str(tmp_path))
    source = tmp_path / "src.session"
    _write_session(source)
    with source.open("ab") as handle:
        handle.write(b"\0" * 4096)
    target = session_import.import_session_file(11, source)
    assert target.endswith("acc_11.session")
    assert (tmp_path / "telegram_sessions" / "acc_11.session").is_file()


def test_safe_extract_zip_blocks_traversal(tmp_path):
    import zipfile

    buffer = BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("../evil.txt", "x")
    with pytest.raises(ValueError):
        session_import.safe_extract_zip(buffer.getvalue(), tmp_path / "out", 1024)


def test_cleanup_requires_at_least_one_flag(client: TestClient):
    with SessionLocal() as db:
        account = Account(label="Clean", cleanup_flags="chats")
        db.add(account)
        db.commit()
        account_id = account.id
    response = client.post(
        f"/accounts/{account_id}/cleanup", follow_redirects=False
    )
    assert response.status_code == 303
    assert "err=" in response.headers["location"]
    with SessionLocal() as db:
        assert db.get(Account, account_id).cleanup_flags == "chats"


def test_cleanup_saves_selected_flags(client: TestClient):
    with SessionLocal() as db:
        account = Account(label="Clean", cleanup_flags="")
        db.add(account)
        db.commit()
        account_id = account.id
    response = client.post(
        f"/accounts/{account_id}/cleanup",
        data={"flags": ["photos", "bio"]},
        follow_redirects=False,
    )
    assert response.status_code == 303
    with SessionLocal() as db:
        assert db.get(Account, account_id).cleanup_flags == "photos,bio"


def test_behavior_route_updates_flags(client: TestClient):
    with SessionLocal() as db:
        account = Account(label="Behavior", online_enabled=True, read_enabled=True)
        db.add(account)
        db.commit()
        account_id = account.id
    response = client.post(
        f"/accounts/{account_id}/behavior",
        data={"online": "0"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    with SessionLocal() as db:
        account = db.get(Account, account_id)
        assert account.online_enabled is False
        assert account.read_enabled is False
