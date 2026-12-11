from __future__ import annotations

from html.parser import HTMLParser

import pytest
from fastapi.testclient import TestClient

from app.db import Base, SessionLocal, init_db
from app.main import app
from app.services import dialog_policy
from app.services.store import all_settings, get_setting, set_many


class SettingsMarkup(HTMLParser):
    def __init__(self, markup: str):
        super().__init__()
        self.textareas: dict[str, str] = {}
        self.owners: dict[str, str] = {}
        self.selected: dict[str, str] = {}
        self.checkboxes: dict[str, bool] = {}
        self.checkbox_owners: dict[str, str] = {}
        self._form = None
        self._textarea = None
        self._select = None
        self.feed(markup)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "form":
            assert self._form is None, "Settings forms must not be nested"
            self._form = attrs.get("action")
        elif tag == "textarea":
            self._textarea = attrs["name"]
            self.textareas[self._textarea] = ""
            self.owners[self._textarea] = self._form
        elif tag == "select":
            self._select = attrs.get("name")
        elif tag == "option" and self._select and "selected" in attrs:
            self.selected[self._select] = attrs.get("value")
        elif tag == "input" and attrs.get("type") == "checkbox":
            self.checkboxes[attrs["name"]] = "checked" in attrs
            self.checkbox_owners[attrs["name"]] = self._form

    def handle_data(self, data):
        if self._textarea:
            self.textareas[self._textarea] += data

    def handle_endtag(self, tag):
        if tag == "form":
            self._form = None
        elif tag == "textarea":
            self._textarea = None
        elif tag == "select":
            self._select = None


@pytest.fixture(autouse=True)
def clean_db():
    init_db()
    with SessionLocal() as db:
        for table in reversed(Base.metadata.sorted_tables):
            db.execute(table.delete())
        db.commit()


@pytest.fixture
def client():
    client = TestClient(app, follow_redirects=False)
    assert client.post("/login", data={"password": "test-password"}).status_code == 303
    yield client
    client.close()


def _instructions(**changes):
    return {
        "ai_dialog_mode": "custom",
        "ai_dialog_prompt": "Ты помощник автора объявления.\nПомоги уточнить заявку.",
        "ai_dialog_steps": "1. Ответь на вопрос.\n2. Уточни город.\n3. Передай оператору.",
        "ai_dialog_behavior": "Пиши кратко, обращайся на вы.",
        **changes,
    }


def _defaults():
    return {
        "ai_dialog_prompt": dialog_policy.DEFAULT_PROMPT,
        "ai_dialog_steps": dialog_policy.DEFAULT_STEPS,
        "ai_dialog_behavior": dialog_policy.DEFAULT_BEHAVIOR,
    }


def test_settings_show_editable_default_ai_instructions(client):
    response = client.get("/settings")

    assert response.status_code == 200
    markup = SettingsMarkup(response.text)
    assert markup.textareas == _defaults()
    assert markup.selected["ai_dialog_mode"] == "builtin"
    assert set(markup.owners.values()) == {"/settings/ai-dialog"}


@pytest.mark.parametrize("mode", ["builtin", "custom"])
def test_ai_instructions_round_trip_without_changing_general_settings(client, mode):
    set_many({"autosend_enabled": "0", "ai_enabled": "1", "default_daily_limit": "17"})
    values = _instructions(
        ai_dialog_mode=mode,
        ai_dialog_prompt='Отвечай «по делу».\n</textarea><script>alert("test")</script>',
    )

    response = client.post("/settings/ai-dialog", data=values)

    assert response.status_code == 303
    assert response.headers["location"].endswith("#ai-dialog-settings")
    saved = all_settings()
    assert all(saved[key] == value for key, value in values.items())
    assert saved["autosend_enabled"] == "0"
    assert saved["ai_enabled"] == "1"
    assert saved["default_daily_limit"] == "17"
    response = client.get("/settings")
    markup = SettingsMarkup(response.text)
    assert markup.selected["ai_dialog_mode"] == mode
    assert markup.textareas == {key: value for key, value in values.items() if key != "ai_dialog_mode"}
    assert '<script>alert("test")</script>' not in response.text


