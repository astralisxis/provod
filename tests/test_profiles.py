from __future__ import annotations

import asyncio
from types import SimpleNamespace

from app.services import profiles
from app.services.cleanup import (
    CLEANUP_LABELS,
    flags_from_csv,
    flags_to_csv,
    normalize_flags,
    parse_report,
)


def _use_tmp_storage(monkeypatch, tmp_path):
    """photos_path — свойство, поэтому подменяем корень data_dir."""
    monkeypatch.setattr(profiles.settings, "data_dir", str(tmp_path))


def test_cleanup_flags_roundtrip():
    assert flags_from_csv("chats, groups, unknown") == ["chats", "groups"]
    assert flags_to_csv(["bio", "chats", "chats"]) == "chats,bio"
    assert normalize_flags("username,photos") == "photos,username"
    assert normalize_flags("") == ""
    assert set(CLEANUP_LABELS) >= {"chats", "groups", "contacts", "photos"}


def test_cleanup_report_parse():
    assert parse_report('{"steps": {"chats": {"ok": true}}}')["steps"]["chats"]["ok"]
    assert parse_report("not json") == {}
    assert parse_report(None) == {}


def test_save_photo_detects_format_and_rejects_other(tmp_path, monkeypatch):
    _use_tmp_storage(monkeypatch, tmp_path)
    name = profiles.save_photo(7, "avatar.jpeg", b"\xff\xd8\xff" + b"0" * 100)
    assert name.endswith(".jpg")
    path = tmp_path / "profile_photos" / "pack_7" / name
    assert path.is_file()
    assert profiles.photo_path(name) == path

    try:
        profiles.save_photo(7, "notes.txt", b"hello")
    except ValueError as exc:
        assert "JPG" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("txt must be rejected")


def test_photo_path_rejects_traversal(tmp_path, monkeypatch):
    _use_tmp_storage(monkeypatch, tmp_path)
    assert profiles.photo_path("../secret.jpg") is None


def test_ordered_paths_uploads_main_last(tmp_path, monkeypatch):
    _use_tmp_storage(monkeypatch, tmp_path)
    first = profiles.save_photo(3, "a.jpg", b"\xff\xd8\xff" + b"a" * 50)
    second = profiles.save_photo(3, "b.jpg", b"\xff\xd8\xff" + b"b" * 50)
    pack = SimpleNamespace(
        photos=[
            SimpleNamespace(filename=first, is_main=False, position=1, id=1),
            SimpleNamespace(filename=second, is_main=True, position=2, id=2),
        ]
    )
    order = profiles.ordered_paths(pack)
    assert [path.name for path in order] == [first, second]


def test_story_path_prefers_main_story_photo(tmp_path, monkeypatch):
    _use_tmp_storage(monkeypatch, tmp_path)
    first = profiles.save_photo(4, "s1.jpg", b"\xff\xd8\xff" + b"a" * 50)
    second = profiles.save_photo(4, "s2.jpg", b"\xff\xd8\xff" + b"b" * 50)
    avatar = profiles.save_photo(4, "avatar.jpg", b"\xff\xd8\xff" + b"c" * 50)
    pack = SimpleNamespace(
        photos=[
            SimpleNamespace(
                filename=first, kind="story", is_main=False, position=1, id=1
            ),
            SimpleNamespace(
                filename=second, kind="story", is_main=True, position=2, id=2
            ),
            SimpleNamespace(
                filename=avatar, kind="profile", is_main=True, position=0, id=3
            ),
        ]
    )
    assert profiles.story_path(pack) == tmp_path / "profile_photos" / "pack_4" / second
    assert [path.name for path in profiles.ordered_paths(pack, "story")] == [
        first,
        second,
    ]
    assert [path.name for path in profiles.ordered_paths(pack, "profile")] == [
        avatar
    ]


def test_username_available_without_connected_account_returns_none():
    assert asyncio.run(profiles.username_available("some_user")) is None


