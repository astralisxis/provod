from __future__ import annotations

import asyncio
import csv
import html
import io
import json
import logging
import shutil
import uuid
from pathlib import Path
from urllib.parse import quote, urlsplit

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, or_, select

from ..config import BASE_DIR, settings
from ..db import SessionLocal
from ..models import (
    ACCOUNT_CODE,
    ACCOUNT_CONNECTED,
    ACCOUNT_PASSWORD,
    CAMPAIGN_ACTIVE,
    CAMPAIGN_DONE,
    CAMPAIGN_DRAFT,
    CAMPAIGN_PAUSED,
    CHAT_APPROVED,
    CHAT_PENDING,
    CHAT_REJECTED,
    CHAT_SENT,
    DIALOG_AWAITING_SITE,
    ENROLL_PENDING,
    ENROLL_SENDING,
    GROUP_ACTIVE,
    GROUP_DONE,
    GROUP_DRAFT,
    GROUP_PAUSED,
    GROUP_SEND_FAILED,
    GROUP_SEND_SENT,
    LEAD_FAILED,
    LEAD_IN_WORK,
    LEAD_NEW,
    LEAD_OPTED_OUT,
    LEAD_REPLIED,
    PARSE_DONE,
    PARSE_DRAFT,
    PARSE_ERROR,
    PARSE_RUNNING,
    Account,
    Campaign,
    CampaignStep,
    DialogState,
    Enrollment,
    EventLog,
    GroupOutreach,
    GroupSendLog,
    Lead,
    OutboundMessage,
    ParsedChat,
    ParseJob,
    ProfilePack,
    ProfilePhoto,
    Reply,
    Template,
    TemplateVersion,
    campaign_step_templates,
)
from ..services import chat_eval
from ..services import cleanup as cleanup_service
from ..services import group_sender, parser
from ..services import profile_ai, profiles, session_import
from ..services.broadcast import (
    account_rows,
    audience_counts,
    available_today,
    create_queue,
    queue_pending,
    stop_queue,
)
from ..services.events import log_event
from ..services import importer
from ..services.notifier import notifier
from ..services.stats import ai_stats, daily_series, today_stats
from ..services.store import (
    all_settings,
    get_bool,
    get_int,
    get_setting,
    set_bool,
    set_many,
)
from ..services.telegram import check_proxy_url, manager
from ..services import ai, ai_dialog, dialog_policy
from ..services.phone import normalize_phone
from ..utils import from_local, fmt_dt, now_local, render_template as render_body, utcnow

BASE_DIR_PATH = Path(BASE_DIR)
templates = Jinja2Templates(directory=str(BASE_DIR_PATH / "app" / "web" / "templates"))
templates.env.filters["dt"] = fmt_dt
templates.env.globals["settings"] = settings

log = logging.getLogger("provod.web")

LABELS = {
    "disconnected": "Отключён",
    "connecting": "Подключается",
    "code": "Ожидает код",
    "password": "Нужен пароль",
    "connected": "Подключён",
    "error": "Ошибка",
    "new": "Новый",
    "in_work": "В работе",
    "replied": "Ответил",
    "opted_out": "Отказ",
    "failed": "Не дошло",
    "draft": "Черновик",
    "active": "Активна",
    "paused": "Пауза",
    "done": "Завершена",
    "pending": "В очереди",
    "sending": "Отправляется",
    "stopped": "Остановлен",
    "running": "Выполняется",
    "partial": "Частично",
    "cancelled": "Отменена",
    "none": "Не запускалась",
    "approved": "Одобрен",
    "rejected": "Отклонён",
    "sent": "Отправлено",
}
templates.env.globals["labels"] = LABELS
templates.env.globals["language_name"] = chat_eval.language_name

PER_PAGE = 100


def _today_start_utc():
    return from_local(now_local().replace(hour=0, minute=0, second=0, microsecond=0))

auth_router = APIRouter()


def require_auth(request: Request) -> None:
    if request.session.get("auth") is True:
        return
    if request.headers.get("hx-request") == "true":
        raise HTTPException(status_code=401, headers={"HX-Redirect": "/login"})
    raise HTTPException(status_code=303, headers={"Location": "/login"})


protected = APIRouter(dependencies=[Depends(require_auth)])


def page(request: Request, name: str, **context):
    context.setdefault("path", request.url.path)
    return templates.TemplateResponse(request=request, name=name, context=context)


def go(url: str) -> RedirectResponse:
    return RedirectResponse(url=url, status_code=303)


def flash_ok(text: str) -> RedirectResponse:
    return go("/?ok=" + quote(text))


# --------------------------------------------------------------------------- #
# Авторизация
# --------------------------------------------------------------------------- #
@auth_router.get("/login")
def login_page(request: Request):
    if request.session.get("auth") is True:
        return go("/")
    return page(request, "login.html", error=None)


@auth_router.post("/login")
def login_submit(request: Request, password: str = Form("")):
    import secrets

    entered = (password or "").strip()
    expected = (settings.panel_password or "").strip()
    if secrets.compare_digest(entered.encode("utf-8"), expected.encode("utf-8")):
        request.session.clear()
        request.session["auth"] = True
        log.info("Вход в панель выполнен")
        return go("/")
    log.warning("Неудачная попытка входа в панель")
    return page(request, "login.html", error="Неверный пароль")


@auth_router.post("/logout")
def logout(request: Request):
    request.session.clear()
    return go("/login")


# --------------------------------------------------------------------------- #
# Обзор
# --------------------------------------------------------------------------- #
@protected.get("/")
def dashboard(request: Request):
    stats = today_stats()
    series = daily_series(7)
    max_sent = max([row["sent"] for row in series] + [1])
    with SessionLocal() as db:
        accounts = db.scalars(
            select(Account).order_by(Account.id)
        ).all()
        campaigns = db.scalars(select(Campaign).order_by(Campaign.id.desc()).limit(8)).all()
        events = db.scalars(select(EventLog).order_by(EventLog.id.desc()).limit(15)).all()
        queue = db.scalar(
            select(func.count(Enrollment.id)).where(
                Enrollment.status.in_([ENROLL_PENDING, ENROLL_SENDING])
            )
        ) or 0
    autosend_enabled = get_bool("autosend_enabled", True)
    return page(
        request,
        "dashboard.html",
        stats=stats,
        series=series,
        max_sent=max_sent,
        accounts=accounts,
        campaigns=campaigns,
        events=events,
        queue=queue,
        autosend_enabled=autosend_enabled,
        auto_refresh_seconds=8 if (queue or autosend_enabled) else None,
    )


# --------------------------------------------------------------------------- #
# ИИ-диалоги
# --------------------------------------------------------------------------- #
DIALOG_STAGE_LABELS = {
    "awaiting_site": "Ждёт сайт",
    "negotiating": "Торг",
    "payment": "Оплата",
    "awaiting_wallet": "Ждёт реквизиты",
    "awaiting_amount": "Ждёт сумму",
    "operator": "У оператора",
    "skipped": "Пропущен",
}

DEFAULT_TEST_MESSAGE = "Здравствуйте! Подскажите, что из вашего каталога есть в наличии?"

# Последняя проверка модели — для отображения на странице /ai.
_ai_check_state: dict | None = None


@protected.get("/ai")
def ai_page(request: Request):
    return page(
        request,
        "ai.html",
        ai=ai_stats(),
        dialogs=ai_dialog.active_dialogs(30),
        ai_enabled=get_bool("ai_enabled", settings.ai_enabled),
        ai_key_ok=bool(settings.ai_api_key.strip()),
        model=settings.ai_model,
        stages=DIALOG_STAGE_LABELS,
        check=_ai_check_state,
        auto_refresh_seconds=8 if get_bool("autosend_enabled", True) else None,
    )


@protected.post("/ai/check")
async def ai_check():
    global _ai_check_state
    result = await ai.check()
    _ai_check_state = {
        "ok": result.ok,
        "ms": result.ms,
        "model": result.model,
        "text": result.text,
        "error": result.error,
        "at": now_local(),
    }
    message = f"ИИ ответил за {result.ms} мс" if result.ok else "ИИ не ответил"
    return go("/ai?ok=" + quote(message) + "#check")


@protected.post("/ai/toggle")
def ai_toggle(value: str = Form("1")):
    enabled = value == "1"
    set_many({"ai_enabled": "1" if enabled else "0"})
    log_event("ai", "ИИ включён" if enabled else "ИИ выключен")
    return go("/ai?ok=" + quote("ИИ включён" if enabled else "ИИ выключен"))


@protected.post("/ai/{lead_id}/release")
def ai_release(lead_id: int):
    if not ai_dialog.release_dialog(lead_id):
        return go("/ai?err=" + quote("Диалог не найден"))
    return go("/ai?ok=" + quote("Диалог возвращён ИИ"))


# --------------------------------------------------------------------------- #
# Тестовый режим ИИ
# --------------------------------------------------------------------------- #
def _test_leads(limit: int = 10) -> list[dict]:
    with SessionLocal() as db:
        rows = (
            db.query(Lead, DialogState)
            .outerjoin(DialogState, DialogState.lead_id == Lead.id)
            .filter(Lead.source == "ai_test")
            .order_by(Lead.id.desc())
            .limit(limit)
            .all()
        )
        return [
            {
                "id": lead.id,
                "name": lead.name or "Тест ИИ",
                "phone": lead.phone,
                "stage": state.stage if state else None,
                "ai_messages": state.ai_messages if state else 0,
                "updated_at": state.updated_at if state else lead.created_at,
                "transcript": ai_dialog.transcript_for_lead(lead.id),
            }
            for lead, state in rows
        ]


@protected.get("/ai/test")
async def ai_test_page(request: Request):
    with SessionLocal() as db:
        accounts = db.scalars(
            select(Account)
            .where(
                Account.status == ACCOUNT_CONNECTED,
            )
            .order_by(Account.id)
        ).all()
        # Показываем только реально живые подключения: статус в БД может
        # остаться «подключён», когда websocket уже умер.
        accounts = [
            account
            for account in accounts
            if not manager.has_runtime(account.id) or await manager.is_live(account.id)
        ]
    return page(
        request,
        "ai_test.html",
        accounts=accounts,
        test_leads=_test_leads(),
        default_message=DEFAULT_TEST_MESSAGE,
        stages=DIALOG_STAGE_LABELS,
        ai_enabled=get_bool("ai_enabled", settings.ai_enabled),
        ai_key_ok=bool(settings.ai_api_key.strip()),
    )


@protected.post("/ai/test/send")
async def ai_test_send(
    phone: str = Form(...),
    name: str = Form(""),
    account_id: str = Form(""),
    message: str = Form(""),
):
    normalized = normalize_phone(phone)
    if not normalized:
        return go("/ai/test?err=" + quote("Неверный номер телефона"))

    body = (message or "").strip() or DEFAULT_TEST_MESSAGE
    with SessionLocal() as db:
        requested = None
        if account_id.strip().isdigit():
            requested = db.get(Account, int(account_id.strip()))
        connected_accounts = db.scalars(
            select(Account)
            .where(
                Account.status == ACCOUNT_CONNECTED,
            )
            .order_by(Account.id)
        ).all()
        live_accounts = [
            account
            for account in connected_accounts
            if not manager.has_runtime(account.id) or await manager.is_live(account.id)
        ]
        if requested is not None and requested in live_accounts:
            account = requested
        else:
            account = live_accounts[0] if live_accounts else None
        if account is None:
            return go(
                "/ai/test?err="
                + quote(
                    "Аккаунт Telegram сейчас не подключён или переподключается — "
                    "подождите несколько секунд и попробуйте снова"
                )
            )

        lead = db.query(Lead).filter(Lead.phone == normalized).one_or_none()
        if lead is None:
            lead = Lead(
                phone=normalized,
                name=(name or "").strip() or "Тест ИИ",
                source="ai_test",
            )
            db.add(lead)
            db.flush()
        else:
            lead.source = "ai_test"
            if (name or "").strip():
                lead.name = name.strip()

        state = db.query(DialogState).filter(DialogState.lead_id == lead.id).one_or_none()
        if state is None:
            state = DialogState(
                lead_id=lead.id,
                account_id=account.id,
                stage=DIALOG_AWAITING_SITE,
            )
            db.add(state)
        else:
            state.account_id = account.id
            state.stage = DIALOG_AWAITING_SITE
            state.operator_chat_id = None
            state.skip_reason = None
        db.commit()
        account_pk = account.id
        state_pk = state.id

    try:
        await manager.send_text(account_pk, normalized, body)
    except Exception as exc:  # noqa: BLE001
        return go("/ai/test?err=" + quote(f"Не отправлено: {exc}"))

    ai_dialog.append_buyer_message(state_pk, body)
    log_event("ai_test", f"Тестовое сообщение на {normalized}")
    return go(
        "/ai/test?ok="
        + quote("Сообщение отправлено. Ответьте с этого номера в Telegram.")
    )


