from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from html.parser import HTMLParser

import pytest
from fastapi.testclient import TestClient

from app.db import Base, SessionLocal, init_db
from app.main import app
from app.models import Account, Campaign, CampaignStep, ParsedChat, ParseJob, Template
from app.services.telegram import manager


@dataclass
class Control:
    tag: str
    attrs: dict[str, str | None]
    form: dict[str, str | None] | None


class PanelForms(HTMLParser):
    """Read native form ownership, including controls outside any form."""

    def __init__(self, markup: str):
        super().__init__()
        self.forms: list[dict[str, str | None]] = []
        self.controls: list[Control] = []
        self.ids: list[str] = []
        self._form: dict[str, str | None] | None = None
        self.feed(markup)

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if values.get("id"):
            self.ids.append(values["id"])
        if tag == "form":
            assert self._form is None, "Nested forms lose native control ownership"
            self._form = values
            self.forms.append(values)
        elif tag in {"input", "button", "select", "textarea"}:
            self.controls.append(Control(tag, values, self._form))

    def handle_endtag(self, tag):
        if tag == "form":
            assert self._form is not None, "Closing form has no matching opening form"
            self._form = None

    def inputs(self, name: str, kind: str) -> list[Control]:
        return [
            control
            for control in self.controls
            if control.tag == "input"
            and control.attrs.get("name") == name
            and control.attrs.get("type") == kind
        ]


@pytest.fixture(autouse=True)
def clean_db(monkeypatch):
    monkeypatch.setattr(manager, "_runtimes", {})
    init_db()
    with SessionLocal() as db:
        for table in reversed(Base.metadata.sorted_tables):
            db.execute(table.delete())
        db.commit()
    yield


@pytest.fixture
def client():
    client = TestClient(app)
    response = client.post("/login", data={"password": "test-password"})
    assert response.status_code in (200, 303)
    yield client
    client.close()


@pytest.mark.parametrize("step", [1, 2])
def test_campaign_send_has_one_audience_and_account_picker(client, step):
    with SessionLocal() as db:
        accounts = [Account(label="One"), Account(label="Two")]
        template = Template(name="Message", body="Hello")
        campaign = Campaign(name="Campaign")
        db.add_all([*accounts, template, campaign])
        db.flush()
        db.add_all(
            CampaignStep(
                campaign_id=campaign.id,
                position=position,
                template_id=template.id,
            )
            for position in (1, 2)
        )
        db.commit()
        campaign_id = campaign.id
        account_ids = [str(account.id) for account in accounts]

    response = client.get(f"/campaigns/{campaign_id}/send?step={step}")
    assert response.status_code == 200
    panel = PanelForms(response.text)
    assert len(panel.ids) == len(set(panel.ids)), "Page IDs must be unique"

    forms = [
        form
        for form in panel.forms
        if form.get("action") == f"/campaigns/{campaign_id}/send"
    ]
    assert len(forms) == 1
    send_form = forms[0]
    assert send_form.get("method", "get").lower() == "post"

    audience = panel.inputs("audience", "radio")
    expected = ["all", "new", "replied"] + (["prev"] if step > 1 else [])
    assert Counter(control.attrs.get("value") for control in audience) == Counter(expected)
    account_picker = panel.inputs("account_ids", "checkbox")
    assert Counter(control.attrs.get("value") for control in account_picker) == Counter(account_ids)
    assert all(control.form is send_form for control in [*audience, *account_picker])


def test_parser_bulk_actions_submit_the_same_selected_chats(client):
    with SessionLocal() as db:
        account = Account(label="Parser")
        db.add(account)
        db.flush()
        job = ParseJob(title="Topic", keywords="topic", account_id=account.id)
        db.add(job)
        db.flush()
        chats = [
            ParsedChat(
                job_id=job.id,
                chat_id=7000 + index,
                title=f"Chat {index}",
                score=80,
                status="pending",
                can_write=True,
            )
            for index in (1, 2)
        ]
        db.add_all(chats)
        db.commit()
        job_id = job.id
        chat_ids = [str(chat.id) for chat in chats]

    response = client.get(f"/parser?job_id={job_id}")
    assert response.status_code == 200
    panel = PanelForms(response.text)
    selected_chats = panel.inputs("chat_ids", "checkbox")
    assert Counter(control.attrs.get("value") for control in selected_chats) == Counter(chat_ids)
    forms = [form for form in panel.forms if form.get("action") == "/parser/chats/mark"]
    assert len(forms) == 1
    batch_form = forms[0]
    assert batch_form.get("method", "get").lower() == "post"
    assert all(control.form is batch_form for control in selected_chats)

    actions = {"/parser/chats/mark", "/parser/chats/delete", "/parser/chats/join"}
    submitters = [
        control
        for control in panel.controls
        if control.tag == "button"
        and control.attrs.get("type", "submit") == "submit"
        and control.form is not None
    ]
    matching = [
        control
        for control in submitters
        if (control.attrs.get("formaction") or control.form.get("action")) in actions
    ]
    assert {
        control.attrs.get("formaction") or control.form.get("action")
        for control in matching
    } == actions
    assert all(control.form is batch_form for control in matching)
    assert any(
        control.tag == "select"
        and control.attrs.get("name") == "account_id"
        and control.form is batch_form
        for control in panel.controls
    ), "Joining must submit the sender account with the selected chats"
