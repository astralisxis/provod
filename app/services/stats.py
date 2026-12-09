from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import func, select

from ..db import SessionLocal
from ..models import (
    ACCOUNT_CONNECTED,
    CAMPAIGN_ACTIVE,
    DIALOG_AWAITING_AMOUNT,
    DIALOG_AWAITING_SITE,
    DIALOG_NEGOTIATING,
    DIALOG_OPERATOR,
    DIALOG_PAYMENT,
    DIALOG_SKIPPED,
    ENROLL_PENDING,
    LEAD_IN_WORK,
    LEAD_REPLIED,
    Account,
    Campaign,
    DialogState,
    Enrollment,
    Lead,
    OutboundMessage,
    Reply,
)
from ..utils import from_local, now_local


def _start_of_today_utc() -> datetime:
    start = now_local().replace(hour=0, minute=0, second=0, microsecond=0)
    return from_local(start)


def today_stats() -> dict:
    start = _start_of_today_utc()
    with SessionLocal() as db:
        sent = db.scalar(
            select(func.count(OutboundMessage.id)).where(
                OutboundMessage.status == "sent", OutboundMessage.sent_at >= start
            )
        )
        delivered = db.scalar(
            select(func.count(OutboundMessage.id)).where(OutboundMessage.delivered_at >= start)
        )
        read = db.scalar(
            select(func.count(OutboundMessage.id)).where(OutboundMessage.read_at >= start)
        )
        failed = db.scalar(
            select(func.count(OutboundMessage.id)).where(
                OutboundMessage.status == "failed", OutboundMessage.created_at >= start
            )
        )
        replies = db.scalar(select(func.count(Reply.id)).where(Reply.created_at >= start))
        leads_total = db.scalar(select(func.count(Lead.id)))
        leads_in_work = db.scalar(
            select(func.count(Lead.id)).where(Lead.status == LEAD_IN_WORK)
        )
        leads_replied = db.scalar(
            select(func.count(Lead.id)).where(Lead.status == LEAD_REPLIED)
        )
        pending = db.scalar(
            select(func.count(Enrollment.id)).where(Enrollment.status == ENROLL_PENDING)
        )
        accounts_connected = db.scalar(
            select(func.count(Account.id)).where(
                Account.status == ACCOUNT_CONNECTED,
            )
        )
        active_campaigns = db.scalar(
            select(func.count(Campaign.id)).where(Campaign.status == CAMPAIGN_ACTIVE)
        )

    return {
        "sent": sent or 0,
        "delivered": delivered or 0,
        "read": read or 0,
        "failed": failed or 0,
        "replies": replies or 0,
        "leads_total": leads_total or 0,
        "leads_in_work": leads_in_work or 0,
        "leads_replied": leads_replied or 0,
        "pending": pending or 0,
        "accounts_connected": accounts_connected or 0,
        "active_campaigns": active_campaigns or 0,
    }


def ai_stats() -> dict:
    """Сводка по ИИ-диалогам: стадии, сообщения, прочитанные сайты."""
    start = _start_of_today_utc()
    with SessionLocal() as db:
        by_stage = dict(
            db.execute(
                select(DialogState.stage, func.count(DialogState.id)).group_by(DialogState.stage)
            ).all()
        )
        messages = db.scalar(select(func.coalesce(func.sum(DialogState.ai_messages), 0))) or 0
        new_today = db.scalar(
            select(func.count(DialogState.id)).where(DialogState.created_at >= start)
        ) or 0
        active_today = db.scalar(
            select(func.count(DialogState.id)).where(DialogState.last_ai_at >= start)
        ) or 0
        with_card = db.scalar(
            select(func.count(DialogState.id)).where(DialogState.card_json.is_not(None))
        ) or 0
        failed_site = db.scalar(
            select(func.count(DialogState.id)).where(
                DialogState.skip_reason.like("сайт не открылся%")
            )
        ) or 0

    total = sum(by_stage.values())
    return {
        "total": total,
        "awaiting_site": by_stage.get(DIALOG_AWAITING_SITE, 0),
        "negotiating": by_stage.get(DIALOG_NEGOTIATING, 0),
        "payment": by_stage.get(DIALOG_PAYMENT, 0)
        + by_stage.get(DIALOG_AWAITING_AMOUNT, 0)
        + by_stage.get("awaiting_wallet", 0),
        "operator": by_stage.get(DIALOG_OPERATOR, 0),
        "skipped": by_stage.get(DIALOG_SKIPPED, 0),
        "messages": int(messages),
        "new_today": new_today,
        "active_today": active_today,
        "with_card": with_card,
        "failed_site": failed_site,
    }


def daily_series(days: int = 7) -> list[dict]:
    """Активность по дням для графика на дашборде (локальные даты)."""
    today = now_local().replace(hour=0, minute=0, second=0, microsecond=0)
    series: list[dict] = []
    with SessionLocal() as db:
        for offset in range(days - 1, -1, -1):
            day_start_local = today - timedelta(days=offset)
            start = from_local(day_start_local)
            end = from_local(day_start_local + timedelta(days=1))
            sent = db.scalar(
                select(func.count(OutboundMessage.id)).where(
                    OutboundMessage.status == "sent",
                    OutboundMessage.sent_at >= start,
                    OutboundMessage.sent_at < end,
                )
            ) or 0
            replies = db.scalar(
                select(func.count(Reply.id)).where(
                    Reply.created_at >= start, Reply.created_at < end
                )
            ) or 0
            failed = db.scalar(
                select(func.count(OutboundMessage.id)).where(
                    OutboundMessage.status == "failed",
                    OutboundMessage.created_at >= start,
                    OutboundMessage.created_at < end,
                )
            ) or 0
            series.append(
                {
                    "date": day_start_local,
                    "label": day_start_local.strftime("%d.%m"),
                    "weekday": ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"][
                        day_start_local.weekday()
                    ],
                    "sent": sent,
                    "replies": replies,
                    "failed": failed,
                }
            )
    return series