@protected.post("/ai/test/{lead_id}/reply")
async def ai_test_reply(lead_id: int, text: str = Form("")):
    body = (text or "").strip()
    if not body:
        return go("/ai/test?err=" + quote("Введите ответ лида"))

    with SessionLocal() as db:
        lead = db.get(Lead, lead_id)
        if lead is None or lead.source != "ai_test":
            return go("/ai/test?err=" + quote("Тестовый лид не найден"))
        phone = lead.phone
        name = lead.name or "Тест ИИ"
        state = db.query(DialogState).filter(DialogState.lead_id == lead_id).one_or_none()
        account_id = state.account_id if state else None
        if account_id is None:
            account = db.scalar(
                select(Account)
                .where(
                    Account.status == ACCOUNT_CONNECTED,
                )
                .order_by(Account.id)
            )
            account_id = account.id if account else None

    if account_id is None:
        return go("/ai/test?err=" + quote("Нет подключённого Telegram-аккаунта"))

    if not ai.configured():
        return go("/ai/test?err=" + quote("AI_API_KEY не задан — ИИ не ответит"))
    if not get_bool("ai_enabled", settings.ai_enabled):
        return go(
            "/ai/test?err="
            + quote("ИИ выключен — включите его на странице «ИИ-диалоги»")
        )

    await ai_dialog.handle_incoming(account_id, phone, body, name)
    return go(
        "/ai/test?ok="
        + quote("Ответ лида обработан. Ответ ИИ отправлен в Telegram.")
    )


@protected.post("/ai/test/{lead_id}/reset")
def ai_test_reset(lead_id: int):
    with SessionLocal() as db:
        lead = db.get(Lead, lead_id)
        if lead is None or lead.source != "ai_test":
            return go("/ai/test?err=" + quote("Тестовый лид не найден"))
        db.query(DialogState).filter(DialogState.lead_id == lead_id).delete()
        db.commit()
    return go("/ai/test?ok=" + quote("Диалог сброшен — ИИ начнёт заново"))


# --------------------------------------------------------------------------- #
# Автоотправка
# --------------------------------------------------------------------------- #
def _safe_next(next_url: str) -> str:
    value = (next_url or "").strip()
    if (
        value.startswith("/")
        and not value.startswith("//")
        and "\\" not in value
        and not any(ord(char) < 32 or ord(char) == 127 for char in value)
    ):
        return value
    return "/"


def _back_with_ok(next_url: str, message: str):
    target = _safe_next(next_url)
    parts = urlsplit(target)
    query = f"{parts.query}&" if parts.query else ""
    return go(parts._replace(query=f"{query}ok={quote(message)}").geturl())


def _back_with_err(next_url: str, message: str):
    target = _safe_next(next_url)
    parts = urlsplit(target)
    query = f"{parts.query}&" if parts.query else ""
    return go(parts._replace(query=f"{query}err={quote(message)}").geturl())


@protected.post("/autosend/start")
def autosend_start(next: str = Form("/")):
    set_many({"autosend_enabled": "1"})
    log_event("autosend", "Отправка разрешена")
    return _back_with_ok(next, "Отправка разрешена")


@protected.post("/autosend/stop")
def autosend_stop(next: str = Form("/")):
    set_many({"autosend_enabled": "0"})
    log_event("autosend", "Отправка остановлена")
    return _back_with_ok(next, "Отправка остановлена")


# --------------------------------------------------------------------------- #
# Настройки
# --------------------------------------------------------------------------- #
def _settings_values() -> dict:
    store = all_settings()
    return {
        "notify_each_send": store.get(
            "notify_each_send", "1" if settings.notify_each_send else "0"
        ),
        "digest_enabled": store.get("digest_enabled", "1"),
        "digest_time": store.get("digest_time", settings.digest_time),
        "autopause_on_reply": store.get("autopause_on_reply", "1"),
        "autosend_enabled": store.get("autosend_enabled", "1"),
        "default_daily_limit": store.get("default_daily_limit", "50"),
        "default_jitter_min": store.get("default_jitter_min", "30"),
        "default_jitter_max": store.get("default_jitter_max", "120"),
        "stop_words": store.get("stop_words", settings.stop_words),
        "ai_enabled": store.get("ai_enabled", "1" if settings.ai_enabled else "0"),
    }


@protected.get("/settings")
def settings_page(request: Request):
    return _settings_page(request)


def _settings_page(
    request: Request,
    *,
    policy_values: dict[str, str] | None = None,
    policy_error: str = "",
    status_code: int = 200,
):
    response = page(
        request,
        "settings.html",
        values=_settings_values(),
        timezone=settings.timezone,
        dialog_policy_values=(
            policy_values if policy_values is not None
            else dialog_policy.form_values(all_settings())
        ),
        dialog_policy_limit=dialog_policy.MAX_INSTRUCTION_LENGTH,
        dialog_policy_error=policy_error,
    )
    response.status_code = status_code
    return response


@protected.post("/settings/ai-dialog")
def settings_ai_dialog_save(
    request: Request,
    ai_dialog_mode: str = Form("builtin"),
    ai_dialog_prompt: str = Form(""),
    ai_dialog_steps: str = Form(""),
    ai_dialog_behavior: str = Form(""),
):
    values = {
        "ai_dialog_mode": ai_dialog_mode,
        "ai_dialog_prompt": ai_dialog_prompt,
        "ai_dialog_steps": ai_dialog_steps,
        "ai_dialog_behavior": ai_dialog_behavior,
    }
    error = ""
    if ai_dialog_mode not in {"builtin", "custom"}:
        error = "Выберите встроенный или свой сценарий ИИ."
    elif any(
        len(value) > dialog_policy.MAX_INSTRUCTION_LENGTH
        for key, value in values.items() if key != "ai_dialog_mode"
    ):
        error = (
            "Каждое поле инструкций должно содержать не больше "
            f"{dialog_policy.MAX_INSTRUCTION_LENGTH} символов. Настройки не сохранены."
        )
    if error:
        return _settings_page(
            request, policy_values=values, policy_error=error, status_code=422,
        )

    defaults = {
        "ai_dialog_prompt": dialog_policy.DEFAULT_PROMPT,
        "ai_dialog_steps": dialog_policy.DEFAULT_STEPS,
        "ai_dialog_behavior": dialog_policy.DEFAULT_BEHAVIOR,
    }
    set_many({
        "ai_dialog_mode": ai_dialog_mode,
        **{key: values[key].strip() or default for key, default in defaults.items()},
    })
    return go("/settings?ok=" + quote("Сценарий ИИ сохранён") + "#ai-dialog-settings")


@protected.post("/settings/ai-dialog/reset")
def settings_ai_dialog_reset():
    set_many({
        "ai_dialog_mode": "builtin",
        "ai_dialog_prompt": dialog_policy.DEFAULT_PROMPT,
        "ai_dialog_steps": dialog_policy.DEFAULT_STEPS,
        "ai_dialog_behavior": dialog_policy.DEFAULT_BEHAVIOR,
    })
    return go("/settings?ok=" + quote("Встроенный сценарий и инструкции восстановлены") + "#ai-dialog-settings")


@protected.post("/settings")
def settings_save(
    notify_each_send: str = Form("0"),
    digest_enabled: str = Form("0"),
    autopause_on_reply: str = Form("0"),
    autosend_enabled: str = Form("0"),
    digest_time: str = Form("21:00"),
    default_daily_limit: int = Form(50),
    default_jitter_min: int = Form(30),
    default_jitter_max: int = Form(120),
    stop_words: str = Form(""),
    ai_enabled: str = Form("0"),
):
    set_many(
        {
            "notify_each_send": "1" if notify_each_send == "1" else "0",
            "digest_enabled": "1" if digest_enabled == "1" else "0",
            "autopause_on_reply": "1" if autopause_on_reply == "1" else "0",
            "autosend_enabled": "1" if autosend_enabled == "1" else "0",
            "digest_time": digest_time.strip()[:5] or "21:00",
            "default_daily_limit": str(max(1, min(1000, default_daily_limit))),
            "default_jitter_min": str(max(0, default_jitter_min)),
            "default_jitter_max": str(max(default_jitter_min, default_jitter_max)),
            "stop_words": stop_words.strip(),
            "ai_enabled": "1" if ai_enabled == "1" else "0",
        }
    )
    return go("/settings?ok=Настройки сохранены")


# --------------------------------------------------------------------------- #
# Аккаунты
# --------------------------------------------------------------------------- #
@protected.get("/accounts")
def accounts_page(request: Request):
    with SessionLocal() as db:
        accounts = db.scalars(select(Account).order_by(Account.id)).all()
        campaign_counts = dict(
            db.execute(
                select(
                    Enrollment.account_id,
                    func.count(func.distinct(Enrollment.campaign_id)),
                )
                .where(Enrollment.account_id.is_not(None))
                .group_by(Enrollment.account_id)
            ).all()
        )
        packs = {pack.id: pack for pack in db.scalars(select(ProfilePack)).all()}
    tdata_ready, tdata_error = session_import.tdata_available()
    return page(
        request,
        "accounts.html",
        accounts=accounts,
        campaign_counts=campaign_counts,
        packs=packs,
        tdata_ready=tdata_ready,
        tdata_error=tdata_error,
        cleanup_labels=cleanup_service.CLEANUP_LABELS,
        default_cleanup=settings.cleanup_flag_list,
        max_files=settings.tg_import_max_files,
        max_mb=settings.tg_import_max_mb,
    )


@protected.post("/accounts")
def account_create(
    label: str = Form(...),
    phone: str = Form(""),
    api_id: str = Form(""),
    api_hash: str = Form(""),
    proxy_url: str = Form(""),
    daily_limit: int = Form(40),
):
    normalized = normalize_phone(phone) if (phone or "").strip() else None
    if (phone or "").strip() and not normalized:
        return go("/accounts?err=" + quote("Неверный номер телефона"))
    api_id_value = int(api_id) if (api_id or "").strip().isdigit() else None
    with SessionLocal() as db:
        db.add(
            Account(
                label=(label or "").strip()[:120] or "Telegram",
                phone=normalized,
                api_id=api_id_value,
                api_hash=(api_hash or "").strip() or None,
                proxy_url=(proxy_url or "").strip() or None,
                daily_limit=max(1, min(500, daily_limit)),
                online_enabled=settings.tg_online_default,
                read_enabled=settings.tg_read_default,
                cleanup_flags=cleanup_service.normalize_flags(
                    settings.tg_cleanup_flags
                ),
            )
        )
        db.commit()
    return go("/accounts?ok=Аккаунт добавлен — откройте карточку и войдите по коду")


@protected.get("/accounts/{account_id}")
def account_detail(request: Request, account_id: int):
    with SessionLocal() as db:
        account = db.get(Account, account_id)
        if account is None:
            return go("/accounts?err=Аккаунт не найден")
        campaigns_count = db.scalar(
            select(func.count(Campaign.id)).where(Campaign.account_id == account_id)
        ) or 0
        pack = (
            db.get(ProfilePack, account.profile_pack_id)
            if account.profile_pack_id
            else None
        )
        packs = db.scalars(select(ProfilePack).order_by(ProfilePack.id.desc())).all()
    runtime = manager.runtime(account_id)
    tdata_ready, tdata_error = session_import.tdata_available()
    return page(
        request,
        "account_detail.html",
        account=account,
        runtime=runtime,
        campaigns_count=campaigns_count,
        pack=pack,
        packs=packs,
        cleanup_report=cleanup_service.parse_report(account.cleanup_report),
        cleanup_labels=cleanup_service.CLEANUP_LABELS,
        cleanup_flags=cleanup_service.flags_from_csv(account.cleanup_flags),
        cleanup_running=cleanup_service.is_running(account_id),
        tdata_ready=tdata_ready,
        tdata_error=tdata_error,
    )