def test_delete_pack_files(tmp_path, monkeypatch):
    _use_tmp_storage(monkeypatch, tmp_path)
    name = profiles.save_photo(9, "x.png", b"\x89PNG\r\n\x1a\n" + b"0" * 20)
    assert (tmp_path / "profile_photos" / "pack_9" / name).is_file()
    profiles.delete_pack_files(9)
    assert not (tmp_path / "profile_photos" / "pack_9").exists()


def test_cleanup_delete_chats_skips_service_and_groups():
    from app.services.cleanup import _delete_chats

    deleted = []

    class Client:
        async def get_dialogs(self, limit=None):
            return [
                SimpleNamespace(
                    entity=SimpleNamespace(id=1, is_self=False), is_user=True
                ),
                SimpleNamespace(
                    entity=SimpleNamespace(id=777000, is_self=False), is_user=True
                ),
                SimpleNamespace(
                    entity=SimpleNamespace(id=2, is_self=False), is_user=False
                ),
                SimpleNamespace(
                    entity=SimpleNamespace(id=3, is_self=True), is_user=True
                ),
            ]

        async def delete_dialog(self, entity):
            deleted.append(entity if isinstance(entity, str) else entity.id)

    count = asyncio.run(
        _delete_chats(Client(), include_personal=True, include_saved=False)
    )
    assert count == 1
    assert deleted == [1]

    # Только «Избранное»: личные чаты не трогаем.
    deleted.clear()
    count = asyncio.run(
        _delete_chats(Client(), include_personal=False, include_saved=True)
    )
    assert count == 1
    assert deleted == ["me"]

    # Оба флага: личный чат и «Избранное».
    deleted.clear()
    count = asyncio.run(
        _delete_chats(Client(), include_personal=True, include_saved=True)
    )
    assert count == 2
    assert deleted == [1, "me"]


def test_cleanup_leaves_basic_groups_and_channels(monkeypatch):
    from app.services import cleanup

    deleted = []

    class Client:
        async def get_dialogs(self, limit=None):
            return [
                SimpleNamespace(entity=SimpleNamespace(id=1), is_group=True, is_channel=False),
                SimpleNamespace(entity=SimpleNamespace(id=2), is_group=False, is_channel=True),
                SimpleNamespace(entity=SimpleNamespace(id=3), is_group=False, is_channel=False),
            ]

        async def delete_dialog(self, entity):
            deleted.append(entity.id)

    async def no_pause():
        pass

    monkeypatch.setattr(cleanup, "_pause", no_pause)
    assert asyncio.run(cleanup._leave_groups(Client())) == 2
    assert deleted == [1, 2]


def test_cleanup_bio_is_cleared_without_about_on_user():
    from app.services.cleanup import _clear_bio

    requests = []

    class Client:
        async def __call__(self, request):
            requests.append(request)

    assert asyncio.run(_clear_bio(Client())) == 1
    assert requests[0].about == ""
    assert requests[0].first_name is None
    assert requests[0].last_name is None


def test_apply_pack_keeps_main_photo_when_upload_count_is_limited(monkeypatch, tmp_path):
    from app.services.telegram import manager

    _use_tmp_storage(monkeypatch, tmp_path)
    monkeypatch.setattr(profiles.settings, "tg_profile_photo_max", 2)
    photos = [
        SimpleNamespace(
            filename=profiles.save_photo(12, f"{index}.jpg", b"\xff\xd8\xff" + b"x" * 50),
            is_main=index == 3, position=index, id=index,
        )
        for index in range(4)
    ]
    pack = SimpleNamespace(first_name="Alex", last_name="", bio="", username="",
                           story_caption="", photos=photos)
    uploaded = []

    class Client:
        async def __call__(self, _request):
            return True

        async def upload_file(self, path):
            uploaded.append(path)
            return None

    monkeypatch.setattr(manager, "get_client", lambda _id: Client())
    report = asyncio.run(profiles.apply_pack(1, pack, post_story=False))
    assert report["photos"] == 2
    assert [path.rsplit("\\", 1)[-1].rsplit("/", 1)[-1] for path in uploaded] == [
        photos[0].filename, photos[3].filename,
    ]
