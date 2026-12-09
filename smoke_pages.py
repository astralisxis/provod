from __future__ import annotations

import asyncio
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="provod-smoke-")
os.environ["PANEL_PASSWORD"] = "test-password"
os.environ["SECRET_KEY"] = "smoke"
os.environ["TELEGRAM_BOT_TOKEN"] = ""
os.environ["TELEGRAM_ADMIN_IDS"] = ""
os.environ["AI_API_KEY"] = ""

from fastapi.testclient import TestClient  # noqa: E402

from app.db import SessionLocal, init_db  # noqa: E402
from app.main import app  # noqa: E402
from app.models import (  # noqa: E402
    LEAD_IN_WORK,
    LEAD_NEW,
    LEAD_OPTED_OUT,
    Account,
    Campaign,
    CampaignStep,
    DialogState,
    GroupOutreach,
    Lead,
    OutboundMessage,
    ParsedChat,
    ParseJob,
    ProfilePack,
    Reply,
    Template,
)
from app.utils import utcnow  # noqa: E402

init_db()
with SessionLocal() as db:
    account = Account(label="Рабочий номер", phone="+79990000001", status="connected")
    db.add(account)
    db.flush()

    template = Template(name="Первый контакт", body="Здравствуйте, {{name}}!")
    db.add(template)
    db.flush()

    campaign = Campaign(name="Заявки с сайта", account_id=account.id, status="active")
    db.add(campaign)
    db.flush()
    db.add(
        CampaignStep(
            campaign_id=campaign.id, position=1, template_id=template.id
        )
    )

    lead_a = Lead(phone="+79990000010", name="Иван", status=LEAD_IN_WORK, source="сайт")
    lead_b = Lead(phone="+79990000011", name="Мария", status=LEAD_NEW, source="csv")
    lead_c = Lead(phone="+79990000012", name="Олег", status=LEAD_OPTED_OUT)
    db.add_all([lead_a, lead_b, lead_c])
    db.flush()

    db.add(
        OutboundMessage(
            campaign_id=campaign.id,
            lead_id=lead_a.id,
            account_id=account.id,
            step_position=1,
            body="Здравствуйте, Иван!",
            status="sent",
            sent_at=utcnow(),
            delivered_at=utcnow(),
        )
    )
    db.add(Reply(lead_id=lead_a.id, phone=lead_a.phone, name="Иван", text="Да, интересно"))
    db.add(
        DialogState(
            lead_id=lead_a.id,
            account_id=account.id,
            stage="negotiating",
            lang="ru",
            ai_messages=3,
            last_ai_at=utcnow(),
        )
    )
    pack = ProfilePack(title="Анна, 24", first_name="Анна", language="ru")
    db.add(pack)
    db.flush()

    parse_job = ParseJob(
        title="крипта", keywords="крипта, обмен", account_id=account.id
    )
    db.add(parse_job)
    db.flush()
    db.add(
        ParsedChat(
            job_id=parse_job.id,
            chat_id=5001,
            title="Crypto Talk",
            lang="en",
            score=70,
            status="pending",
            can_write=True,
            username="cryptotalk",
        )
    )
    outreach = GroupOutreach(
        name="Группы",
        account_id=account.id,
        template_id=template.id,
        status="draft",
    )
    db.add(outreach)
    db.commit()
    account_id = account.id
    campaign_id = campaign.id
    pack_id = pack.id
    job_id = parse_job.id
    outreach_id = outreach.id

client = TestClient(app)
login = client.post("/login", data={"password": "test-password"})
assert login.status_code in (200, 303), login.status_code

PAGES = [
    "/",
    "/leads",
    "/leads?status=in_work",
    "/leads?status=worked",
    "/leads?q=Иван",
    "/import",
    "/campaigns",
    f"/campaigns/{campaign_id}",
    f"/campaigns/{campaign_id}/send?step=1",
    "/templates",
    f"/parser?job_id={job_id}",
    "/parser",
    "/group-campaigns",
    f"/group-campaigns?campaign_id={outreach_id}",
    "/replies",
    "/accounts",
    f"/accounts/{account_id}",
    "/profiles",
    f"/profiles/{pack_id}",
    "/ai",
    "/ai/test",
    "/settings",
]

failures = []
for url in PAGES:
    response = client.get(url)
    marker = "Провод"
    ok = response.status_code == 200 and marker in response.text
    print(f"{'OK ' if ok else 'FAIL'} {response.status_code} {url}")
    if not ok:
        failures.append((url, response.status_code))

# Форма входа рендерится на тёмном рельсе отдельной страницей.
guest = TestClient(app)
login_page = guest.get("/login")
assert login_page.status_code == 200
assert "Вход в панель" in login_page.text
print("OK  200 /login (guest)")

assert not failures, failures
print("\nall pages render in the new shell")