@protected.post("/accounts/{account_id}/credentials")
def account_credentials(
    account_id: int,
    phone: str = Form(""),
    api_id: str = Form(""),
    api_hash: str = Form(""),
    daily_limit: int = Form(40),
):
    normalized = normalize_phone(phone) if (phone or "").strip() else None
    if (phone or "").strip() and not normalized:
        return go(f"/accounts/{account_id}?err=" + quote("Неверный номер телефона"))
    with SessionLocal() as db:
        account = db.get(Account, account_id)
        if account is None:
            return go("/accounts?err=Аккаунт не найден")
        account.phone = normalized
        account.api_id = int(api_id) if (api_id or "").strip().isdigit() else None
        account.api_hash = (api_hash or "").strip() or None
        account.daily_limit = max(1, min(500, daily_limit))
        db.commit()
    return go(f"/accounts/{account_id}?ok=Данные сохранены")


@protected.post("/accounts/{account_id}/request-code")
async def account_request_code(account_id: int):
    try:
        result = await manager.request_code(account_id)
    except Exception as exc:  # noqa: BLE001
        return go(f"/accounts/{account_id}?err={quote(str(exc))}")
    if result == "already":
        return go(f"/accounts/{account_id}?ok=Аккаунт уже авторизован")
    return go(f"/accounts/{account_id}?ok=Код отправлен в Telegram — введите его ниже")


@protected.post("/accounts/{account_id}/code")
async def account_submit_code(account_id: int, code: str = Form("")):
    if not (code or "").strip():
        return go(f"/accounts/{account_id}?err=" + quote("Введите код из Telegram"))
    try:
        result = await manager.submit_code(account_id, code)
    except Exception as exc:  # noqa: BLE001
        return go(f"/accounts/{account_id}?err={quote(str(exc))}")
    if result == "password":
        return go(
            f"/accounts/{account_id}?ok=Код принят. Введите пароль двухфакторной защиты"
        )
    return go(f"/accounts/{account_id}?ok=Аккаунт подключён к Telegram")


@protected.post("/accounts/{account_id}/password")
async def account_submit_password(account_id: int, password: str = Form("")):
    try:
        await manager.submit_password(account_id, password)
    except Exception as exc:  # noqa: BLE001
        return go(f"/accounts/{account_id}?err={quote(str(exc))}")
    return go(f"/accounts/{account_id}?ok=Аккаунт подключён к Telegram")


@protected.post("/accounts/{account_id}/connect")
async def account_connect(account_id: int):
    try:
        runtime = await manager.start(account_id)
    except Exception as exc:  # noqa: BLE001
        return go(f"/accounts/{account_id}?err={quote(str(exc))}")
    if not runtime.connected:
        return go(
            f"/accounts/{account_id}?err="
            + quote("Сохранённой сессии нет — получите код и войдите в Telegram")
        )
    return go(f"/accounts/{account_id}?ok=Аккаунт подключён")


@protected.post("/accounts/{account_id}/disconnect")
async def account_disconnect(account_id: int):
    await manager.stop(account_id)
    return go(f"/accounts/{account_id}?ok=Аккаунт отключён")


@protected.post("/accounts/{account_id}/logout")
async def account_logout(account_id: int):
    await manager.stop(account_id, logout=True)
    return go(f"/accounts/{account_id}?ok=Сессия Telegram отвязана")


@protected.post("/accounts/{account_id}/proxy")
async def account_proxy(account_id: int, proxy_url: str = Form("")):
    value = (proxy_url or "").strip() or None
    with SessionLocal() as db:
        account = db.get(Account, account_id)
        if account is None:
            return go("/accounts?err=Аккаунт не найден")
        account.proxy_url = value
        db.commit()
    # Новый прокси — снова даём ему шанс, даже если аккаунт сейчас офлайн.
    manager.reset_proxy_fallback(account_id)
    runtime = manager.runtime(account_id)
    if runtime.client is not None or runtime.connected:
        await manager.stop(account_id)
        try:
            await manager.start(account_id)
        except Exception:  # noqa: BLE001
            pass
    if value:
        ok, message = await check_proxy_url(value)
        return go(f"/accounts/{account_id}?{'ok' if ok else 'err'}={quote(message)}")
    return go(f"/accounts/{account_id}?ok=Прокси отключён")


@protected.post("/accounts/{account_id}/proxy-check")
async def account_proxy_check(account_id: int):
    with SessionLocal() as db:
        account = db.get(Account, account_id)
        if account is None:
            return go("/accounts?err=Аккаунт не найден")
        proxy_url = account.proxy_url or ""
    ok, message = await check_proxy_url(proxy_url)
    return go(f"/accounts/{account_id}?{'ok' if ok else 'err'}={quote(message)}")


# --------------------------------------------------------------------------- #
# Поведение, очистка, импорт сессий
# --------------------------------------------------------------------------- #
def _parse_api_id(value: str | None) -> int | None:
    text = (value or "").strip()
    return int(text) if text.isdigit() else None


def _new_import_account(
    label: str,
    *,
    session_format: str,
    api_id: int | None,
    api_hash: str | None,
    proxy_url: str | None,
    daily_limit: int,
    online: bool,
    read: bool,
) -> int:
    with SessionLocal() as db:
        account = Account(
            label=(label or "Telegram").strip()[:120] or "Telegram",
            api_id=api_id,
            api_hash=(api_hash or "").strip() or None,
            proxy_url=(proxy_url or "").strip() or None,
            daily_limit=max(1, min(500, daily_limit)),
            online_enabled=online,
            read_enabled=read,
            cleanup_flags=cleanup_service.normalize_flags(settings.tg_cleanup_flags),
            session_format=session_format,
            imported_at=utcnow(),
        )
        db.add(account)
        db.commit()
        db.refresh(account)
        return account.id


def _mark_import_error(account_id: int, message: str) -> None:
    with SessionLocal() as db:
        account = db.get(Account, account_id)
        if account is None:
            return
        account.status = "error"
        account.last_error = message[:2000]
        db.commit()


async def _activate_imported(account_id: int) -> tuple[bool, str]:
    try:
        runtime = await manager.start(account_id)
    except Exception as exc:  # noqa: BLE001
        message = f"{type(exc).__name__}: {exc}"
        _mark_import_error(account_id, message)
        return False, message
    if not runtime.connected:
        return False, "сессия не авторизована"
    return True, runtime.me_phone or "подключён"


@protected.post("/accounts/{account_id}/behavior")
async def account_behavior(
    account_id: int,
    online: str = Form("0"),
    read: str = Form("0"),
):
    try:
        await manager.set_behavior(
            account_id, online=online == "1", read=read == "1"
        )
    except Exception as exc:  # noqa: BLE001
        return go(f"/accounts/{account_id}?err={quote(str(exc))}")
    return go(f"/accounts/{account_id}?ok=Поведение сохранено")


@protected.post("/accounts/{account_id}/cleanup")
async def account_cleanup(account_id: int, flags: list[str] = Form([])):
    chosen = [flag for flag in flags if flag in cleanup_service.CLEANUP_LABELS]
    if not chosen:
        return go(f"/accounts/{account_id}?err=" + quote("Выберите хотя бы одну категорию"))
    with SessionLocal() as db:
        account = db.get(Account, account_id)
        if account is None:
            return go("/accounts?err=Аккаунт не найден")
        account.cleanup_flags = cleanup_service.flags_to_csv(chosen)
        db.commit()
    if not manager.is_connected(account_id):
        return go(
            f"/accounts/{account_id}?err="
            + quote("Сначала подключите аккаунт к Telegram")
        )
    if not cleanup_service.start_cleanup(account_id, chosen):
        return go(f"/accounts/{account_id}?err=" + quote("Очистка уже выполняется"))
    return go(
        f"/accounts/{account_id}?ok=Очистка запущена — отчёт обновится автоматически"
    )


@protected.post("/accounts/{account_id}/cleanup-stop")
async def account_cleanup_stop(account_id: int):
    stopped = cleanup_service.stop_cleanup(account_id)
    message = "Очистка остановлена" if stopped else "Очистка не выполняется"
    return go(f"/accounts/{account_id}?ok={quote(message)}")


@protected.get("/api/accounts/{account_id}/cleanup")
def api_account_cleanup(account_id: int):
    with SessionLocal() as db:
        account = db.get(Account, account_id)
        if account is None:
            raise HTTPException(status_code=404, detail="not found")
        status = account.cleanup_status
        report = cleanup_service.parse_report(account.cleanup_report)
    return {
        "status": status,
        "report": report,
        "running": cleanup_service.is_running(account_id),
    }


@protected.post("/accounts/import-sessions")
async def accounts_import_sessions(
    files: list[UploadFile] = File(...),
    api_id: str = Form(""),
    api_hash: str = Form(""),
    proxy_url: str = Form(""),
    daily_limit: int = Form(40),
    online: str = Form("1"),
    read: str = Form("1"),
):
    limit = max(1, settings.tg_import_max_files)
    if len(files) > limit:
        return go("/accounts?err=" + quote(f"За один раз можно загрузить до {limit} файлов"))
    raw_api_id = _parse_api_id(api_id)
    raw_api_hash = (api_hash or "").strip() or None
    imported: list[str] = []
    failed: list[str] = []
    total = 0
    max_bytes = max(1, settings.tg_import_max_mb) * 1024 * 1024
    for upload in files:
        filename = upload.filename or "session.session"
        if not filename.lower().endswith(".session"):
            failed.append(f"{filename}: нужен файл .session")
            continue
        raw = await upload.read()
        total += len(raw)
        if total > max_bytes:
            failed.append(f"{filename}: превышен общий лимит {settings.tg_import_max_mb} МБ")
            break
        label = Path(filename).stem[:120] or "session"
        account_id = _new_import_account(
            label,
            session_format="session",
            api_id=raw_api_id,
            api_hash=raw_api_hash,
            proxy_url=proxy_url,
            daily_limit=daily_limit,
            online=online == "1",
            read=read == "1",
        )
        try:
            session_import.import_session_bytes(account_id, raw)
        except Exception as exc:  # noqa: BLE001
            _mark_import_error(account_id, str(exc))
            failed.append(f"{filename}: {exc}")
            continue
        ok, message = await _activate_imported(account_id)
        (imported if ok else failed).append(
            f"{label}" + (f" ({message})" if ok else f": {message}")
        )
    log_event(
        "import",
        f"Импорт сессий: успешно {len(imported)}, ошибок {len(failed)}",
    )
    if failed and not imported:
        return go("/accounts?err=" + quote("; ".join(failed[:4])))
    text = f"Импортировано сессий: {len(imported)}"
    if failed:
        text += f", ошибок: {len(failed)} ({'; '.join(failed[:3])})"
    return go("/accounts?ok=" + quote(text))


