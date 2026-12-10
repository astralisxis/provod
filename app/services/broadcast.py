"""Запуск шага рассылки: аудитория, распределение по аккаунтам, очередь.

Пользователь выбирает шаг и нажимает «Отправить» — приложение само решает,
какие лиды подходят, раскладывает их по аккаунтам и ставит в очередь.
Дальше планировщик отправляет сообщения с паузами и дневными лимитами.
"""

from __future__ import annotations

import html
import json
import logging
from dataclasses import dataclass, field

from sqlalchemy import func, select

from ..db import SessionLocal
from ..models import (
    ACCOUNT_CONNECTED,
    CAMPAIGN_ACTIVE,
    CAMPAIGN_PAUSED,
    ENROLL_PENDING,
    ENROLL_SENDING,
    ENROLL_STOPPED,
    LEAD_OPTED_OUT,
    Account,
    Campaign,
    CampaignStep,
    Enrollment,
    Lead,
    OutboundMessage,
    Reply,
)
from ..utils import chunked, from_local, now_local, utcnow
from .events import log_event
from .telegram import manager

log = logging.getLogger("provod.broadcast")

MAX_QUEUE = 5000
AUDIENCES = {"all", "new", "prev", "replied"}

AUDIENCE_LABELS = {
    "all": "Все лиды, кроме отказов",
    "new": "Ещё не получали сообщений этой рассылки",
    "prev": "Получали предыдущий шаг",
    "replied": "Только те, кто уже ответил",
}


@dataclass
class QueueResult:
    campaign_id: int
    campaign_name: str
    step_position: int
    queued: int = 0
    skipped: int = 0
    total: int = 0
    accounts: list[str] = field(default_factory=list)
    available_today: int = 0

    def plain_summary(self) -> str:
        parts = [f"Шаг {self.step_position}: в очередь {self.queued}"]
        if self.skipped:
            parts.append(f"пропущено {self.skipped}")
        if self.accounts:
            parts.append("аккаунты: " + ", ".join(self.accounts))
        if self.available_today < self.queued:
            parts.append(
                f"сегодня с учётом лимитов уйдёт ~{self.available_today}"
            )
        return ". ".join(parts)

    def html_summary(self) -> str:
        text = (
            f"🚀 <b>{html.escape(self.campaign_name)}</b> · шаг {self.step_position}\n"
            f"В очередь: <b>{self.queued}</b>"
        )
        if self.skipped:
            text += f" · пропущено: {self.skipped}"
        if self.accounts:
            text += "\nАккаунты: " + ", ".join(html.escape(a) for a in self.accounts)
        if self.available_today < self.queued:
            text += (
                f"\nСегодня с учётом лимитов уйдёт ~<b>{self.available_today}</b>, "
                "остальное — по мере освобождения лимитов."
            )
        return text


def _start_of_today_utc():
    local = now_local().replace(hour=0, minute=0, second=0, microsecond=0)
    return from_local(local)


def _received_select(campaign_id: int, step_position: int):
    return select(OutboundMessage.lead_id).where(
        OutboundMessage.campaign_id == campaign_id,
        OutboundMessage.step_position == step_position,
        OutboundMessage.status == "sent",
        OutboundMessage.lead_id.is_not(None),
    )


def audience_lead_ids(
    db,
    campaign: Campaign,
    step_position: int,
    audience: str = "all",
    *,
    skip_replied: bool = True,
    skip_received: bool = True,
) -> list[int]:
    """ID лидов, подходящих под выбранный фильтр."""
    audience = audience if audience in AUDIENCES else "all"
    stmt = select(Lead.id).where(Lead.status.notin_([LEAD_OPTED_OUT]))

    if audience == "new":
        sent_any = select(OutboundMessage.lead_id).where(
            OutboundMessage.campaign_id == campaign.id,
            OutboundMessage.status == "sent",
            OutboundMessage.lead_id.is_not(None),
        )
        stmt = stmt.where(~Lead.id.in_(sent_any))
    elif audience == "prev" and step_position > 1:
        stmt = stmt.where(Lead.id.in_(_received_select(campaign.id, step_position - 1)))
    elif audience == "replied":
        replied = select(Reply.lead_id).where(Reply.lead_id.is_not(None))
        stmt = stmt.where(Lead.id.in_(replied))

    # Аудитория «уже ответившие» по определению состоит из них, поэтому
    # общий фильтр «не слать ответившим» для неё не применяется.
    if skip_replied and audience != "replied":
        replied = select(Reply.lead_id).where(Reply.lead_id.is_not(None))
        stmt = stmt.where(~Lead.id.in_(replied))
    if skip_received:
        stmt = stmt.where(~Lead.id.in_(_received_select(campaign.id, step_position)))

    return list(db.scalars(stmt.order_by(Lead.id)).all())


