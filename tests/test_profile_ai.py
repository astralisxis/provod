from __future__ import annotations

import asyncio
from types import SimpleNamespace

from app.services import profile_ai


def _pack(**kwargs):
    base = {
        "first_name": None,
        "last_name": None,
        "username": None,
        "bio": None,
        "story_caption": None,
        "language": "ru",
        "title": "Без названия",
    }
    base.update(kwargs)
    return SimpleNamespace(**base)


def test_generate_fields_uses_selected_language_and_names(monkeypatch):
    calls: list[list[dict]] = []

    async def fake_complete(messages, **_kwargs):
        calls.append(messages)
        return profile_ai.ai.AIResult(
            True,
            text=(
                '{"first_name": "Anna", "last_name": "Müller", '
                '"username": "anna_m", "bio": "Kaffee und Musik", '
                '"story_caption": "Guten Morgen"}'
            ),
        )

    monkeypatch.setattr(profile_ai.ai, "configured", lambda: True)
    monkeypatch.setattr(profile_ai.ai, "complete", fake_complete)

    result = asyncio.run(
        profile_ai.generate_fields(_pack(language="de"), photo_count=3)
    )

    assert result["ok"] is True
    assert result["fields"]["first_name"] == "Anna"
    assert result["fields"]["last_name"] == "Müller"
    assert result["fields"]["username"] == "anna_m"
    system = calls[0][0]["content"]
    prompt = calls[0][1]["content"]
    assert "немецком" in system
    assert "Deutsch" in prompt
    assert "если имя уже задано" in prompt


def test_generate_fields_keeps_existing_names(monkeypatch):
    async def fake_complete(_messages, **_kwargs):
        return profile_ai.ai.AIResult(
            True,
            text=(
                '{"first_name": "Другое", "last_name": "Имя", '
                '"username": "anna_m", "bio": "Кофе и музыка", '
                '"story_caption": "Утро"}'
            ),
        )

    monkeypatch.setattr(profile_ai.ai, "configured", lambda: True)
    monkeypatch.setattr(profile_ai.ai, "complete", fake_complete)

    result = asyncio.run(
        profile_ai.generate_fields(
            _pack(first_name="Анна", last_name="Смирнова", language="ru"),
            photo_count=1,
        )
    )

    assert result["fields"]["first_name"] == "Анна"
    assert result["fields"]["last_name"] == "Смирнова"


def test_normalize_language_falls_back_to_english():
    assert profile_ai.normalize_language("EN") == "en"
    assert profile_ai.normalize_language("xx") == "en"
    assert profile_ai.normalize_language(None) == "en"


def test_english_profile_asks_for_american_names(monkeypatch):
    calls: list[list[dict]] = []

    async def fake_complete(messages, **_kwargs):
        calls.append(messages)
        return profile_ai.ai.AIResult(
            True,
            text=(
                '{"first_name": "Emily", "last_name": "Carter", '
                '"username": "emily_carter", "bio": "Coffee and books", '
                '"story_caption": "Morning walk"}'
            ),
        )

    monkeypatch.setattr(profile_ai.ai, "configured", lambda: True)
    monkeypatch.setattr(profile_ai.ai, "complete", fake_complete)

    result = asyncio.run(
        profile_ai.generate_fields(_pack(language="en"), photo_count=2)
    )

    assert result["ok"] is True
    prompt = calls[0][1]["content"]
    assert "американское или британское" in prompt
    assert "Не используй русские или славянские имена" in prompt
    assert "латиницей" in prompt


def test_generate_fields_retries_taken_username(monkeypatch):
    calls: list[list[dict]] = []

    async def fake_complete(messages, **_kwargs):
        calls.append(messages)
        username = "emily_carter" if len(calls) == 1 else "emily_c_27"
        return profile_ai.ai.AIResult(
            True,
            text=(
                '{"first_name": "Emily", "last_name": "Carter", '
                f'"username": "{username}", "bio": "Coffee and books", '
                '"story_caption": "Morning walk"}'
            ),
        )

    async def checker(username: str):
        return username != "emily_carter"

    monkeypatch.setattr(profile_ai.ai, "configured", lambda: True)
    monkeypatch.setattr(profile_ai.ai, "complete", fake_complete)

    result = asyncio.run(
        profile_ai.generate_fields(
            _pack(language="en"), photo_count=2, username_checker=checker
        )
    )

    assert result["ok"] is True
    assert result["fields"]["username"] == "emily_c_27"
    assert result["username_checked"] is True
    assert len(calls) == 2
    assert "уже заняты" in calls[1][1]["content"]


def test_generate_fields_marks_unchecked_username(monkeypatch):
    async def fake_complete(_messages, **_kwargs):
        return profile_ai.ai.AIResult(
            True,
            text=(
                '{"first_name": "Emily", "last_name": "Carter", '
                '"username": "emily_carter", "bio": "Coffee and books", '
                '"story_caption": "Morning walk"}'
            ),
        )

    async def checker(_username: str):
        return None

    monkeypatch.setattr(profile_ai.ai, "configured", lambda: True)
    monkeypatch.setattr(profile_ai.ai, "complete", fake_complete)

    result = asyncio.run(
        profile_ai.generate_fields(
            _pack(language="en"), photo_count=2, username_checker=checker
        )
    )

    assert result["ok"] is True
    assert result["username_checked"] is None


def test_generate_fields_rejects_cyrillic_names_for_english(monkeypatch):
    calls: list[list[dict]] = []

    async def fake_complete(messages, **_kwargs):
        calls.append(messages)
        first = "Иван" if len(calls) == 1 else "Emily"
        return profile_ai.ai.AIResult(
            True,
            text=(
                f'{{"first_name": "{first}", "last_name": "Carter", '
                '"username": "emily_carter", "bio": "Coffee", '
                '"story_caption": "Morning"}'
            ),
        )

    monkeypatch.setattr(profile_ai.ai, "configured", lambda: True)
    monkeypatch.setattr(profile_ai.ai, "complete", fake_complete)

    result = asyncio.run(
        profile_ai.generate_fields(_pack(language="en"), photo_count=1)
    )

    assert result["ok"] is True
    assert result["fields"]["first_name"] == "Emily"
    assert len(calls) == 2


def test_generate_fields_rejects_transliterated_slavic_names(monkeypatch):
    calls: list[list[dict]] = []

    async def fake_complete(messages, **_kwargs):
        calls.append(messages)
        first, last = (
            ("Dmitry", "Volkov") if len(calls) == 1 else ("Emily", "Carter")
        )
        return profile_ai.ai.AIResult(
            True,
            text=(
                f'{{"first_name": "{first}", "last_name": "{last}", '
                '"username": "emily_carter", "bio": "Coffee", '
                '"story_caption": "Morning"}'
            ),
        )

    monkeypatch.setattr(profile_ai.ai, "configured", lambda: True)
    monkeypatch.setattr(profile_ai.ai, "complete", fake_complete)

    result = asyncio.run(
        profile_ai.generate_fields(_pack(language="en"), photo_count=1)
    )

    assert result["ok"] is True
    assert result["fields"]["last_name"] == "Carter"
    assert len(calls) == 2
    assert "славянских" in calls[1][1]["content"]