@protected.post("/accounts/import-tdata")
async def accounts_import_tdata(
    file: UploadFile = File(...),
    passcode: str = Form(""),
    api_id: str = Form(""),
    api_hash: str = Form(""),
    proxy_url: str = Form(""),
    daily_limit: int = Form(40),
    online: str = Form("1"),
    read: str = Form("1"),
):
    ready, error = session_import.tdata_available()
    if not ready:
        return go("/accounts?err=" + quote(error))
    raw = await file.read()
    max_bytes = max(1, settings.tg_import_max_mb) * 1024 * 1024
    if len(raw) > max_bytes:
        return go(
            "/accounts?err=" + quote(f"Архив больше {settings.tg_import_max_mb} МБ")
        )
    workdir = settings.imports_path / f"tdata_{uuid.uuid4().hex}"
    imported: list[str] = []
    failed: list[str] = []
    try:
        try:
            session_import.safe_extract_zip(raw, workdir, max_bytes)
        except Exception as exc:  # noqa: BLE001
            return go("/accounts?err=" + quote(f"Не удалось распаковать архив: {exc}"))
        roots = session_import.find_tdata_dirs(workdir)
        if not roots:
            return go(
                "/accounts?err="
                + quote("В архиве не найден tdata (файл key_data)")
            )
        roots = roots[: max(1, settings.tg_import_max_files)]
        raw_api_id = _parse_api_id(api_id)
        raw_api_hash = (api_hash or "").strip() or None
        for index, root in enumerate(roots, start=1):
            label = root.name if root != workdir else f"tdata-{index}"
            account_id = _new_import_account(
                label,
                session_format="tdata",
                api_id=raw_api_id,
                api_hash=raw_api_hash,
                proxy_url=proxy_url,
                daily_limit=daily_limit,
                online=online == "1",
                read=read == "1",
            )
            try:
                data = await session_import.convert_tdata(
                    account_id,
                    root,
                    passcode=passcode,
                    api_id=raw_api_id,
                    api_hash=raw_api_hash,
                )
            except Exception as exc:  # noqa: BLE001
                with SessionLocal() as db:
                    account = db.get(Account, account_id)
                    if account is not None:
                        db.delete(account)
                        db.commit()
                failed.append(f"{label}: {exc}")
                continue
            with SessionLocal() as db:
                account = db.get(Account, account_id)
                if account is not None:
                    phone = normalize_phone(data.get("phone") or "")
                    if phone:
                        account.phone = phone
                    account.api_id = data.get("api_id")
                    account.api_hash = data.get("api_hash")
                    if data.get("username"):
                        account.label = f"{label} · @{data['username']}"[:120]
                    db.commit()
            ok, message = await _activate_imported(account_id)
            (imported if ok else failed).append(
                f"{label}" + (f" ({message})" if ok else f": {message}")
            )
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    if failed and not imported:
        return go("/accounts?err=" + quote("; ".join(failed[:4])))
    text = f"Импортировано TData: {len(imported)}"
    if failed:
        text += f", ошибок: {len(failed)} ({'; '.join(failed[:3])})"
    return go("/accounts?ok=" + quote(text))


@protected.post("/accounts/{account_id}/session-upload")
async def account_session_upload(
    account_id: int,
    file: UploadFile = File(...),
    mode: str = Form("session"),
    passcode: str = Form(""),
):
    with SessionLocal() as db:
        account = db.get(Account, account_id)
        if account is None:
            return go("/accounts?err=Аккаунт не найден")
        api_id = account.api_id
        api_hash = account.api_hash
    raw = await file.read()
    if not raw:
        return go(f"/accounts/{account_id}?err=" + quote("Файл пустой"))
    await manager.stop(account_id)
    try:
        if mode == "tdata":
            workdir = settings.imports_path / f"tdata_{uuid.uuid4().hex}"
            try:
                session_import.safe_extract_zip(
                    raw, workdir, max(1, settings.tg_import_max_mb) * 1024 * 1024
                )
                roots = session_import.find_tdata_dirs(workdir)
                if not roots:
                    raise ValueError("В архиве не найден tdata (key_data)")
                data = await session_import.convert_tdata(
                    account_id, roots[0], passcode=passcode
                )
            finally:
                shutil.rmtree(workdir, ignore_errors=True)
            with SessionLocal() as db:
                account = db.get(Account, account_id)
                if account is not None:
                    phone = normalize_phone(data.get("phone") or "")
                    if phone:
                        account.phone = phone
                    account.api_id = data.get("api_id") or api_id
                    account.api_hash = data.get("api_hash") or api_hash
                    account.session_format = "tdata"
                    account.imported_at = utcnow()
                    db.commit()
        else:
            session_import.import_session_bytes(account_id, raw)
            with SessionLocal() as db:
                account = db.get(Account, account_id)
                if account is not None:
                    account.session_format = "session"
                    account.imported_at = utcnow()
                    db.commit()
    except Exception as exc:  # noqa: BLE001
        return go(f"/accounts/{account_id}?err={quote(str(exc))}")
    ok, message = await _activate_imported(account_id)
    if not ok:
        return go(f"/accounts/{account_id}?err={quote('Сессия загружена, но вход не удался: ' + message)}")
    return go(f"/accounts/{account_id}?ok=" + quote("Сессия загружена и подключена"))


def _account_delete_blocker(db, account_id: int) -> str | None:
    references = (
        (Campaign, Campaign.account_id == account_id, "рассылки"),
        (Enrollment, Enrollment.account_id == account_id, "очередь рассылок"),
        (GroupOutreach, GroupOutreach.account_id == account_id, "автосендер"),
        (ParseJob, ParseJob.account_id == account_id, "задания парсера"),
        (DialogState, DialogState.account_id == account_id, "диалоги лидов"),
        (ProfilePack, ProfilePack.account_id == account_id, "паки профилей"),
        (
            ParsedChat,
            or_(ParsedChat.account_id == account_id, ParsedChat.joined_by == account_id),
            "найденные чаты",
        ),
        (OutboundMessage, OutboundMessage.account_id == account_id, "история сообщений лидов"),
        (Reply, Reply.account_id == account_id, "ответы лидов"),
        (GroupSendLog, GroupSendLog.account_id == account_id, "журнал автосендера"),
    )
    for model, condition, label in references:
        if db.scalar(select(model.id).where(condition).limit(1)) is not None:
            return f"Аккаунт используется: {label}. Сначала удалите связанные записи."

    # The selected pool can still contain an account which has not yet been
    # assigned to an individual message. Do not let a reused SQLite ID take it.
    for raw in db.scalars(
        select(Enrollment.account_ids_json).where(Enrollment.account_ids_json.is_not(None))
    ):
        if not raw.strip():
            continue
        try:
            values = json.loads(raw)
            if not isinstance(values, list):
                raise ValueError("expected account list")
            ids = {int(value) for value in values}
        except (TypeError, ValueError):
            return "Исправьте некорректный список аккаунтов в очереди перед удалением аккаунта."
        if account_id in ids:
            return "Аккаунт выбран в очереди рассылок. Сначала удалите связанную рассылку."
    return None


@protected.post("/accounts/{account_id}/delete")
async def account_delete(account_id: int):
    with SessionLocal() as db:
        account = db.get(Account, account_id)
        if account is None:
            return go("/accounts")
        blocker = _account_delete_blocker(db, account_id)
        if blocker:
            return _back_with_err("/accounts", blocker)
        db.delete(account)
        db.commit()
    await manager.stop(account_id, logout=True, remove_session=True)
    return go("/accounts?ok=Аккаунт удалён")


@protected.get("/api/accounts/{account_id}/status")
def api_account_status(account_id: int):
    runtime = manager.runtime(account_id)
    with SessionLocal() as db:
        account = db.get(Account, account_id)
        return {
            "status": runtime.status,
            "db_status": account.status if account else None,
            "phone": account.phone if account else None,
            "username": runtime.me_username,
            "code_needed": runtime.status == ACCOUNT_CODE,
            "password_needed": runtime.status == ACCOUNT_PASSWORD,
            "error": runtime.error or (account.last_error if account else None),
        }


# --------------------------------------------------------------------------- #
# Паки-личности
# --------------------------------------------------------------------------- #
async def _save_uploaded_photos(
    pack_id: int, uploads: list[UploadFile] | None, kind: str = "profile"
) -> tuple[int, list[str]]:
    saved = 0
    errors: list[str] = []
    kind = "story" if (kind or "").strip().lower() == "story" else "profile"
    if not uploads:
        return saved, errors
    with SessionLocal() as db:
        existing = db.scalar(
            select(func.count(ProfilePhoto.id)).where(
                ProfilePhoto.pack_id == pack_id,
                ProfilePhoto.kind == kind,
            )
        ) or 0
        position = int(existing)
        has_main = bool(
            db.scalar(
                select(func.count(ProfilePhoto.id)).where(
                    ProfilePhoto.pack_id == pack_id,
                    ProfilePhoto.kind == kind,
                    ProfilePhoto.is_main.is_(True),
                )
            )
        )
        for upload in uploads:
            filename = upload.filename or ""
            raw = await upload.read()
            if not raw:
                errors.append(f"{filename or 'файл'}: пустой файл")
                continue
            if position >= max(1, settings.tg_profile_photo_max):
                errors.append(f"{filename}: лимит фото на пак")
                break
            try:
                # Имя может быть пустым при камере/перетаскивании — тип
                # определяем по содержимому файла.
                name = profiles.save_photo(pack_id, filename or "upload", raw)
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{filename or 'файл'}: {exc}")
                continue
            db.add(
                ProfilePhoto(
                    pack_id=pack_id,
                    filename=name,
                    kind=kind,
                    position=position,
                    is_main=not has_main,
                )
            )
            has_main = True
            position += 1
            saved += 1
        db.commit()
    return saved, errors


@protected.get("/profiles")
def profiles_page(request: Request):
    with SessionLocal() as db:
        packs = db.scalars(select(ProfilePack).order_by(ProfilePack.id.desc())).all()
        accounts = db.scalars(select(Account).order_by(Account.id)).all()
        account_map = {account.id: account for account in accounts}
    return page(
        request,
        "profiles.html",
        packs=packs,
        accounts=accounts,
        account_map=account_map,
        photo_limit=settings.tg_profile_photo_max,
        languages=profile_ai.PROFILE_LANGUAGES,
    )


@protected.post("/profiles")
async def profile_create(
    title: str = Form(""),
    first_name: str = Form(""),
    last_name: str = Form(""),
    bio: str = Form(""),
    username: str = Form(""),
    story_caption: str = Form(""),
    language: str = Form("en"),
    photos: list[UploadFile] = File(default=[]),
    story_photos: list[UploadFile] = File(default=[]),
):
    name = (title or "").strip() or " ".join(
        part for part in [first_name.strip(), last_name.strip()] if part
    )
    with SessionLocal() as db:
        pack = ProfilePack(
            title=(name or "Без названия")[:160],
            first_name=(first_name or "").strip()[:80] or None,
            last_name=(last_name or "").strip()[:80] or None,
            bio=(bio or "").strip()[:300] or None,
            username=(username or "").strip().lstrip("@")[:64] or None,
            story_caption=(story_caption or "").strip()[:300] or None,
            language=profile_ai.normalize_language(language),
        )
        db.add(pack)
        db.commit()
        db.refresh(pack)
        pack_id = pack.id
    saved, errors = await _save_uploaded_photos(pack_id, photos, "profile")
    saved_story, story_errors = await _save_uploaded_photos(
        pack_id, story_photos, "story"
    )
    message = f"Пак создан, фото профиля: {saved}, фото историй: {saved_story}"
    errors = errors + story_errors
    if errors:
        message += f"; ошибки: {'; '.join(errors[:3])}"
    return go(f"/profiles/{pack_id}?ok={quote(message)}")


@protected.get("/profiles/{pack_id}")
def profile_detail(request: Request, pack_id: int):
    with SessionLocal() as db:
        pack = db.get(ProfilePack, pack_id)
        if pack is None:
            return go("/profiles?err=Пак не найден")
        accounts = db.scalars(select(Account).order_by(Account.id)).all()
        linked = db.get(Account, pack.account_id) if pack.account_id else None
    return page(
        request,
        "profile_detail.html",
        pack=pack,
        accounts=accounts,
        linked=linked,
        photo_limit=settings.tg_profile_photo_max,
        languages=profile_ai.PROFILE_LANGUAGES,
    )


@protected.post("/profiles/{pack_id}/update")
def profile_update(
    pack_id: int,
    title: str = Form(""),
    first_name: str = Form(""),
    last_name: str = Form(""),
    bio: str = Form(""),
    username: str = Form(""),
    story_caption: str = Form(""),
    language: str = Form("en"),
):
    with SessionLocal() as db:
        pack = db.get(ProfilePack, pack_id)
        if pack is None:
            return go("/profiles?err=Пак не найден")
        pack.title = (title or "").strip()[:160] or pack.title
        pack.first_name = (first_name or "").strip()[:80] or None
        pack.last_name = (last_name or "").strip()[:80] or None
        pack.bio = (bio or "").strip()[:300] or None
        pack.username = (username or "").strip().lstrip("@")[:64] or None
        pack.story_caption = (story_caption or "").strip()[:300] or None
        pack.language = profile_ai.normalize_language(language)
        db.commit()
    return go(f"/profiles/{pack_id}?ok=Данные пака сохранены")