def test_blank_ai_fields_restore_each_default(client):
    response = client.post(
        "/settings/ai-dialog",
        data=_instructions(ai_dialog_prompt="   ", ai_dialog_steps="", ai_dialog_behavior="\n"),
    )

    assert response.status_code == 303
    assert get_setting("ai_dialog_mode") == "custom"
    assert all(get_setting(key) == value for key, value in _defaults().items())
    assert SettingsMarkup(client.get("/settings").text).textareas == _defaults()


@pytest.mark.parametrize(
    "changes,error_text",
    [
        ({"ai_dialog_mode": "unknown"}, "Выберите встроенный или свой сценарий"),
        (
            {"ai_dialog_steps": "Я" * (dialog_policy.MAX_INSTRUCTION_LENGTH + 1)},
            "Настройки не сохранены",
        ),
    ],
)
def test_invalid_ai_instructions_preserve_saved_settings_and_submitted_text(client, changes, error_text):
    set_many({**_instructions(), "autosend_enabled": "0"})
    before = all_settings()
    values = _instructions(ai_dialog_prompt="Новый текст, который нельзя потерять", **changes)

    response = client.post("/settings/ai-dialog", data=values)

    assert response.status_code == 422
    assert error_text in response.text
    assert all_settings() == before
    markup = SettingsMarkup(response.text)
    assert markup.textareas == {key: value for key, value in values.items() if key != "ai_dialog_mode"}


def test_reset_restores_ai_defaults_and_preserves_general_settings(client):
    set_many({**_instructions(), "autosend_enabled": "0", "ai_enabled": "1"})

    response = client.post("/settings/ai-dialog/reset")

    assert response.status_code == 303
    assert get_setting("ai_dialog_mode") == "builtin"
    assert all(get_setting(key) == value for key, value in _defaults().items())
    assert get_setting("autosend_enabled") == "0"
    assert get_setting("ai_enabled") == "1"


def test_saving_general_settings_preserves_ai_instructions(client):
    values = _instructions()
    set_many(values)

    response = client.post("/settings", data={"ai_enabled": "1", "default_daily_limit": "23"})

    assert response.status_code == 303
    assert all(get_setting(key) == value for key, value in values.items())
    assert get_setting("default_daily_limit") == "23"


def test_ai_reply_audit_is_opt_in_and_owned_by_general_settings_form(client):
    markup = SettingsMarkup(client.get("/settings").text)
    assert markup.checkboxes["ai_reply_audit_enabled"] is False
    assert markup.checkbox_owners["ai_reply_audit_enabled"] == "/settings"


def test_ai_reply_audit_can_be_enabled_then_unchecked_without_changing_instructions(client):
    instructions = _instructions()
    set_many(instructions)

    response = client.post("/settings", data={"ai_enabled": "1", "ai_reply_audit_enabled": "1"})
    assert response.status_code == 303
    assert get_setting("ai_reply_audit_enabled") == "1"
    assert SettingsMarkup(client.get("/settings").text).checkboxes["ai_reply_audit_enabled"] is True
    assert all(get_setting(key) == value for key, value in instructions.items())

    response = client.post("/settings/ai-dialog/reset")
    assert response.status_code == 303
    assert get_setting("ai_reply_audit_enabled") == "1"

    response = client.post("/settings", data={"ai_enabled": "1"})
    assert response.status_code == 303
    assert get_setting("ai_reply_audit_enabled") == "0"
    assert SettingsMarkup(client.get("/settings").text).checkboxes["ai_reply_audit_enabled"] is False


@pytest.mark.parametrize("path", ["/settings/ai-dialog", "/settings/ai-dialog/reset"])
def test_ai_instruction_actions_require_login(path):
    with TestClient(app, follow_redirects=False) as client:
        set_many(_instructions())
        before = all_settings()
        response = client.post(path, data=_instructions(ai_dialog_prompt="Изменённый промпт"))

    assert response.status_code == 303
    assert response.headers["location"] == "/login"
    assert all_settings() == before