def audience_counts(campaign_id: int, step_position: int) -> dict[str, int]:
    """Сколько лидов попадёт в каждый вариант аудитории (с учётом фильтров)."""
    with SessionLocal() as db:
        campaign = db.get(Campaign, campaign_id)
        if campaign is None:
            return {key: 0 for key in AUDIENCES}
        return {
            key: len(
                audience_lead_ids(
                    db, campaign, step_position, key, skip_replied=True, skip_received=True
                )
            )
            for key in AUDIENCES
        }


def account_rows() -> list[dict]:
    with SessionLocal() as db:
        accounts = db.scalars(
            select(Account).order_by(Account.id)
        ).all()
        sent = _sent_today_by_account(db, [account.id for account in accounts])
        result: list[dict] = []
        for account in accounts:
            sent_today = sent.get(account.id, 0)
            result.append(
                {
                    "id": account.id,
                    "label": account.label,
                    "status": account.status,
                    "connected": account.status == ACCOUNT_CONNECTED
                    or manager.is_connected(account.id),
                    "daily_limit": account.daily_limit or 40,
                    "sent_today": sent_today,
                    "free": max(0, (account.daily_limit or 40) - sent_today),
                }
            )
        return result


def _sent_today_by_account(db, account_ids: list[int]) -> dict[int, int]:
    if not account_ids:
        return {}
    rows = db.execute(
        select(OutboundMessage.account_id, func.count(OutboundMessage.id))
        .where(
            OutboundMessage.account_id.in_(account_ids),
            OutboundMessage.status == "sent",
            OutboundMessage.sent_at >= _start_of_today_utc(),
        )
        .group_by(OutboundMessage.account_id)
    ).all()
    return {account_id: count for account_id, count in rows if account_id is not None}


def _sent_today_for_campaign(db, campaign_id: int) -> int:
    return (
        db.scalar(
            select(func.count(OutboundMessage.id)).where(
                OutboundMessage.campaign_id == campaign_id,
                OutboundMessage.status == "sent",
                OutboundMessage.sent_at >= _start_of_today_utc(),
            )
        )
        or 0
    )


def available_today(campaign_id: int, account_ids: list[int] | None = None) -> int:
    """Сколько сообщений реально может уйти сегодня с учётом лимитов."""
    with SessionLocal() as db:
        campaign = db.get(Campaign, campaign_id)
        if campaign is None:
            return 0
        accounts = db.scalars(
            select(Account).order_by(Account.id)
        ).all()
        if account_ids:
            allowed = set(account_ids)
            accounts = [account for account in accounts if account.id in allowed]
        sent = _sent_today_by_account(db, [account.id for account in accounts])
        accounts_left = sum(
            max(0, (account.daily_limit or 40) - sent.get(account.id, 0))
            for account in accounts
        )
        campaign_left = max(0, (campaign.daily_limit or 0) - _sent_today_for_campaign(db, campaign.id))
        return max(0, min(accounts_left, campaign_left))


def _pick_distribution_account(
    accounts: list[Account],
    capacities: dict[int, int],
    loads: dict[int, int],
) -> Account:
    """Аккаунт с наибольшим свободным лимитом; при равенстве — менее загруженный."""
    with_capacity = [account for account in accounts if capacities.get(account.id, 0) > 0]
    if with_capacity:
        return max(
            with_capacity,
            key=lambda account: (
                capacities.get(account.id, 0),
                -loads.get(account.id, 0),
                -account.id,
            ),
        )
    return min(accounts, key=lambda account: (loads.get(account.id, 0), account.id))