@protected.post("/profiles/{pack_id}/photos")
async def profile_photos_upload(
    pack_id: int,
    photos: list[UploadFile] = File(default=[]),
    photo: UploadFile | None = File(None),
    files: list[UploadFile] = File(default=[]),
    kind: str = Form("profile"),
):
    with SessionLocal() as db:
        pack = db.get(ProfilePack, pack_id)
        if pack is None:
            return go("/profiles?err=Пак не найден")
    uploads = list(photos or []) + ([photo] if photo is not None else []) + list(files or [])
    saved, errors = await _save_uploaded_photos(pack_id, uploads, kind)
    label = "для историй" if (kind or "").lower() == "story" else "профиля"
    if saved:
        message = f"Добавлено фото {label}: {saved}"
    elif errors:
        message = "Фото не добавлены"
    else:
        message = "Файлы не выбраны — выберите фото и нажмите «Загрузить»"
    if errors:
        message += f"; {', '.join(errors[:3])}"
    return go(f"/profiles/{pack_id}?ok={quote(message)}")


@protected.post("/profiles/{pack_id}/photos/{photo_id}/delete")
def profile_photo_delete(pack_id: int, photo_id: int):
    with SessionLocal() as db:
        photo = db.get(ProfilePhoto, photo_id)
        if photo is None or photo.pack_id != pack_id:
            return go(f"/profiles/{pack_id}?err=Фото не найдено")
        filename = photo.filename
        was_main = photo.is_main
        kind = photo.kind or "profile"
        db.delete(photo)
        db.flush()
        if was_main:
            first = db.scalar(
                select(ProfilePhoto)
                .where(
                    ProfilePhoto.pack_id == pack_id,
                    ProfilePhoto.kind == kind,
                )
                .order_by(ProfilePhoto.position)
            )
            if first is not None:
                first.is_main = True
        db.commit()
    profiles.delete_photo_file(filename)
    return go(f"/profiles/{pack_id}?ok=Фото удалено")


@protected.post("/profiles/{pack_id}/photos/{photo_id}/main")
def profile_photo_main(pack_id: int, photo_id: int):
    with SessionLocal() as db:
        photos = db.scalars(
            select(ProfilePhoto).where(ProfilePhoto.pack_id == pack_id)
        ).all()
        target = next((photo for photo in photos if photo.id == photo_id), None)
        if target is None:
            return go(f"/profiles/{pack_id}?err=Фото не найдено")
        kind = target.kind or "profile"
        for photo in photos:
            if (photo.kind or "profile") == kind:
                photo.is_main = photo.id == photo_id
        db.commit()
    return go(f"/profiles/{pack_id}?ok=Главное фото обновлено")


@protected.post("/profiles/{pack_id}/ai-generate")
async def profile_ai_generate(pack_id: int):
    with SessionLocal() as db:
        pack = db.get(ProfilePack, pack_id)
        if pack is None:
            return go("/profiles?err=Пак не найден")
        photo_count = len(pack.profile_photos)

        async def check_username(username: str) -> bool | None:
            return await profiles.username_available(username)

        result = await profile_ai.generate_fields(
            pack,
            photo_count,
            username_checker=check_username,
        )
        if not result.get("ok"):
            return go(f"/profiles/{pack_id}?err={quote(str(result.get('error')))}")
        fields = result.get("fields") or {}
        if fields.get("first_name") and not pack.first_name:
            pack.first_name = fields["first_name"]
        if fields.get("last_name") and not pack.last_name:
            pack.last_name = fields["last_name"]
        if fields.get("username"):
            pack.username = fields["username"]
        if fields.get("bio"):
            pack.bio = fields["bio"]
        if fields.get("story_caption"):
            pack.story_caption = fields["story_caption"]
        if not pack.title or pack.title == "Без названия":
            made = " ".join(
                part for part in [pack.first_name, pack.last_name] if part
            ).strip()
            if made:
                pack.title = made[:160]
        db.commit()
    message = "ИИ заполнил имя, username, описание и подпись к истории"
    checked = result.get("username_checked")
    if checked is True:
        message += " · username свободен"
    elif checked is None:
        message += " · username не проверен: нет подключённого аккаунта или ошибка проверки"
    return go(f"/profiles/{pack_id}?ok=" + quote(message))


@protected.post("/profiles/{pack_id}/ai-check")
async def profile_ai_check(pack_id: int):
    with SessionLocal() as db:
        pack = db.get(ProfilePack, pack_id)
        if pack is None:
            return go("/profiles?err=Пак не найден")
        paths = profiles.ordered_paths(pack, "profile")
        photo_count = len(pack.profile_photos)
        result = await profile_ai.check_harmony(pack, paths, photo_count)
        if not result.get("ok"):
            return go(f"/profiles/{pack_id}?err={quote(str(result.get('error')))}")
        pack.ai_score = result.get("score")
        pack.ai_verdict = result.get("verdict")
        pack.ai_issues = result.get("issues")
        pack.ai_checked_at = utcnow()
        db.commit()
        score = result.get("score")
    return go(f"/profiles/{pack_id}?ok={quote(f'Оценка гармонии: {score}/100')}")


@protected.post("/profiles/{pack_id}/apply")
async def profile_apply(
    pack_id: int,
    account_id: int = Form(...),
    post_story: str = Form("0"),
):
    with SessionLocal() as db:
        pack = db.get(ProfilePack, pack_id)
        if pack is None:
            return go("/profiles?err=Пак не найден")
        account = db.get(Account, account_id)
        if account is None:
            return go(f"/profiles/{pack_id}?err=Аккаунт не найден")
        if not pack.profile_photos:
            return go(
                f"/profiles/{pack_id}?err="
                + quote("Добавьте хотя бы одно фото профиля")
            )
        if pack.account_id and pack.account_id != account_id:
            old = db.get(Account, pack.account_id)
            if old is not None:
                old.profile_pack_id = None
        try:
            report = await profiles.apply_pack(
                account_id, pack, post_story=post_story == "1"
            )
        except Exception as exc:  # noqa: BLE001
            return go(f"/profiles/{pack_id}?err={quote(str(exc))}")
        pack.account_id = account_id
        pack.applied_at = utcnow()
        account.profile_pack_id = pack.id
        account.profile_applied_at = utcnow()
        db.commit()
    parts = [f"имя и описание — ок"] if report.get("profile") else []
    if report.get("username"):
        parts.append(f"username @{report['username']}")
    if report.get("username_error"):
        parts.append(f"username: {report['username_error']}")
    parts.append(f"фото: {report.get('photos', 0)}")
    if report.get("story") is True:
        parts.append("история опубликована")
    elif report.get("story_error"):
        parts.append(f"история: ошибка")
    if report.get("photo_errors"):
        parts.append(f"ошибок фото: {len(report['photo_errors'])}")
    return go(f"/profiles/{pack_id}?ok={quote('Профиль применён · ' + ', '.join(parts))}")


@protected.post("/profiles/{pack_id}/delete")
def profile_delete(pack_id: int):
    with SessionLocal() as db:
        pack = db.get(ProfilePack, pack_id)
        if pack is None:
            return go("/profiles?err=Пак не найден")
        linked = db.scalar(
            select(Account).where(Account.profile_pack_id == pack_id)
        )
        if linked is not None:
            linked.profile_pack_id = None
            linked.profile_applied_at = None
        db.delete(pack)
        db.commit()
    profiles.delete_pack_files(pack_id)
    return go("/profiles?ok=Пак удалён")


@protected.get("/media/profiles/{filename}")
def profile_media(filename: str):
    path = profiles.photo_path(filename)
    if path is None:
        raise HTTPException(status_code=404, detail="not found")
    return FileResponse(path)


# --------------------------------------------------------------------------- #
# Импорт
# --------------------------------------------------------------------------- #
@protected.get("/import")
def import_page(request: Request):
    return _import_form(request)


def _import_form(request: Request, **context):
    with SessionLocal() as db:
        accounts = list(db.scalars(select(Account).order_by(Account.id)).all())
    return page(request, "import.html", accounts=accounts,
                connected_ids=set(manager.connected_account_ids()),
                recent_imports=list(importer.jobs.values())[-5:][::-1], **context)


def _import_account(account_id: str) -> int:
    if not account_id.isdigit():
        raise ValueError("Выберите подключённый аккаунт для проверки групп")
    value = int(account_id)
    with SessionLocal() as db:
        if db.get(Account, value) is None:
            raise ValueError("Аккаунт не найден")
    if not manager.is_connected(value):
        raise ValueError("Подключите выбранный Telegram-аккаунт")
    return value


@protected.post("/import")
async def import_submit(
    request: Request,
    file: UploadFile = File(...),
    account_id: str = Form(""),
):
    filename = file.filename or "groups.csv"
    try:
        selected = _import_account(account_id)
        raw = await file.read(10 * 1024 * 1024 + 1)
        if not raw:
            raise ValueError("Файл пустой")
        if len(raw) > 10 * 1024 * 1024:
            raise ValueError("Файл больше 10 МБ")
        try:
            rows = await asyncio.to_thread(lambda: importer.parse_rows(importer.read_table(filename, raw)))
        except Exception as exc:
            raise ValueError(f"Не удалось прочитать файл: {exc}") from exc
        if not rows:
            raise ValueError("Файл не содержит групп")
        job = importer.start_import(rows, selected, filename)
        return go(f"/import/jobs/{job.id}")
    except ValueError as exc:
        return _import_form(request, error=str(exc), selected_account_id=account_id)
    finally:
        await file.close()


@protected.post("/import/manual")
async def import_manual(
    request: Request,
    groups: str = Form(""),
    account_id: str = Form(""),
):
    try:
        selected = _import_account(account_id)
        text = groups.strip()
        if not text:
            raise ValueError("Вставьте хотя бы одну ссылку на группу")
        if len(text) > 500_000:
            raise ValueError("Слишком большой список — разбейте на части")
        rows = importer.parse_text(text)
        if not rows:
            raise ValueError("Список не содержит групп")
        job = importer.start_import(rows, selected, "Ручной ввод")
        return go(f"/import/jobs/{job.id}")
    except ValueError as exc:
        return _import_form(request, error=str(exc), groups=groups,
                            selected_account_id=account_id)


@protected.get("/import/jobs/{job_id}")
def import_job_page(request: Request, job_id: str):
    job = importer.jobs.get(job_id)
    if job is None:
        return go("/import?err=" + quote("Отчёт импорта недоступен после перезапуска; добавленные группы находятся в парсере"))
    if job.status == "running":
        return page(request, "import_progress.html", job=job)
    return page(request, "import_result.html", result=job.result,
                filename=job.label, shown=job.result.rows[:100], import_job=job)


@protected.post("/import/jobs/{job_id}/stop")
async def import_job_stop(job_id: str):
    job = importer.jobs.get(job_id)
    if job and job.task and not job.task.done():
        job.task.cancel()
        await asyncio.gather(job.task, return_exceptions=True)
    return go(f"/import/jobs/{job_id}")


