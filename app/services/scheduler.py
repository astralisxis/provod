from __future__ import annotations

import asyncio
import html
import json
import logging
import random
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select

from ..config import settings
from ..db import SessionLocal
from ..models import (
    CAMPAIGN_DONE,
    CAMPAIGN_PAUSED,
    ENROLL_DONE,
    ENROLL_FAILED,
    ENROLL_PENDING,
    ENROLL_SENDING,
    LEAD_FAILED,
    LEAD_IN_WORK,
    LEAD_NEW,
    LEAD_OPTED_OUT,
    Account,
    Campaign,
    CampaignStep,
    Enrollment,
    Lead,
    OutboundMessage,
)
from ..utils import from_local, now_local, render_template, utcnow
from .events import log_event
from .notifier import log_notifier, notifier
from .stats import today_stats
from .store import get_bool, get_setting, set_setting
from .telegram import manager

log = logging.getLogger("provod.scheduler")

TICK_SECONDS = 3


def _start_of_today_utc():
    local = now_local().replace(hour=0, minute=0, second=0, microsecond=0)
    return from_local(local)


def _tomorrow_utc():
    local = now_local().replace(hour=0, minute=5, second=0, microsecond=0) + timedelta(days=1)
    return from_local(local)


def _send_pause(campaign: Campaign | None) -> float:
    """Случайная пауза между сообщениями одного аккаунта."""
    if campaign is None:
        return 0.0
    low = max(0, int(campaign.jitter_min or 0))
    high = max(low, int(campaign.jitter_max or 0))
    if high <= 0:
        return 0.0
    return random.uniform(float(low), float(high))