def create_queue(
    campaign_id: int,
    step_position: int,
    account_ids: list[int],
    audience: str = "all",
    *,
    skip_replied: bool = True,
    skip_received: bool = True,
) -> QueueResult:
    """Создать очередь на отправку выбранного шага.

    Raises ValueError с понятным текстом, если отправить нечего/не с кем.
    """
    unique_account_ids: list[int] = []
    for value in account_ids:
        number = int(value)
        if number not in unique_account_ids:
            unique_account_ids.append(number)

    with SessionLocal() as db:
        campaign = db.get(Campaign, campaign_id)
        if campaign is None:
            raise ValueError("Рассылка не найдена")
        step = db.scalar(
            select(CampaignStep).where(
                CampaignStep.campaign_id == campaign.id,
                CampaignStep.position == step_position,
            )
        )
        if step is None:
            raise ValueError("Шаг не найден")
        if step.template is None and not step.mix_templates:
            raise ValueError("У шага нет шаблона сообщения")

        accounts = list(
            db.scalars(
                select(Account)
                .where(Account.id.in_(unique_account_ids))
                .order_by(Account.id)
            ).all()
        )
        if not accounts:
            raise ValueError("Выберите хотя бы один Telegram-аккаунт")

        lead_ids = audience_lead_ids(
            db,
            campaign,
            step_position,
            audience,
            skip_replied=skip_replied,
            skip_received=skip_received,
        )[:MAX_QUEUE]
        total = len(lead_ids)
        if not total:
            return QueueResult(
                campaign_id=campaign.id,
                campaign_name=campaign.name,
                step_position=step_position,
                accounts=[f"#{account.id} {account.label}" for account in accounts],
                available_today=available_today(campaign.id, unique_account_ids),
            )

        existing: dict[int, Enrollment] = {}
        for chunk in chunked(lead_ids, 400):
            for enrollment in db.scalars(
                select(Enrollment).where(
                    Enrollment.campaign_id == campaign.id,
                    Enrollment.lead_id.in_(chunk),
                )
            ).all():
                existing[enrollment.lead_id] = enrollment

        sent_today = _sent_today_by_account(db, [account.id for account in accounts])
        loads = {account.id: sent_today.get(account.id, 0) for account in accounts}
        capacities = {
            account.id: max(0, (account.daily_limit or 40) - loads[account.id])
            for account in accounts
        }

        now = utcnow()
        queued = 0
        skipped = 0
        for lead_id in lead_ids:
            enrollment = existing.get(lead_id)
            if enrollment is not None:
                if enrollment.status == ENROLL_SENDING:
                    skipped += 1
                    continue
                if (
                    enrollment.status == ENROLL_PENDING
                    and enrollment.current_step != step_position
                ):
                    # Лид уже стоит в очереди на другой шаг — не перезаписываем.
                    skipped += 1
                    continue

            account = _pick_distribution_account(accounts, capacities, loads)
            capacities[account.id] = capacities.get(account.id, 0) - 1
            loads[account.id] = loads.get(account.id, 0) + 1

            if enrollment is None:
                db.add(
                    Enrollment(
                        campaign_id=campaign.id,
                        lead_id=lead_id,
                        status=ENROLL_PENDING,
                        current_step=step_position,
                        account_id=account.id,
                        account_ids_json=json.dumps([item.id for item in accounts]),
                        next_run_at=now,
                    )
                )
            else:
                enrollment.status = ENROLL_PENDING
                enrollment.current_step = step_position
                enrollment.account_id = account.id
                enrollment.account_ids_json = json.dumps([item.id for item in accounts])
                enrollment.next_run_at = now
                enrollment.attempts = 0
                enrollment.stopped_reason = None
            queued += 1

        if queued:
            campaign.status = CAMPAIGN_ACTIVE
        db.commit()

        result = QueueResult(
            campaign_id=campaign.id,
            campaign_name=campaign.name,
            step_position=step_position,
            queued=queued,
            skipped=skipped,
            total=total,
            accounts=[f"#{account.id} {account.label}" for account in accounts],
            available_today=available_today(campaign.id, unique_account_ids),
        )

    # Очередь уже создана — включаем отправку, даже если её выключали.
    if result.queued:
        from .store import set_many

        set_many({"autosend_enabled": "1"})
        log_event(
            "broadcast",
            f"Рассылка #{campaign_id}, шаг {step_position}: в очередь {result.queued}, пропущено {result.skipped}",
        )
    return result


def stop_queue(campaign_id: int) -> int:
    """Остановить ожидающие отправки рассылки. Уже отправленные не трогаем."""
    with SessionLocal() as db:
        campaign = db.get(Campaign, campaign_id)
        if campaign is None:
            return 0
        count = (
            db.query(Enrollment)
            .filter(
                Enrollment.campaign_id == campaign_id,
                Enrollment.status == ENROLL_PENDING,
            )
            .update(
                {
                    Enrollment.status: ENROLL_STOPPED,
                    Enrollment.next_run_at: None,
                    Enrollment.stopped_reason: "очередь остановлена",
                },
                synchronize_session=False,
            )
        )
        campaign.status = CAMPAIGN_PAUSED
        db.commit()
    log_event("broadcast", f"Рассылка #{campaign_id}: очередь остановлена ({count})")
    return int(count or 0)


def queue_pending(campaign_id: int) -> int:
    with SessionLocal() as db:
        return (
            db.scalar(
                select(func.count(Enrollment.id)).where(
                    Enrollment.campaign_id == campaign_id,
                    Enrollment.status == ENROLL_PENDING,
                )
            )
            or 0
        )