# --------------------------------------------------------------------------- #
# Лиды
# --------------------------------------------------------------------------- #
@protected.get("/leads")
def leads_page(
    request: Request,
    q: str = "",
    status: str = "all",
    page_number: int = 1,
):
    page_number = max(1, page_number)
    with SessionLocal() as db:
        stmt = select(Lead)
        q = (q or "").strip()
        if q:
            digits = "".join(ch for ch in q if ch.isdigit())
            conditions = [Lead.name.ilike(f"%{q}%")]
            if digits:
                conditions.append(Lead.phone.contains(digits))
            stmt = stmt.where(or_(*conditions))
        sent_lead_ids = (
            select(OutboundMessage.lead_id)
            .join(Lead, Lead.id == OutboundMessage.lead_id)
            .where(
                OutboundMessage.status == "sent",
                OutboundMessage.lead_id.is_not(None),
                # Только сообщения, отправленные уже после создания лида.
                # Иначе «осиротевшая» строка от удалённого лида с тем же id
                # помечала бы новый номер как отработанный.
                OutboundMessage.created_at >= Lead.created_at,
            )
        )
        if status == "worked":
            stmt = stmt.where(Lead.id.in_(sent_lead_ids))
        elif status and status != "all":
            stmt = stmt.where(Lead.status == status)

        total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
        leads = db.scalars(
            stmt.order_by(Lead.id.desc())
            .offset((page_number - 1) * PER_PAGE)
            .limit(PER_PAGE)
        ).all()
        counts = dict(
            db.execute(select(Lead.status, func.count(Lead.id)).group_by(Lead.status)).all()
        )
        counts["worked"] = (
            db.scalar(
                select(func.count(func.distinct(OutboundMessage.lead_id)))
                .join(Lead, Lead.id == OutboundMessage.lead_id)
                .where(
                    OutboundMessage.status == "sent",
                    OutboundMessage.lead_id.is_not(None),
                    OutboundMessage.created_at >= Lead.created_at,
                )
            )
            or 0
        )
        page_ids = [lead.id for lead in leads]
        worked_ids = (
            set(
                db.scalars(
                    select(OutboundMessage.lead_id)
                    .join(Lead, Lead.id == OutboundMessage.lead_id)
                    .where(
                        OutboundMessage.lead_id.in_(page_ids),
                        OutboundMessage.status == "sent",
                        OutboundMessage.created_at >= Lead.created_at,
                    )
                    .distinct()
                ).all()
            )
            if page_ids
            else set()
        )
        accounts = db.scalars(
            select(Account).order_by(Account.id)
        ).all()
    pages = max(1, (total + PER_PAGE - 1) // PER_PAGE)
    return page(
        request,
        "leads.html",
        leads=leads,
        total=total,
        counts=counts,
        worked_ids=worked_ids,
        accounts=accounts,
        q=q,
        status_filter=status,
        page_number=page_number,
        pages=pages,
    )


@protected.post("/leads/{lead_id}/delete")
def lead_delete(lead_id: int):
    with SessionLocal() as db:
        lead = db.get(Lead, lead_id)
        if lead is not None:
            # Чистим связанные записи, чтобы после удаления не оставались
            # «сироты». SQLite может переиспользовать id, и тогда старые
            # сообщения приклеились бы к новому лиду как «отработано».
            db.query(OutboundMessage).filter(
                OutboundMessage.lead_id == lead_id
            ).delete(synchronize_session=False)
            db.query(Reply).filter(Reply.lead_id == lead_id).delete(
                synchronize_session=False
            )
            db.query(Enrollment).filter(Enrollment.lead_id == lead_id).delete(
                synchronize_session=False
            )
            db.query(DialogState).filter(DialogState.lead_id == lead_id).delete(
                synchronize_session=False
            )
            db.delete(lead)
            db.commit()
    return go("/leads?ok=Лид удалён")


@protected.post("/leads/delete-failed")
def leads_delete_failed():
    """Массово убрать лиды, до которых Telegram не дошёл."""
    with SessionLocal() as db:
        target = select(Lead.id).where(Lead.status == LEAD_FAILED)
        count = (
            db.scalar(select(func.count(Lead.id)).where(Lead.status == LEAD_FAILED))
            or 0
        )
        if not count:
            return go("/leads?ok=Нет лидов со статусом «не дошло»")
        db.query(OutboundMessage).filter(OutboundMessage.lead_id.in_(target)).delete(
            synchronize_session=False
        )
        db.query(Reply).filter(Reply.lead_id.in_(target)).delete(synchronize_session=False)
        db.query(Enrollment).filter(Enrollment.lead_id.in_(target)).delete(
            synchronize_session=False
        )
        db.query(Lead).filter(Lead.id.in_(target)).delete(synchronize_session=False)
        db.commit()
    log_event("leads", f"Удалено недоступных лидов: {count}")
    return go(f"/leads?ok={quote(f'Удалено недоступных лидов: {count}')}")


# --------------------------------------------------------------------------- #
# Парсер тематических чатов
# --------------------------------------------------------------------------- #
PARSER_PAGE_SIZE = 50


def _parser_accounts() -> list[Account]:
    with SessionLocal() as db:
        return list(db.scalars(select(Account).order_by(Account.id)).all())


def _parser_status_label(value: str) -> str:
    return {
        PARSE_DRAFT: "Черновик",
        PARSE_RUNNING: "Идёт",
        PARSE_DONE: "Завершён",
        PARSE_ERROR: "Ошибка",
        "stopped": "Остановлен",
    }.get(value, value)


@protected.get("/parser")
def parser_page(
    request: Request,
    job_id: int | None = None,
    status: str = "all",
    page_number: int = 1,
):
    page_number = max(1, page_number)
    allowed = {"all", CHAT_PENDING, CHAT_APPROVED, CHAT_REJECTED, CHAT_SENT}
    status = status if status in allowed else "all"
    with SessionLocal() as db:
        jobs = list(
            db.scalars(select(ParseJob).order_by(ParseJob.id.desc()).limit(20)).all()
        )
        current = (db.get(ParseJob, job_id) if job_id else None) if job_id is not None else (jobs[0] if jobs else None)

        stmt = select(ParsedChat)
        if current is not None:
            stmt = stmt.where(ParsedChat.job_id == current.id)
        if status != "all":
            stmt = stmt.where(ParsedChat.status == status)
        total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
        chats = list(
            db.scalars(
                stmt.order_by(ParsedChat.score.desc(), ParsedChat.id.desc())
                .offset((page_number - 1) * PARSER_PAGE_SIZE)
                .limit(PARSER_PAGE_SIZE)
            ).all()
        )
        counts = parser.counts()
        languages = group_sender.languages_in_play()
        accounts = list(db.scalars(select(Account).order_by(Account.id)).all())
        rewrite_raw = current.rewritten_json if current else ""

    rewrites: list[dict] = []
    if rewrite_raw:
        try:
            rewrites = json.loads(rewrite_raw)
        except (TypeError, ValueError):
            rewrites = []

    pages = max(1, (total + PARSER_PAGE_SIZE - 1) // PARSER_PAGE_SIZE)
    return page(
        request,
        "parser.html",
        jobs=jobs,
        job=current,
        chats=chats,
        total=total,
        counts=counts,
        languages=languages,
        accounts=accounts,
        status_filter=status,
        page_number=page_number,
        pages=pages,
        rewrites=rewrites,
        state=parser.state.as_dict(),
        ai_ready=ai.configured(),
        chats_base=f"/parser?job_id={current.id if current else 0}",
        status_label=_parser_status_label,
    )


@protected.post("/parser/jobs")
def parser_job_create(
    title: str = Form(""),
    keywords: str = Form(""),
    negatives: str = Form(""),
    account_id: str = Form(""),
    target_chats: int = Form(30),
    min_score: int = Form(45),
    max_rewrites: int = Form(3),
    search_limit: int = Form(40),
    sample_size: int = Form(60),
    max_inactive_days: int = Form(7),
    min_recent_messages: int = Form(5),
    min_unique_authors: int = Form(3),
    exclude_official: bool = Form(True),
):
    words = parser.parse_keywords(keywords)
    if not words:
        return go("/parser?err=" + quote("Введите хотя бы одно ключевое слово"))
    with SessionLocal() as db:
        job = ParseJob(
            title=(title.strip() or ", ".join(words))[:160],
            keywords=", ".join(words),
            negatives=", ".join(parser.parse_negatives(negatives)),
            account_id=int(account_id) if account_id.isdigit() else None,
            target_chats=max(1, min(200, target_chats)),
            min_score=max(0, min(100, min_score)),
            max_rewrites=max(0, min(10, max_rewrites)),
            search_limit=max(5, min(100, search_limit)),
            sample_size=max(5, min(200, sample_size)),
            max_inactive_days=max(0, min(365, max_inactive_days)),
            min_recent_messages=max(0, min(200, min_recent_messages)),
            min_unique_authors=max(0, min(200, min_unique_authors)),
            exclude_official=exclude_official,
            status=PARSE_DRAFT,
        )
        db.add(job)
        db.commit()
        job_id = job.id
    return go(f"/parser?job_id={job_id}&ok={quote('Задание создано')}")


@protected.post("/parser/jobs/{job_id}/filters")
def parser_job_filters(
    job_id: int,
    max_inactive_days: int = Form(7),
    min_recent_messages: int = Form(5),
    min_unique_authors: int = Form(3),
    exclude_official: bool = Form(True),
):
    back = f"/parser?job_id={job_id}"
    if parser.state.running and parser.state.job_id == job_id:
        return _back_with_err(back, "Сначала остановите задание")
    with SessionLocal() as db:
        job = db.get(ParseJob, job_id)
        if job is None:
            return _back_with_err("/parser", "Задание не найдено")
        job.max_inactive_days = max(0, min(365, max_inactive_days))
        job.min_recent_messages = max(0, min(200, min_recent_messages))
        job.min_unique_authors = max(0, min(200, min_unique_authors))
        job.exclude_official = exclude_official
        db.commit()
    return _back_with_ok(back, "Фильтры сохранены. Запустите задание для повторной проверки чатов")


@protected.post("/parser/jobs/{job_id}/run")
async def parser_job_run(job_id: int):
    ok, message = await parser.start(job_id)
    if not ok:
        return go(f"/parser?job_id={job_id}&err={quote(message)}")
    return go(f"/parser?job_id={job_id}&ok={quote(message)}")


@protected.post("/parser/stop")
def parser_stop():
    parser.stop()
    return go("/parser?ok=" + quote("Парсер остановлен"))


@protected.post("/parser/jobs/{job_id}/delete")
def parser_job_delete(job_id: int):
    if parser.state.running and parser.state.job_id == job_id:
        return _back_with_err(
            f"/parser?job_id={job_id}", "Сначала остановите выполняющееся задание"
        )
    with SessionLocal() as db:
        job = db.get(ParseJob, job_id)
        if job is not None:
            db.query(ParsedChat).filter(ParsedChat.job_id == job_id).update(
                {ParsedChat.job_id: None}, synchronize_session=False
            )
            db.delete(job)
            db.commit()
    return go("/parser?ok=" + quote("Задание удалено, найденные чаты остались"))


@protected.post("/parser/chats/mark")
def parser_chats_mark(
    chat_ids: list[int] = Form(default=[]),
    status: str = Form(CHAT_APPROVED),
    back: str = Form("/parser"),
):
    allowed = {CHAT_APPROVED, CHAT_REJECTED, CHAT_PENDING}
    if status not in allowed:
        return _back_with_err(back, "Неизвестный статус")
    if not chat_ids:
        return _back_with_err(back, "Не выбрано ни одного чата")
    count = parser.mark(chat_ids, status)
    return _back_with_ok(back, f"Обновлено чатов: {count}")


@protected.post("/parser/chats/join")
async def parser_chats_join(
    chat_ids: list[int] = Form(default=[]),
    account_id: str = Form(""),
    back: str = Form("/parser"),
):
    if not chat_ids:
        return _back_with_err(back, "Не выбрано ни одного чата")
    if not account_id.isdigit():
        return _back_with_err(back, "Выберите аккаунт для вступления")
    ok, failed, errors = await parser.join_chats(chat_ids, int(account_id))
    if failed:
        detail = "; ".join(errors[:3])
        return _back_with_err(back, f"Вступили в {ok}, не вышло в {failed}: {detail}")
    return _back_with_ok(back, f"Вступили в чатов: {ok}")


@protected.post("/parser/chats/delete")
def parser_chats_delete(
    chat_ids: list[int] = Form(default=[]),
    back: str = Form("/parser"),
):
    if not chat_ids:
        return _back_with_err(back, "Не выбрано ни одного чата")
    count = parser.delete(chat_ids)
    return _back_with_ok(back, f"Удалено чатов: {count}")


@protected.get("/api/parser/status")
def api_parser_status():
    payload = parser.state.as_dict()
    with SessionLocal() as db:
        payload["counts"] = parser.counts()
    return payload


# --------------------------------------------------------------------------- #
# Рассылки
# --------------------------------------------------------------------------- #
@protected.get("/campaigns")
def campaigns_page(request: Request):
    with SessionLocal() as db:
        campaigns = db.scalars(select(Campaign).order_by(Campaign.id.desc())).all()
        counts = dict(
            db.execute(
                select(Enrollment.campaign_id, func.count(Enrollment.id)).group_by(
                    Enrollment.campaign_id
                )
            ).all()
        )
        steps_count = dict(
            db.execute(
                select(CampaignStep.campaign_id, func.count(CampaignStep.id)).group_by(
                    CampaignStep.campaign_id
                )
            ).all()
        )
        sent_totals = dict(
            db.execute(
                select(OutboundMessage.campaign_id, func.count(OutboundMessage.id))
                .where(
                    OutboundMessage.status == "sent",
                    OutboundMessage.campaign_id.is_not(None),
                )
                .group_by(OutboundMessage.campaign_id)
            ).all()
        )
        queue_counts = dict(
            db.execute(
                select(Enrollment.campaign_id, func.count(Enrollment.id))
                .where(Enrollment.status == ENROLL_PENDING)
                .group_by(Enrollment.campaign_id)
            ).all()
        )
    return page(
        request,
        "campaigns.html",
        campaigns=campaigns,
        counts=counts,
        steps_count=steps_count,
        sent_totals=sent_totals,
        queue_counts=queue_counts,
        autosend_enabled=get_bool("autosend_enabled", True),
        auto_refresh_seconds=8
        if (queue_counts or get_bool("autosend_enabled", True))
        else None,
    )


@protected.post("/campaigns")
def campaign_create(name: str = Form(...)):
    defaults = _settings_values()

    def as_int(key: str, fallback: int) -> int:
        try:
            return int(defaults.get(key, fallback))
        except (TypeError, ValueError):
            return fallback

    with SessionLocal() as db:
        campaign = Campaign(
            name=name.strip()[:200] or "Рассылка",
            status=CAMPAIGN_DRAFT,
            window_start="00:00",
            window_end="23:59",
            daily_limit=max(1, min(1000, as_int("default_daily_limit", 50))),
            jitter_min=max(0, as_int("default_jitter_min", 30)),
            jitter_max=max(0, as_int("default_jitter_max", 120)),
        )
        campaign.jitter_max = max(campaign.jitter_min, campaign.jitter_max)
        db.add(campaign)
        db.commit()
        campaign_id = campaign.id
    return go(f"/campaigns/{campaign_id}")


@protected.get("/campaigns/{campaign_id}")
def campaign_detail(request: Request, campaign_id: int):
    with SessionLocal() as db:
        campaign = db.get(Campaign, campaign_id)
        if campaign is None:
            return go("/campaigns?err=Рассылка не найдена")
        accounts = db.scalars(
            select(Account).order_by(Account.id)
        ).all()
        templates_list = db.scalars(select(Template).order_by(Template.id.desc())).all()
        steps = list(campaign.steps)
        mix_ids: dict[int, list[int]] = {}
        for step in steps:
            selected = [template.id for template in step.mix_templates]
            if not selected and step.template_id:
                selected = [step.template_id]
            mix_ids[step.id] = selected

        queue_count = (
            db.scalar(
                select(func.count(Enrollment.id)).where(
                    Enrollment.campaign_id == campaign_id,
                    Enrollment.status == ENROLL_PENDING,
                )
            )
            or 0
        )
        sent_by_step = dict(
            db.execute(
                select(OutboundMessage.step_position, func.count(OutboundMessage.id))
                .where(
                    OutboundMessage.campaign_id == campaign_id,
                    OutboundMessage.status == "sent",
                    OutboundMessage.step_position.is_not(None),
                )
                .group_by(OutboundMessage.step_position)
            ).all()
        )
        failed_by_step = dict(
            db.execute(
                select(OutboundMessage.step_position, func.count(OutboundMessage.id))
                .where(
                    OutboundMessage.campaign_id == campaign_id,
                    OutboundMessage.status == "failed",
                    OutboundMessage.step_position.is_not(None),
                )
                .group_by(OutboundMessage.step_position)
            ).all()
        )
        status_counts = dict(
            db.execute(
                select(Enrollment.status, func.count(Enrollment.id))
                .where(Enrollment.campaign_id == campaign_id)
                .group_by(Enrollment.status)
            ).all()
        )
        enrollments = db.scalars(
            select(Enrollment)
            .where(Enrollment.campaign_id == campaign_id)
            .order_by(Enrollment.id.desc())
            .limit(50)
        ).all()
        lead_ids = [enrollment.lead_id for enrollment in enrollments]
        leads_map = {
            lead.id: lead
            for lead in db.scalars(select(Lead).where(Lead.id.in_(lead_ids))).all()
        } if lead_ids else {}
        messages = db.scalars(
            select(OutboundMessage)
            .where(OutboundMessage.campaign_id == campaign_id)
            .order_by(OutboundMessage.id.desc())
            .limit(30)
        ).all()
        message_lead_ids = [message.lead_id for message in messages if message.lead_id]
        message_leads = {
            lead.id: lead
            for lead in db.scalars(select(Lead).where(Lead.id.in_(message_lead_ids))).all()
        } if message_lead_ids else {}
        account_map = {account.id: account for account in accounts}
        account_sent_today = dict(
            db.execute(
                select(OutboundMessage.account_id, func.count(OutboundMessage.id))
                .where(
                    OutboundMessage.account_id.is_not(None),
                    OutboundMessage.status == "sent",
                    OutboundMessage.sent_at >= _today_start_utc(),
                )
                .group_by(OutboundMessage.account_id)
            ).all()
        )

    account_items = []
    for account in accounts:
        sent_today = account_sent_today.get(account.id, 0)
        limit = account.daily_limit or 40
        account_items.append(
            {
                "id": account.id,
                "label": account.label,
                "status": account.status,
                "sent_today": sent_today,
                "daily_limit": limit,
                "free": max(0, limit - sent_today),
                "percent": min(100, round(100 * sent_today / limit)) if limit else 0,
            }
        )

    return page(
        request,
        "campaign_detail.html",
        campaign=campaign,
        accounts=accounts,
        account_map=account_map,
        account_items=account_items,
        templates_list=templates_list,
        templates_by_id={item.id: item for item in templates_list},
        steps=steps,
        mix_ids=mix_ids,
        queue_count=queue_count,
        total_sent=sum(sent_by_step.values()),
        total_failed=sum(failed_by_step.values()),
        sent_by_step=sent_by_step,
        failed_by_step=failed_by_step,
        status_counts=status_counts,
        enrollments=enrollments,
        leads_map=leads_map,
        messages=messages,
        message_leads=message_leads,
        autosend_enabled=get_bool("autosend_enabled", True),
        auto_refresh_seconds=8
        if (queue_count or get_bool("autosend_enabled", True))
        else None,
    )


@protected.post("/campaigns/{campaign_id}/update")
def campaign_update(
    campaign_id: int,
    name: str = Form(...),
    daily_limit: int = Form(50),
    jitter_min: int = Form(30),
    jitter_max: int = Form(120),
):
    with SessionLocal() as db:
        campaign = db.get(Campaign, campaign_id)
        if campaign is None:
            return go("/campaigns?err=Рассылка не найдена")
        campaign.name = name.strip()[:200] or campaign.name
        campaign.daily_limit = max(1, min(1000, daily_limit))
        campaign.jitter_min = max(0, jitter_min)
        campaign.jitter_max = max(campaign.jitter_min, max(0, jitter_max))
        db.commit()
    return go(f"/campaigns/{campaign_id}?ok=Настройки сохранены")


@protected.get("/campaigns/{campaign_id}/send")
def campaign_send_page(request: Request, campaign_id: int, step: int = 1):
    with SessionLocal() as db:
        campaign = db.get(Campaign, campaign_id)
        if campaign is None:
            return go("/campaigns?err=Рассылка не найдена")
        steps = list(campaign.steps)
        target = next((item for item in steps if item.position == step), None)
        if target is None:
            return go(f"/campaigns/{campaign_id}?err=Шаг не найден")
        mix_templates = list(target.mix_templates)
        template = mix_templates[0] if mix_templates else target.template
        mix_count = len(mix_templates)

    counts = audience_counts(campaign_id, step)
    capacity = available_today(campaign_id)
    return page(
        request,
        "campaign_send.html",
        campaign=campaign,
        step=target,
        template=template,
        mix_count=mix_count,
        steps=steps,
        audience_counts=counts,
        capacity=capacity,
        account_items=account_rows(),
        autosend_enabled=get_bool("autosend_enabled", True),
    )


@protected.post("/campaigns/{campaign_id}/send")
def campaign_send(
    campaign_id: int,
    step: int = Form(...),
    audience: str = Form("all"),
    skip_replied: str = Form("1"),
    skip_received: str = Form("1"),
    account_ids: list[int] = Form(default=[]),
):
    try:
        result = create_queue(
            campaign_id,
            step,
            account_ids=account_ids,
            audience=audience,
            skip_replied=skip_replied == "1",
            skip_received=skip_received == "1",
        )
    except ValueError as exc:
        return go(
            f"/campaigns/{campaign_id}/send?step={step}&err={quote(str(exc))}"
        )

    if result.queued == 0:
        message = "Нет подходящих лидов: " + result.plain_summary()
        return go(f"/campaigns/{campaign_id}/send?step={step}&err={quote(message)}")

    notifier.send_bg(result.html_summary())
    return go(f"/campaigns/{campaign_id}?ok={quote(result.plain_summary())}")


@protected.post("/campaigns/{campaign_id}/queue/stop")
def campaign_queue_stop(campaign_id: int):
    count = stop_queue(campaign_id)
    return go(
        f"/campaigns/{campaign_id}?ok={quote(f'Очередь остановлена: {count}')}"
    )


@protected.post("/campaigns/{campaign_id}/status")
def campaign_status(campaign_id: int, value: str = Form(...)):
    with SessionLocal() as db:
        campaign = db.get(Campaign, campaign_id)
        if campaign is None:
            return go("/campaigns?err=Рассылка не найдена")
        if value == "active":
            campaign.status = CAMPAIGN_ACTIVE
        elif value == "paused":
            campaign.status = CAMPAIGN_PAUSED
        elif value == "draft":
            campaign.status = CAMPAIGN_DRAFT
        db.commit()
    if value == "paused":
        stop_queue(campaign_id)
    log_event("campaign", f"Рассылка #{campaign_id}: статус {value}")
    return go(f"/campaigns/{campaign_id}?ok=Статус обновлён")


@protected.post("/campaigns/{campaign_id}/delete")
def campaign_delete(campaign_id: int):
    with SessionLocal() as db:
        campaign = db.get(Campaign, campaign_id)
        if campaign is not None:
            db.delete(campaign)
            db.commit()
    return go("/campaigns?ok=Рассылка удалена")


def _ordered_templates(db, template_ids: list[int]) -> list[Template]:
    """Уникальные шаблоны в порядке выбора, только существующие."""
    unique: list[int] = []
    for value in template_ids:
        number = int(value)
        if number not in unique:
            unique.append(number)
    if not unique:
        return []
    rows = db.scalars(select(Template).where(Template.id.in_(unique))).all()
    by_id = {row.id: row for row in rows}
    return [by_id[number] for number in unique if number in by_id]


@protected.post("/campaigns/{campaign_id}/steps")
def step_create(
    campaign_id: int,
    template_id: int | None = Form(None),
    template_ids: list[int] = Form(default=[]),
):
    with SessionLocal() as db:
        campaign = db.get(Campaign, campaign_id)
        if campaign is None:
            return go("/campaigns?err=Рассылка не найдена")
        selected = template_ids or ([template_id] if template_id else [])
        ordered = _ordered_templates(db, selected)
        if not ordered:
            return go(f"/campaigns/{campaign_id}?err=Выберите хотя бы один шаблон")
        max_position = db.scalar(
            select(func.max(CampaignStep.position)).where(
                CampaignStep.campaign_id == campaign_id
            )
        ) or 0
        step = CampaignStep(
            campaign_id=campaign_id,
            position=max_position + 1,
            delay_minutes=0,
            template_id=ordered[0].id,
        )
        step.mix_templates = ordered
        db.add(step)
        db.commit()
    return go(f"/campaigns/{campaign_id}?ok=Шаг добавлен")


@protected.post("/steps/{step_id}/update")
def step_update(
    step_id: int,
    template_id: int | None = Form(None),
    template_ids: list[int] = Form(default=[]),
):
    with SessionLocal() as db:
        step = db.get(CampaignStep, step_id)
        if step is None:
            return go("/campaigns?err=Шаг не найден")
        selected = template_ids or ([template_id] if template_id else [])
        ordered = _ordered_templates(db, selected)
        if not ordered:
            return go(f"/campaigns/{step.campaign_id}?err=Выберите хотя бы один шаблон")
        step.template_id = ordered[0].id
        step.mix_templates = ordered
        campaign_id = step.campaign_id
        db.commit()
    return go(f"/campaigns/{campaign_id}?ok=Шаг обновлён")


@protected.post("/steps/{step_id}/delete")
def step_delete(step_id: int):
    with SessionLocal() as db:
        step = db.get(CampaignStep, step_id)
        if step is None:
            return go("/campaigns?err=Шаг не найден")
        campaign_id = step.campaign_id
        db.delete(step)
        db.commit()
    return go(f"/campaigns/{campaign_id}?ok=Шаг удалён")


# --------------------------------------------------------------------------- #
# Шаблоны
# --------------------------------------------------------------------------- #
@protected.get("/templates")
def templates_page(request: Request):
    with SessionLocal() as db:
        items = db.scalars(select(Template).order_by(Template.id.desc())).all()
        usage = dict(
            db.execute(
                select(CampaignStep.template_id, func.count(CampaignStep.id)).group_by(
                    CampaignStep.template_id
                )
            ).all()
        )
        mix_usage = dict(
            db.execute(
                select(
                    campaign_step_templates.c.template_id,
                    func.count(campaign_step_templates.c.step_id),
                ).group_by(campaign_step_templates.c.template_id)
            ).all()
        )
        for template_id, count in mix_usage.items():
            usage[template_id] = max(usage.get(template_id, 0), count)
        versions: dict[int, list[TemplateVersion]] = {}
        for row in db.scalars(
            select(TemplateVersion).order_by(TemplateVersion.lang)
        ).all():
            versions.setdefault(row.template_id, []).append(row)
    return page(
        request,
        "templates.html",
        items=items,
        usage=usage,
        versions=versions,
        ai_ready=ai.configured(),
    )


@protected.post("/templates")
def template_create(
    name: str = Form(...),
    body: str = Form(...),
    ai_context: str = Form(""),
):
    with SessionLocal() as db:
        db.add(Template(
            name=name.strip()[:120] or "Шаблон",
            body=body.strip(),
            ai_context=ai_context.strip()[:4000] or None,
        ))
        db.commit()
    return go("/templates?ok=Шаблон создан")


@protected.post("/templates/{template_id}/update")
def template_update(
    template_id: int,
    name: str = Form(...),
    body: str = Form(...),
    ai_context: str = Form(""),
):
    with SessionLocal() as db:
        item = db.get(Template, template_id)
        if item is None:
            return go("/templates?err=Шаблон не найден")
        item.name = name.strip()[:120] or item.name
        text = body.strip()
        if text != item.body:
            db.query(TemplateVersion).filter(
                TemplateVersion.template_id == template_id,
                TemplateVersion.source == "auto",
            ).delete(synchronize_session=False)
        item.body = text
        item.ai_context = ai_context.strip()[:4000] or None
        db.commit()
    return go("/templates?ok=Шаблон сохранён")


@protected.post("/templates/{template_id}/delete")
def template_delete(template_id: int):
    with SessionLocal() as db:
        used = db.scalar(
            select(func.count(CampaignStep.id)).where(CampaignStep.template_id == template_id)
        ) or 0
        used_mix = db.scalar(
            select(func.count())
            .select_from(campaign_step_templates)
            .where(campaign_step_templates.c.template_id == template_id)
        ) or 0
        if used or used_mix:
            return go("/templates?err=Шаблон используется в рассылках")
        item = db.get(Template, template_id)
        if item is not None:
            db.delete(item)
            db.commit()
    return go("/templates?ok=Шаблон удалён")


@protected.post("/templates/preview")
def template_preview(body: str = Form("")):
    sample = render_body(
        body,
        name="Иван",
        phone="+79991234567",
        note="Москва",
    )
    return {"text": sample}


@protected.post("/templates/{template_id}/versions")
def template_version_save(
    template_id: int,
    lang: str = Form(""),
    body: str = Form(""),
):
    """Ручная версия шаблона на языке. Пустой текст удаляет версию."""
    code = (lang or "").strip().lower()[:8]
    if not code:
        return go(f"/templates?err={quote('Укажите язык версии')}")
    with SessionLocal() as db:
        if db.get(Template, template_id) is None:
            return go("/templates?err=Шаблон не найден")
        row = db.scalar(
            select(TemplateVersion).where(
                TemplateVersion.template_id == template_id,
                TemplateVersion.lang == code,
            )
        )
        text = (body or "").strip()
        if not text:
            if row is not None:
                db.delete(row)
                db.commit()
            return go(f"/templates?ok={quote(f'Версия «{code}» удалена')}")
        if row is None:
            db.add(
                TemplateVersion(
                    template_id=template_id,
                    lang=code,
                    body=text,
                    source="manual",
                )
            )
        else:
            row.body = text
            row.source = "manual"
        db.commit()
    return go(f"/templates?ok={quote(f'Версия «{code}» сохранена')}")


@protected.post("/templates/{template_id}/translate")
def template_translate(template_id: int, lang: str = Form("")):
    """Перевести шаблон ИИ сейчас и сохранить как кэш."""
    code = (lang or "").strip().lower()[:8]
    if not code:
        return go(f"/templates?err={quote('Укажите язык перевода')}")
    with SessionLocal() as db:
        item = db.get(Template, template_id)
        if item is None:
            return go("/templates?err=Шаблон не найден")
        body = item.body
    text, error = asyncio.run(chat_eval.translate_template(body, code))
    if not text:
        return go(f"/templates?err={quote('Перевод не удался: ' + error)}")
    with SessionLocal() as db:
        row = db.scalar(
            select(TemplateVersion).where(
                TemplateVersion.template_id == template_id,
                TemplateVersion.lang == code,
            )
        )
        if row is None:
            db.add(
                TemplateVersion(
                    template_id=template_id, lang=code, body=text, source="auto"
                )
            )
        elif row.source != "manual":
            row.body = text
        db.commit()
    return go(f"/templates?ok={quote(f'Перевод на «{code}» готов')}")


# --------------------------------------------------------------------------- #
# Автосендер по группам
# --------------------------------------------------------------------------- #
@protected.get("/group-campaigns")
def group_campaigns_page(request: Request, campaign_id: int | None = None):
    with SessionLocal() as db:
        items = list(
            db.scalars(
                select(GroupOutreach).order_by(GroupOutreach.id.desc()).limit(50)
            ).all()
        )
        current = (
            db.get(GroupOutreach, campaign_id)
            if campaign_id
            else (items[0] if items else None)
        )
        templates = list(db.scalars(select(Template).order_by(Template.id)).all())
        accounts = list(db.scalars(select(Account).order_by(Account.id)).all())
        logs = (
            list(
                db.scalars(
                    select(GroupSendLog)
                    .where(GroupSendLog.outreach_id == current.id)
                    .order_by(GroupSendLog.id.desc())
                    .limit(50)
                ).all()
            )
            if current is not None
            else []
        )
        pending = group_sender.pending_chats(current) if current is not None else []
        sent_today = group_sender.sent_today(current.id) if current is not None else 0
        versions = {}
        if current is not None and current.template_id:
            versions = {
                row.lang: row
                for row in db.scalars(
                    select(TemplateVersion).where(
                        TemplateVersion.template_id == current.template_id
                    )
                ).all()
            }
        counts = parser.counts()
        languages = group_sender.languages_in_play()

    return page(
        request,
        "group_campaigns.html",
        items=items,
        campaign=current,
        templates=templates,
        accounts=accounts,
        logs=logs,
        pending_count=len(pending),
        sent_today=sent_today,
        versions=versions,
        counts=counts,
        languages=languages,
        state=group_sender.state.as_dict(),
        ai_ready=ai.configured(),
    )


@protected.post("/group-campaigns")
def group_campaign_create(
    name: str = Form(""),
    account_id: str = Form(""),
    template_id: str = Form(""),
    min_score: int = Form(45),
    langs: str = Form(""),
    interval_min: int = Form(120),
    interval_max: int = Form(300),
    daily_limit: int = Form(40),
    auto_join: str = Form("0"),
    translate_fallback: str = Form("1"),
):
    if not account_id.isdigit():
        return go("/group-campaigns?err=" + quote("Выберите аккаунт-отправитель"))
    if not template_id.isdigit():
        return go("/group-campaigns?err=" + quote("Выберите шаблон"))
    low = max(5, interval_min)
    high = max(low, interval_max)
    with SessionLocal() as db:
        row = GroupOutreach(
            name=(name.strip() or "Рассылка по группам")[:200],
            account_id=int(account_id),
            template_id=int(template_id),
            status=GROUP_DRAFT,
            min_score=max(0, min(100, min_score)),
            langs=", ".join(group_sender.parse_langs(langs)),
            interval_min=low,
            interval_max=high,
            daily_limit=max(1, min(500, daily_limit)),
            auto_join=auto_join == "1",
            translate_fallback=translate_fallback == "1",
        )
        db.add(row)
        db.commit()
        campaign_id = row.id
    return go(f"/group-campaigns?campaign_id={campaign_id}&ok=Создано")


@protected.post("/group-campaigns/{campaign_id}/update")
def group_campaign_update(
    campaign_id: int,
    name: str = Form(""),
    account_id: str = Form(""),
    template_id: str = Form(""),
    min_score: int = Form(45),
    langs: str = Form(""),
    interval_min: int = Form(120),
    interval_max: int = Form(300),
    daily_limit: int = Form(40),
    auto_join: str = Form("0"),
    translate_fallback: str = Form("1"),
):
    with SessionLocal() as db:
        row = db.get(GroupOutreach, campaign_id)
        if row is None:
            return go("/group-campaigns?err=Рассылка не найдена")
        row.name = (name.strip() or row.name)[:200]
        if account_id.isdigit():
            row.account_id = int(account_id)
        if template_id.isdigit():
            row.template_id = int(template_id)
        row.min_score = max(0, min(100, min_score))
        row.langs = ", ".join(group_sender.parse_langs(langs))
        row.interval_min = max(5, interval_min)
        row.interval_max = max(row.interval_min, interval_max)
        row.daily_limit = max(1, min(500, daily_limit))
        row.auto_join = auto_join == "1"
        row.translate_fallback = translate_fallback == "1"
        db.commit()
    return go(f"/group-campaigns?campaign_id={campaign_id}&ok=Сохранено")


@protected.post("/group-campaigns/{campaign_id}/status")
def group_campaign_status(campaign_id: int, value: str = Form("")):
    target = value if value in {GROUP_ACTIVE, GROUP_PAUSED, GROUP_DONE} else GROUP_PAUSED
    with SessionLocal() as db:
        row = db.get(GroupOutreach, campaign_id)
        if row is None:
            return go("/group-campaigns?err=Рассылка не найдена")
        row.status = target
        db.commit()
    label = "запущена" if target == GROUP_ACTIVE else "на паузе"
    return go(f"/group-campaigns?campaign_id={campaign_id}&ok=" + quote(f"Рассылка {label}"))


@protected.post("/group-campaigns/{campaign_id}/delete")
def group_campaign_delete(campaign_id: int):
    with SessionLocal() as db:
        row = db.get(GroupOutreach, campaign_id)
        if row is not None:
            db.query(GroupSendLog).filter(
                GroupSendLog.outreach_id == campaign_id
            ).delete(synchronize_session=False)
            db.delete(row)
            db.commit()
    return go("/group-campaigns?ok=Рассылка удалена")


@protected.get("/api/group-campaigns/status")
def api_group_campaign_status():
    payload = group_sender.state.as_dict()
    with SessionLocal() as db:
        payload["counts"] = parser.counts()
    return payload


# --------------------------------------------------------------------------- #
# Ответы
# --------------------------------------------------------------------------- #
@protected.get("/replies")
def replies_page(request: Request, page_number: int = 1):
    page_number = max(1, page_number)
    with SessionLocal() as db:
        total = db.scalar(select(func.count(Reply.id))) or 0
        replies = db.scalars(
            select(Reply)
            .order_by(Reply.id.desc())
            .offset((page_number - 1) * PER_PAGE)
            .limit(PER_PAGE)
        ).all()
        lead_ids = [r.lead_id for r in replies if r.lead_id]
        leads_map = {
            lead.id: lead
            for lead in db.scalars(select(Lead).where(Lead.id.in_(lead_ids))).all()
        } if lead_ids else {}
    pages = max(1, (total + PER_PAGE - 1) // PER_PAGE)
    return page(
        request,
        "replies.html",
        replies=replies,
        total=total,
        page_number=page_number,
        pages=pages,
        leads_map=leads_map,
        auto_refresh_seconds=8 if get_bool("autosend_enabled", True) else None,
    )