class Scheduler:
    def __init__(self) -> None:
        self._digest_checked_minute: int | None = None

    async def run(self) -> None:
        log.info("Планировщик запущен")
        with SessionLocal() as db:
            db.query(Enrollment).filter(Enrollment.status == ENROLL_SENDING).update(
                {Enrollment.status: ENROLL_PENDING}
            )
            db.commit()

        while True:
            try:
                await self.tick()
                await self.maybe_digest()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception("Ошибка в планировщике")
            await asyncio.sleep(TICK_SECONDS)

    async def tick(self) -> None:
        if not get_bool("autosend_enabled", True):
            return
        now = utcnow()
        with SessionLocal() as db:
            due_ids = list(
                db.scalars(
                    select(Enrollment.id)
                    .where(
                        Enrollment.status == ENROLL_PENDING,
                        Enrollment.next_run_at.is_not(None),
                        Enrollment.next_run_at <= now,
                    )
                    .order_by(Enrollment.next_run_at)
                    .limit(15)
                ).all()
            )
        for enrollment_id in due_ids:
            try:
                await self.process(enrollment_id)
            except Exception:  # noqa: BLE001
                log.exception("Не удалось обработать зачисление #%s", enrollment_id)

    # ------------------------------------------------------------------ #
    # Выбор аккаунта
    # ------------------------------------------------------------------ #
    def _account_loads(self, db, account_ids: list[int]) -> dict[int, int]:
        if not account_ids:
            return {}
        start = _start_of_today_utc()
        rows = db.execute(
            select(OutboundMessage.account_id, func.count(OutboundMessage.id))
            .where(
                OutboundMessage.account_id.in_(account_ids),
                OutboundMessage.status == "sent",
                OutboundMessage.sent_at >= start,
            )
            .group_by(OutboundMessage.account_id)
        ).all()
        return {account_id: count for account_id, count in rows if account_id is not None}

    def _allowed_accounts(self, db, enrollment: Enrollment) -> list[Account]:
        accounts = list(db.scalars(select(Account).order_by(Account.id)).all())
        raw = (enrollment.account_ids_json or "").strip()
        if not raw:
            # Старые очереди не содержат выбора: их поведение сохраняется.
            return accounts
        try:
            values = json.loads(raw)
            if not isinstance(values, list):
                raise ValueError("ожидался список аккаунтов")
            allowed = {int(value) for value in values}
        except (TypeError, ValueError):
            log.warning("Некорректный пул аккаунтов у зачисления #%s", enrollment.id)
            return []
        return [account for account in accounts if account.id in allowed]

    def _pick_account(
        self, db, campaign: Campaign, enrollment: Enrollment
    ) -> Account | None:
        accounts = self._allowed_accounts(db, enrollment)
        if not accounts:
            return None

        loads = self._account_loads(db, [account.id for account in accounts])
        candidates = [
            account
            for account in accounts
            if manager.is_connected(account.id)
            and (account.daily_limit or 0) > loads.get(account.id, 0)
        ]
        if not candidates:
            return None

        return min(
            candidates,
            key=lambda account: (
                0 if account.id == enrollment.account_id else 1,
                0 if account.id == campaign.account_id else 1,
                loads.get(account.id, 0),
                account.id,
            ),
        )

    # ------------------------------------------------------------------ #
    # Отправка одного зачисления
    # ------------------------------------------------------------------ #
    async def process(self, enrollment_id: int) -> None:
        # Флаг может измениться во время предыдущей отправки в том же тике.
        if not get_bool("autosend_enabled", True):
            return
        body: str | None = None
        account_id: int | None = None
        step_position = 1

        with SessionLocal() as db:
            enrollment = db.get(Enrollment, enrollment_id)
            if enrollment is None or enrollment.status != ENROLL_PENDING:
                return
            campaign = db.get(Campaign, enrollment.campaign_id)
            lead = db.get(Lead, enrollment.lead_id)
            if campaign is None or lead is None:
                enrollment.status = ENROLL_FAILED
                enrollment.stopped_reason = "рассылка или лид удалены"
                enrollment.next_run_at = None
                db.commit()
                return
            if campaign.status in (CAMPAIGN_PAUSED, CAMPAIGN_DONE):
                return
            if lead.status == LEAD_OPTED_OUT:
                enrollment.status = ENROLL_DONE
                enrollment.stopped_reason = "лид отказался"
                enrollment.next_run_at = None
                db.commit()
                return

            step_position = enrollment.current_step
            campaign_sent_today = (
                db.scalar(
                    select(func.count(OutboundMessage.id)).where(
                        OutboundMessage.campaign_id == campaign.id,
                        OutboundMessage.status == "sent",
                        OutboundMessage.sent_at >= _start_of_today_utc(),
                    )
                )
                or 0
            )
            if (
                (campaign.daily_limit or 0) > 0
                and campaign_sent_today >= campaign.daily_limit
            ):
                enrollment.next_run_at = _tomorrow_utc()
                db.commit()
                return

            account = self._pick_account(db, campaign, enrollment)
            if account is None:
                connected = any(
                    manager.is_connected(item.id)
                    for item in self._allowed_accounts(db, enrollment)
                )
                # Нет связи — подождём пару минут. Связь есть, но лимиты
                # исчерпаны — продолжим на следующий день.
                enrollment.next_run_at = (
                    _tomorrow_utc() if connected else utcnow() + timedelta(minutes=2)
                )
                db.commit()
                return
            if enrollment.account_id != account.id:
                enrollment.account_id = account.id

            cooldown = manager.cooldown_left(account.id)
            if cooldown > 0:
                enrollment.next_run_at = datetime.fromtimestamp(
                    manager.runtime(account.id).next_allowed_at, timezone.utc
                ).replace(tzinfo=None)
                db.commit()
                return

            step = db.scalar(
                select(CampaignStep).where(
                    CampaignStep.campaign_id == campaign.id,
                    CampaignStep.position == step_position,
                )
            )
            if step is None:
                enrollment.status = ENROLL_DONE
                enrollment.stopped_reason = "шаг не найден"
                enrollment.next_run_at = None
                db.commit()
                return

            templates = list(step.mix_templates)
            if not templates and step.template is not None:
                templates = [step.template]
            if not templates:
                enrollment.status = ENROLL_FAILED
                enrollment.stopped_reason = "шаблон удалён"
                enrollment.next_run_at = None
                db.commit()
                return

            template = random.choice(templates)
            body = render_template(
                template.body, name=lead.name, phone=lead.phone, note=lead.note
            )
            enrollment.status = ENROLL_SENDING
            account_id = account.id
            db.commit()

        assert body is not None and account_id is not None

        try:
            tg_message_id = await manager.send_text(account_id, lead.phone, body)
        except Exception as exc:  # noqa: BLE001
            await self._handle_failure(enrollment_id, str(exc), body, account_id)
            return

        with SessionLocal() as db:
            enrollment = db.get(Enrollment, enrollment_id)
            if enrollment is None:
                return
            campaign = db.get(Campaign, enrollment.campaign_id)
            lead = db.get(Lead, enrollment.lead_id)
            now = utcnow()

            db.add(
                OutboundMessage(
                    enrollment_id=enrollment.id,
                    campaign_id=enrollment.campaign_id,
                    lead_id=enrollment.lead_id,
                    account_id=account_id,
                    template_id=template.id,
                    step_position=step_position,
                    body=body,
                    ai_context=(template.ai_context or "")[:4000] or None,
                    status="sent",
                    tg_message_id=tg_message_id,
                    sent_at=now,
                    delivered_at=now,
                )
            )

            # Шаг отправлен. Следующий шаг запускается вручную кнопкой,
            # автоматического продолжения по таймеру больше нет.
            enrollment.status = ENROLL_DONE
            enrollment.stopped_reason = f"шаг {step_position} отправлен"
            enrollment.next_run_at = None
            if lead is not None and lead.status == LEAD_NEW:
                lead.status = LEAD_IN_WORK
            db.commit()

        if campaign is not None:
            manager.set_cooldown(account_id, _send_pause(campaign))

        if get_bool("notify_each_send", settings.notify_each_send) and lead is not None:
            (log_notifier if log_notifier.enabled else notifier).send_bg(
                f"📤 Отправлено · <b>{html.escape(lead.name or lead.phone)}</b>\n"
                f"{html.escape(body[:400])}"
            )

    async def _handle_failure(
        self,
        enrollment_id: int,
        error: str,
        body: str = "",
        account_id: int | None = None,
    ) -> None:
        error_text = (error or "неизвестная ошибка")[:1000]
        is_not_registered = any(
            marker in error_text.lower()
            for marker in (
                "not on telegram",
                "not registered",
                "invalid number",
                "phone_not_occupied",
                "phone_unoccupied",
                "user not found",
            )
        )
        notify = False

        with SessionLocal() as db:
            enrollment = db.get(Enrollment, enrollment_id)
            if enrollment is None:
                return
            lead = db.get(Lead, enrollment.lead_id)
            if account_id is None:
                account_id = enrollment.account_id

            db.add(
                OutboundMessage(
                    enrollment_id=enrollment.id,
                    campaign_id=enrollment.campaign_id,
                    lead_id=enrollment.lead_id,
                    account_id=account_id,
                    step_position=enrollment.current_step,
                    body=body or "",
                    status="failed",
                    error=error_text,
                    sent_at=None,
                )
            )

            # Входящий ответ или ручная остановка могли изменить статус,
            # пока Telegram выполнял отправку. Ошибку сохраняем в журнале,
            # но такую очередь нельзя автоматически оживлять повтором.
            if enrollment.status not in (ENROLL_PENDING, ENROLL_SENDING):
                db.commit()
                log_event("send_error", f"Ошибка отправки: {error_text}")
                return

            if is_not_registered:
                # Telegram не нашёл адресата: дальше пробовать бессмысленно,
                # но лид остаётся в базе как рабочий контакт.
                enrollment.status = ENROLL_FAILED
                enrollment.stopped_reason = "номер недоступен в Telegram"
                enrollment.next_run_at = None
                if lead is not None:
                    lead.status = LEAD_FAILED
            else:
                enrollment.attempts = (enrollment.attempts or 0) + 1
                if enrollment.attempts >= 3:
                    enrollment.status = ENROLL_FAILED
                    enrollment.stopped_reason = error_text[:190]
                    enrollment.next_run_at = None
                    notify = True
                else:
                    enrollment.status = ENROLL_PENDING
                    enrollment.next_run_at = utcnow() + timedelta(
                        minutes=10 * enrollment.attempts
                    )
                    # Следующая попытка может уйти через другой аккаунт.
                    enrollment.account_id = None

            db.commit()

        log_event("send_error", f"Ошибка отправки: {error_text}")
        if notify:
            (log_notifier if log_notifier.enabled else notifier).send_bg(
                "⚠️ <b>Не удалось отправить сообщение</b>\n"
                f"<code>{html.escape(error_text[:500])}</code>\n"
                "Лид помечен как ошибочный после 3 попыток."
            )

    async def maybe_digest(self) -> None:
        if not get_bool("digest_enabled", True):
            return
        now = now_local()
        hour, minute = (9, 0)
        try:
            hours, minutes = (get_setting("digest_time") or settings.digest_time).split(":", 1)
            hour, minute = max(0, min(23, int(hours))), max(0, min(59, int(minutes)))
        except Exception:  # noqa: BLE001
            pass
        if now.hour * 60 + now.minute < hour * 60 + minute:
            return
        today = now.strftime("%Y-%m-%d")
        if get_setting("last_digest") == today:
            return
        set_setting("last_digest", today)

        stats = today_stats()
        text = (
            "📊 <b>Итоги дня</b>\n"
            f"Отправлено: <b>{stats['sent']}</b>\n"
            f"Доставлено: {stats['delivered']} · Прочитано: {stats['read']}\n"
            f"Ответов: <b>{stats['replies']}</b>\n"
            f"Ошибок: {stats['failed']}\n"
            f"В очереди: {stats['pending']}\n"
            f"Лидов всего: {stats['leads_total']} (в работе: {stats['leads_in_work']})"
        )
        # Дайджест — тоже лог: отправляем в отдельного бота, если он есть.
        (log_notifier if log_notifier.enabled else notifier).send_bg(text)
