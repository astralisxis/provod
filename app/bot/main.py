from __future__ import annotations

import asyncio
import html
import logging
import re
from contextlib import suppress

from sqlalchemy import func, select

from ..config import settings
from ..db import SessionLocal
from ..models import (
    CAMPAIGN_ACTIVE,
    ENROLL_PENDING,
    Account,
    Campaign,
    Enrollment,
    Lead,
    Reply,
)
from ..services import ai, ai_dialog
from ..services.broadcast import stop_queue
from ..services.stats import ai_stats, today_stats
from ..services.store import get_bool, get_int, get_setting, set_bool, set_setting
from ..services.telegram import manager

log = logging.getLogger("provod.bot")

STATUS_ICON = {
    "connected": "🟢",
    "connecting": "🟡",
    "code": "🔑",
    "password": "🔐",
    "disconnected": "⚪️",
    "error": "🔴",
}

STATUS_LABEL = {
    "connected": "подключён",
    "connecting": "подключается",
    "code": "ожидает код",
    "password": "нужен пароль 2FA",
    "disconnected": "отключён",
    "error": "ошибка",
}

CAMPAIGN_ICON = {
    "active": "🟢",
    "paused": "⏸",
    "draft": "📝",
    "done": "✅",
}

DIALOG_ICON = {
    "awaiting_site": "⏳",
    "negotiating": "💬",
    "payment": "💳",
    "awaiting_amount": "💰",
    "awaiting_wallet": "🧾",
    "operator": "🙋",
    "skipped": "🚫",
}

DIALOG_LABEL = {
    "awaiting_site": "ждёт сайт",
    "negotiating": "торг",
    "payment": "оплата",
    "awaiting_amount": "ждёт сумму",
    "awaiting_wallet": "ждёт реквизиты",
    "operator": "у оператора",
    "skipped": "пропущен",
}

TOGGLES = {
    "autosend": ("autosend_enabled", "Отправка разрешена", True),
    "notify": ("notify_each_send", "Уведомление о каждой отправке", settings.notify_each_send),
    "digest": ("digest_enabled", "Ежедневный дайджест", True),
    "autopause": ("autopause_on_reply", "Пауза рассылки после ответа", True),
    "ai": ("ai_enabled", "ИИ ведёт диалог", settings.ai_enabled),
}


def _bar(value: int, total: int, width: int = 10) -> str:
    total = max(total, 1)
    filled = max(0, min(width, round(value / total * width)))
    return "▰" * filled + "▱" * (width - filled)


def _short(text: str, limit: int = 60) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _build_router():
    from aiogram import F, Router
    from aiogram.filters import BaseFilter, Command
    from aiogram.types import (
        CallbackQuery,
        InlineKeyboardButton,
        InlineKeyboardMarkup,
        Message,
    )

    class IsAdmin(BaseFilter):
        async def __call__(self, event) -> bool:  # noqa: ANN001
            user = getattr(event, "from_user", None)
            return bool(user and user.id in settings.admin_ids)

    router = Router()
    router.message.filter(IsAdmin())
    router.callback_query.filter(IsAdmin())

    # ---------------------------------------------------------------- keyboards
    def main_keyboard() -> "InlineKeyboardMarkup":
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text="📊 Статистика", callback_data="menu:stats"),
                    InlineKeyboardButton(text="📣 Рассылки", callback_data="menu:campaigns"),
                ],
                [
                    InlineKeyboardButton(text="📱 Аккаунты", callback_data="menu:accounts"),
                    InlineKeyboardButton(text="🕒 Очередь", callback_data="menu:queue"),
                ],
                [
                    InlineKeyboardButton(text="📬 Ответы", callback_data="menu:replies"),
                    InlineKeyboardButton(text="⚙️ Настройки", callback_data="menu:settings"),
                ],
                [
                    InlineKeyboardButton(text="🤖 ИИ-диалоги", callback_data="menu:ai"),
                ],
            ]
        )

    def back_keyboard() -> "InlineKeyboardMarkup":
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="← В меню", callback_data="menu:main")]
            ]
        )

    def campaigns_keyboard() -> "InlineKeyboardMarkup":
        rows = []
        with SessionLocal() as db:
            campaigns = db.scalars(select(Campaign).order_by(Campaign.id.desc()).limit(15)).all()
            for campaign in campaigns:
                icon = CAMPAIGN_ICON.get(campaign.status, "•")
                action = "pause" if campaign.status == CAMPAIGN_ACTIVE else "resume"
                label = f"{icon} #{campaign.id} {campaign.name[:26]}"
                rows.append(
                    [
                        InlineKeyboardButton(
                            text=label, callback_data=f"campaign:show:{campaign.id}"
                        ),
                        InlineKeyboardButton(
                            text="⏸" if action == "pause" else "▶️",
                            callback_data=f"campaign:{action}:{campaign.id}",
                        ),
                    ]
                )
        if not rows:
            rows.append([InlineKeyboardButton(text="Рассылок пока нет", callback_data="noop")])
        rows.append([InlineKeyboardButton(text="← В меню", callback_data="menu:main")])
        return InlineKeyboardMarkup(inline_keyboard=rows)

    def accounts_keyboard() -> "InlineKeyboardMarkup":
        rows = []
        with SessionLocal() as db:
            accounts = db.scalars(
                select(Account).order_by(Account.id)
            ).all()
            for account in accounts:
                icon = STATUS_ICON.get(account.status, "⚪️")
                rows.append(
                    [
                        InlineKeyboardButton(
                            text=f"{icon} #{account.id} {account.label[:22]}",
                            callback_data=f"account:status:{account.id}",
                        ),
                        InlineKeyboardButton(
                            text="🔗",
                            callback_data=f"account:connect:{account.id}",
                        ),
                    ]
                )
        if not rows:
            rows.append([InlineKeyboardButton(text="Аккаунтов пока нет", callback_data="noop")])
        rows.append([InlineKeyboardButton(text="← В меню", callback_data="menu:main")])
        return InlineKeyboardMarkup(inline_keyboard=rows)

    def settings_keyboard() -> "InlineKeyboardMarkup":
        rows = []
        for key, (store_key, label, default) in TOGGLES.items():
            enabled = get_bool(store_key, default)
            rows.append(
                [
                    InlineKeyboardButton(
                        text=f"{'✅' if enabled else '⬜'} {label}",
                        callback_data=f"set:t:{key}",
                    )
                ]
            )
        rows.append([InlineKeyboardButton(text="← В меню", callback_data="menu:main")])
        return InlineKeyboardMarkup(inline_keyboard=rows)

    def ai_keyboard(dialogs: list[dict]) -> "InlineKeyboardMarkup":
        enabled = get_bool("ai_enabled", settings.ai_enabled)
        rows = [
            [
                InlineKeyboardButton(
                    text="✅ ИИ включён — выключить"
                    if enabled
                    else "⬜ ИИ выключен — включить",
                    callback_data="ai:toggle",
                )
            ]
        ]
        for dialog in dialogs:
            if dialog["stage"] == "operator" and not dialog["operator"]:
                rows.append(
                    [
                        InlineKeyboardButton(
                            text=f"🙋 Взять: {_short(dialog['name'], 26)}",
                            callback_data=f"ai:take:{dialog['lead_id']}",
                        )
                    ]
                )
        rows.append([InlineKeyboardButton(text="🔄 Обновить", callback_data="menu:ai")])
        rows.append([InlineKeyboardButton(text="← В меню", callback_data="menu:main")])
        return InlineKeyboardMarkup(inline_keyboard=rows)

    # ---------------------------------------------------------------- renderers
    async def render_stats() -> str:
        stats = today_stats()
        total = max(stats["sent"], 1)
        return (
            "📊 <b>Статистика за сегодня</b>\n"
            "━━━━━━━━━━━━━━━━━━\n"
            f"Отправлено     <b>{stats['sent']}</b>\n"
            f"Доставлено    {stats['delivered']}\n"
            f"Прочитано      {stats['read']}\n"
            f"Ответов         <b>{stats['replies']}</b>\n"
            f"Ошибок          {stats['failed']}\n"
            "━━━━━━━━━━━━━━━━━━\n"
            f"<code>{_bar(stats['delivered'], total)}</code> доставка\n"
            f"<code>{_bar(stats['read'], total)}</code> прочтения\n"
            f"<code>{_bar(stats['replies'], total)}</code> ответы\n"
            "━━━━━━━━━━━━━━━━━━\n"
            f"🕒 В очереди: <b>{stats['pending']}</b>\n"
            f"👤 Лидов: <b>{stats['leads_total']}</b> (в работе {stats['leads_in_work']})\n"
            f"📱 Аккаунтов online: <b>{stats['accounts_connected']}</b>"
        )

    def render_settings() -> str:
        digest_at = get_setting("digest_time") or settings.digest_time
        limit = get_int("default_daily_limit", 50)
        lines = [
            "⚙️ <b>Настройки</b>",
            "━━━━━━━━━━━━━━━━━━",
        ]
        for store_key, label, default in TOGGLES.values():
            mark = "✅" if get_bool(store_key, default) else "⬜"
            lines.append(f"{mark} {label}")
        lines += [
            "━━━━━━━━━━━━━━━━━━",
            f"🕘 Дайджест: <b>{digest_at}</b>",
            f"📈 Лимит для новых рассылок: <b>{limit}</b>/день",
            "",
            "Изменить время: <code>/digest 21:30</code>",
            "Изменить лимит: <code>/limit 80</code>",
        ]
        return "\n".join(lines)

    def render_ai(dialogs: list[dict] | None = None) -> str:
        stats = ai_stats()
        dialogs = ai_dialog.active_dialogs(5) if dialogs is None else dialogs
        enabled = get_bool("ai_enabled", settings.ai_enabled)
        lines = [
            "🤖 <b>ИИ-диалоги</b>",
            "━━━━━━━━━━━━━━━━━━",
            f"Статус: {'✅ включён' if enabled else '⬜ выключен'}",
            f"API-ключ: {'✅ задан' if ai.configured() else '❌ не задан'}",
            "━━━━━━━━━━━━━━━━━━",
            f"Всего диалогов: <b>{stats['total']}</b>",
            f"💬 В торге: <b>{stats['negotiating']}</b>",
            f"💳 На оплате: <b>{stats['payment']}</b>",
            f"🙋 У оператора: <b>{stats['operator']}</b>",
            f"⏳ Ждут сайт: <b>{stats['awaiting_site']}</b>",
            f"🚫 Пропущено: <b>{stats['skipped']}</b>",
            "━━━━━━━━━━━━━━━━━━",
            f"Сообщений ИИ: <b>{stats['messages']}</b>",
            f"Активны сегодня: <b>{stats['active_today']}</b>",
            f"Новые сегодня: <b>{stats['new_today']}</b>",
            f"Сайт прочитан: <b>{stats['with_card']}</b> из {stats['total']}",
        ]
        if stats["failed_site"]:
            lines.append(f"Сайт не открылся: <b>{stats['failed_site']}</b>")
        if dialogs:
            lines += ["", "━━━━━━━━━━━━━━━━━━", "<b>Последние диалоги:</b>"]
            for dialog in dialogs:
                icon = DIALOG_ICON.get(dialog["stage"], "•")
                label = DIALOG_LABEL.get(dialog["stage"], dialog["stage"])
                line = f"{icon} <b>{html.escape(_short(dialog['name'], 24))}</b> — {label}"
                if dialog["product"]:
                    line += f" · {html.escape(_short(dialog['product'], 26))}"
                if dialog["stage"] == "operator" and not dialog["operator"]:
                    line += " · <i>ждёт оператора</i>"
                lines.append(line)
        return "\n".join(lines)

    async def render_queue() -> str:
        with SessionLocal() as db:
            total = db.scalar(
                select(func.count(Enrollment.id)).where(Enrollment.status == ENROLL_PENDING)
            ) or 0
            rows = db.execute(
                select(Campaign.name, func.count(Enrollment.id))
                .join(Enrollment, Enrollment.campaign_id == Campaign.id)
                .where(Enrollment.status == ENROLL_PENDING)
                .group_by(Campaign.id)
                .order_by(func.count(Enrollment.id).desc())
                .limit(8)
            ).all()
        lines = ["🕒 <b>Очередь отправки</b>", "━━━━━━━━━━━━━━━━━━", f"Всего в очереди: <b>{total}</b>"]
        if rows:
            lines.append("")
            for name, count in rows:
                lines.append(f"• {html.escape(name)} — <b>{count}</b>")
        else:
            lines.append("\nОчередь пуста.")
        return "\n".join(lines)

    async def render_replies() -> str:
        with SessionLocal() as db:
            replies = db.scalars(select(Reply).order_by(Reply.id.desc()).limit(6)).all()
        if not replies:
            return "📬 <b>Ответы</b>\n\nПока никто не ответил."
        lines = ["📬 <b>Последние ответы</b>", "━━━━━━━━━━━━━━━━━━"]
        for reply in replies:
            name = reply.name or reply.phone
            lines.append(
                f"👤 <b>{html.escape(_short(name, 30))}</b> · "
                f"<code>{html.escape(reply.phone)}</code>\n"
                f"   {html.escape(_short(reply.text, 110))}"
            )
        return "\n".join(lines)

    def render_account(account: Account) -> str:
        runtime = manager.runtime(account.id)
        lines = [
            f"{STATUS_ICON.get(account.status, '⚪️')} <b>#{account.id} {html.escape(account.label)}</b>",
            "━━━━━━━━━━━━━━━━━━",
            f"Статус: <b>{STATUS_LABEL.get(account.status, account.status)}</b>",
            f"Телефон: <code>{account.phone or '—'}</code>",
            f"Прокси: <code>{html.escape(account.proxy_url) if account.proxy_url else 'нет'}</code>",
            f"Лимит/день: <b>{account.daily_limit}</b>",
        ]
        if runtime.status and runtime.status != account.status:
            lines.append(
                f"Онлайн-статус: <b>{STATUS_LABEL.get(runtime.status, runtime.status)}</b>"
            )
        if account.last_error:
            lines.append(f"Ошибка: {html.escape(account.last_error[:300])}")
        return "\n".join(lines)

    # ---------------------------------------------------------------- commands
    @router.message(Command("start", "help"))
    async def cmd_start(message: "Message") -> None:
        url = settings.public_base_url or "панель"
        text = (
            "🤖 <b>Provod</b> — управление рассылкой Telegram\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "📊 /stats — сводка за сегодня\n"
            "📣 /campaigns — рассылки и очередь\n"
            "📱 /accounts — статус аккаунтов\n"
            "🕒 /queue — очередь отправки\n"
            "📬 /replies — последние ответы лидов\n"
            "🤖 /take 12 — забрать диалог у ИИ\n"
            "↩️ /release — вернуть диалог ИИ\n"
            "⚙️ /settings — гибкие настройки\n"
            "▶️ /autosend on|off — разрешить/остановить отправку\n"
            "🕘 /digest 21:30 — время дайджеста\n"
            "📈 /limit 80 — лимит новых рассылок\n"
            "━━━━━━━━━━━━━━━━━━\n"
            f"🌐 Веб-панель: {url}"
        )
        await message.answer(text, reply_markup=main_keyboard(), disable_web_page_preview=True)

    @router.message(Command("ping"))
    async def cmd_ping(message: "Message") -> None:
        await message.answer("🏓 Pong. Бот на связи.")

    @router.message(Command("stats"))
    async def cmd_stats(message: "Message") -> None:
        await message.answer(await render_stats(), reply_markup=main_keyboard())

    @router.message(Command("campaigns"))
    async def cmd_campaigns(message: "Message") -> None:
        await message.answer("📣 <b>Рассылки</b>\nВыберите рассылку:", reply_markup=campaigns_keyboard())

    @router.message(Command("accounts"))
    async def cmd_accounts(message: "Message") -> None:
        await message.answer(
            "📱 <b>Telegram-аккаунты</b>\nНажмите на аккаунт для статуса. "
            "Вход по коду — в веб-панели: Аккаунты → карточка → «Получить код».",
            reply_markup=accounts_keyboard(),
        )

    @router.message(Command("queue"))
    async def cmd_queue(message: "Message") -> None:
        await message.answer(await render_queue(), reply_markup=main_keyboard())

    @router.message(Command("replies"))
    async def cmd_replies(message: "Message") -> None:
        await message.answer(await render_replies(), reply_markup=main_keyboard())

    @router.message(Command("settings"))
    async def cmd_settings(message: "Message") -> None:
        await message.answer(render_settings(), reply_markup=settings_keyboard())

    @router.message(Command("autosend"))
    async def cmd_autosend(message: "Message") -> None:
        parts = (message.text or "").split(maxsplit=1)
        value = parts[1].strip().lower() if len(parts) > 1 else ""
        if value in {"on", "вкл", "1", "start", "включить"}:
            set_bool("autosend_enabled", True)
            await message.answer("▶️ Отправка <b>разрешена</b>. Очередь начнёт двигаться в ближайшие секунды.")
        elif value in {"off", "выкл", "0", "stop", "остановить"}:
            set_bool("autosend_enabled", False)
            await message.answer("⏸ Отправка <b>остановлена</b>. Новые сообщения отправляться не будут.")
        else:
            current = "включена" if get_bool("autosend_enabled", True) else "остановлена"
            await message.answer(
                f"Отправка сейчас <b>{current}</b>.\n"
                "Управление: <code>/autosend on</code> или <code>/autosend off</code>"
            )

    @router.message(Command("digest"))
    async def cmd_digest(message: "Message") -> None:
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) < 2 or not re.fullmatch(r"[0-2][0-9]:[0-5][0-9]", parts[1].strip()):
            await message.answer("Укажите время в формате ЧЧ:ММ, например <code>/digest 21:30</code>")
            return
        set_setting("digest_time", parts[1].strip())
        await message.answer(f"✅ Дайджест будет приходить в <b>{parts[1].strip()}</b>")

    @router.message(Command("limit"))
    async def cmd_limit(message: "Message") -> None:
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip().isdigit():
            await message.answer("Укажите число, например <code>/limit 80</code>")
            return
        value = max(1, min(1000, int(parts[1].strip())))
        set_setting("default_daily_limit", str(value))
        await message.answer(f"✅ Лимит для новых рассылок: <b>{value}</b>/день")

    @router.message(Command("take"))
    async def cmd_take(message: "Message") -> None:
        parts = (message.text or "").split()
        if len(parts) < 2 or not parts[1].isdigit():
            await message.answer("Укажите ID лида: <code>/take 12</code>")
            return
        lead_id = int(parts[1])
        if not ai_dialog.take_dialog(lead_id, message.from_user.id):
            await message.answer("Диалог не найден.")
            return
        card, phone = ai_dialog.card_for_lead(lead_id)
        await message.answer(
            f"🙋 Диалог у вас.\n<code>{html.escape(phone)}</code>\n\n"
            f"{html.escape(card)}\n\n"
            "Пишите сюда — текст уйдёт в Telegram. <code>/release</code> — вернуть ИИ."
        )

    @router.message(Command("release"))
    async def cmd_release(message: "Message") -> None:
        state = ai_dialog.operator_dialog(message.from_user.id)
        if state is None:
            await message.answer("У вас нет активного диалога.")
            return
        ai_dialog.release_dialog(state.lead_id)
        ai_dialog.resume_dialog(state.lead_id)
        await message.answer("🤖 Диалог вернулся ИИ.")

    @router.message(Command("ai"))
    async def cmd_ai(message: "Message") -> None:
        dialogs = ai_dialog.active_dialogs(5)
        await message.answer(render_ai(dialogs), reply_markup=ai_keyboard(dialogs))

    # ---------------------------------------------------------------- callbacks
    @router.callback_query(F.data == "noop")
    async def cb_noop(callback: "CallbackQuery") -> None:
        await callback.answer()

    @router.callback_query(F.data == "menu:main")
    async def cb_main(callback: "CallbackQuery") -> None:
        await callback.answer()
        if callback.message:
            await callback.message.edit_text(
                "🤖 <b>Provod</b>\nГлавное меню:", reply_markup=main_keyboard()
            )

    @router.callback_query(F.data == "menu:stats")
    async def cb_stats(callback: "CallbackQuery") -> None:
        await callback.answer()
        if callback.message:
            await callback.message.edit_text(await render_stats(), reply_markup=main_keyboard())

    @router.callback_query(F.data == "menu:campaigns")
    async def cb_campaigns(callback: "CallbackQuery") -> None:
        await callback.answer()
        if callback.message:
            await callback.message.edit_text(
                "📣 <b>Рассылки</b>\nВыберите рассылку:", reply_markup=campaigns_keyboard()
            )

    @router.callback_query(F.data == "menu:accounts")
    async def cb_accounts(callback: "CallbackQuery") -> None:
        await callback.answer()
        if callback.message:
            await callback.message.edit_text(
                "📱 <b>Telegram-аккаунты</b>\nНажмите на аккаунт для статуса.",
                reply_markup=accounts_keyboard(),
            )

    @router.callback_query(F.data == "menu:queue")
    async def cb_queue(callback: "CallbackQuery") -> None:
        await callback.answer()
        if callback.message:
            await callback.message.edit_text(await render_queue(), reply_markup=back_keyboard())

    @router.callback_query(F.data == "menu:replies")
    async def cb_replies(callback: "CallbackQuery") -> None:
        await callback.answer()
        if callback.message:
            await callback.message.edit_text(await render_replies(), reply_markup=back_keyboard())

    @router.callback_query(F.data == "menu:settings")
    async def cb_settings(callback: "CallbackQuery") -> None:
        await callback.answer()
        if callback.message:
            await callback.message.edit_text(render_settings(), reply_markup=settings_keyboard())

    @router.callback_query(F.data == "menu:ai")
    async def cb_ai(callback: "CallbackQuery") -> None:
        await callback.answer()
        if callback.message:
            dialogs = ai_dialog.active_dialogs(5)
            await callback.message.edit_text(
                render_ai(dialogs), reply_markup=ai_keyboard(dialogs)
            )

    @router.callback_query(F.data == "ai:toggle")
    async def cb_ai_toggle(callback: "CallbackQuery") -> None:
        value = not get_bool("ai_enabled", settings.ai_enabled)
        set_bool("ai_enabled", value)
        await callback.answer("ИИ включён" if value else "ИИ выключен")
        if callback.message:
            dialogs = ai_dialog.active_dialogs(5)
            with suppress(Exception):
                await callback.message.edit_text(
                    render_ai(dialogs), reply_markup=ai_keyboard(dialogs)
                )

    @router.callback_query(F.data.startswith("set:t:"))
    async def cb_toggle(callback: "CallbackQuery") -> None:
        key = callback.data.split(":")[2]
        toggle = TOGGLES.get(key)
        if toggle is None:
            await callback.answer("Неизвестная настройка", show_alert=True)
            return
        store_key, label, default = toggle
        value = not get_bool(store_key, default)
        set_bool(store_key, value)
        await callback.answer(f"{label}: {'вкл' if value else 'выкл'}")
        if callback.message:
            with suppress(Exception):
                await callback.message.edit_text(render_settings(), reply_markup=settings_keyboard())

    @router.callback_query(F.data.startswith("campaign:show:"))
    async def cb_campaign_show(callback: "CallbackQuery") -> None:
        campaign_id = int(callback.data.split(":")[2])
        with SessionLocal() as db:
            campaign = db.get(Campaign, campaign_id)
            if campaign is None:
                await callback.answer("Рассылка не найдена", show_alert=True)
                return
            pending = db.query(Enrollment).filter(
                Enrollment.campaign_id == campaign_id, Enrollment.status == ENROLL_PENDING
            ).count()
            steps = list(campaign.steps)
            steps_info = []
            for step in steps:
                names = [template.name for template in step.mix_templates]
                if not names and step.template is not None:
                    names = [step.template.name]
                label = names[0][:18] if names else "—"
                if len(names) > 1:
                    label += f" +{len(names) - 1}"
                steps_info.append(f"{step.position} ({label})")
            steps_text = ", ".join(steps_info) or "нет"
            steps_count = len(steps_info)
            campaign_status = campaign.status
            campaign_name = campaign.name
            campaign_limit = campaign.daily_limit
            pause_min = campaign.jitter_min
            pause_max = campaign.jitter_max
        await callback.answer()
        rows = []
        if pending:
            rows.append(
                [
                    InlineKeyboardButton(
                        text=f"⏸ Остановить очередь ({pending})",
                        callback_data=f"campaign:stop:{campaign.id}",
                    )
                ]
            )
        if not get_bool("autosend_enabled", True):
            rows.append(
                [
                    InlineKeyboardButton(
                        text="▶️ Разрешить отправку",
                        callback_data=f"campaign:allow:{campaign.id}",
                    )
                ]
            )
        rows.append(
            [InlineKeyboardButton(text="← К рассылкам", callback_data="menu:campaigns")]
        )
        markup = InlineKeyboardMarkup(inline_keyboard=rows)
        if callback.message:
            await callback.message.edit_text(
                f"{CAMPAIGN_ICON.get(campaign_status, '•')} <b>#{campaign_id} {html.escape(campaign_name)}</b>\n"
                "━━━━━━━━━━━━━━━━━━\n"
                f"Статус: <b>{campaign_status}</b>\n"
                f"Шагов: {steps_count} · {html.escape(steps_text)}\n"
                f"Лимит/день: {campaign_limit}\n"
                f"Пауза: {pause_min}–{pause_max} сек\n"
                f"В очереди: <b>{pending}</b>\n"
                "━━━━━━━━━━━━━━━━━━\n"
                "Запуск шага — в панели: «Рассылки» → шаг → «Отправить».",
                reply_markup=markup,
            )

    @router.callback_query(F.data.startswith("campaign:stop:"))
    async def cb_campaign_stop(callback: "CallbackQuery") -> None:
        campaign_id = int(callback.data.split(":")[2])
        count = stop_queue(campaign_id)
        await callback.answer(f"Очередь остановлена: {count}")
        if callback.message:
            with suppress(Exception):
                await callback.message.edit_reply_markup(reply_markup=campaigns_keyboard())

    @router.callback_query(F.data.startswith("campaign:allow:"))
    async def cb_campaign_allow(callback: "CallbackQuery") -> None:
        campaign_id = int(callback.data.split(":")[2])
        with SessionLocal() as db:
            campaign = db.get(Campaign, campaign_id)
            if campaign:
                campaign.status = CAMPAIGN_ACTIVE
                db.commit()
        set_bool("autosend_enabled", True)
        await callback.answer("Отправка разрешена")
        if callback.message:
            with suppress(Exception):
                await callback.message.edit_reply_markup(reply_markup=campaigns_keyboard())

    @router.callback_query(F.data.startswith("campaign:pause:"))
    async def cb_campaign_pause(callback: "CallbackQuery") -> None:
        campaign_id = int(callback.data.split(":")[2])
        count = stop_queue(campaign_id)
        await callback.answer(f"Очередь остановлена: {count}")
        if callback.message:
            with suppress(Exception):
                await callback.message.edit_reply_markup(reply_markup=campaigns_keyboard())

    @router.callback_query(F.data.startswith("campaign:resume:"))
    async def cb_campaign_resume(callback: "CallbackQuery") -> None:
        campaign_id = int(callback.data.split(":")[2])
        with SessionLocal() as db:
            campaign = db.get(Campaign, campaign_id)
            if campaign:
                campaign.status = CAMPAIGN_ACTIVE
                db.commit()
        set_bool("autosend_enabled", True)
        await callback.answer("Отправка разрешена")
        if callback.message:
            with suppress(Exception):
                await callback.message.edit_reply_markup(reply_markup=campaigns_keyboard())

    @router.callback_query(F.data.startswith("account:status:"))
    async def cb_account_status(callback: "CallbackQuery") -> None:
        account_id = int(callback.data.split(":")[2])
        with SessionLocal() as db:
            account = db.get(Account, account_id)
        if account is None:
            await callback.answer("Аккаунт не найден", show_alert=True)
            return
        runtime = manager.runtime(account_id)
        await callback.answer()
        if callback.message is None:
            return
        markup = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="▶️ Подключить сохранённую сессию",
                        callback_data=f"account:connect:{account.id}",
                    )
                ],
                [InlineKeyboardButton(text="← К аккаунтам", callback_data="menu:accounts")],
            ]
        )
        await callback.message.answer(render_account(account), reply_markup=markup)

    @router.callback_query(F.data.startswith("account:connect:"))
    async def cb_account_connect(callback: "CallbackQuery") -> None:
        account_id = int(callback.data.split(":")[2])
        await callback.answer("Подключаю…")
        if callback.message:
            try:
                runtime = await manager.start(account_id)
            except Exception as exc:  # noqa: BLE001
                await callback.message.answer(
                    "Не удалось подключить: "
                    f"<code>{html.escape(str(exc)[:300])}</code>"
                )
                return
            if not runtime.connected:
                await callback.message.answer(
                    "Сохранённой сессии нет. Получите код в веб-панели: "
                    "Аккаунты → карточка → «Получить код»."
                )
                return
            await callback.message.answer("✅ Аккаунт подключён.")

    # ------------------------------------------------------------- ИИ-диалоги
    @router.callback_query(F.data.startswith("ai:take:"))
    async def cb_ai_take(callback: "CallbackQuery") -> None:
        lead_id = int(callback.data.split(":")[2])
        if not ai_dialog.take_dialog(lead_id, callback.from_user.id):
            await callback.answer("Диалог не найден", show_alert=True)
            return
        await callback.answer("Диалог у вас")
        card, phone = ai_dialog.card_for_lead(lead_id)
        if callback.message:
            with suppress(Exception):
                await callback.message.edit_reply_markup(
                    reply_markup=InlineKeyboardMarkup(
                        inline_keyboard=[
                            [
                                InlineKeyboardButton(
                                    text="↩️ Вернуть ИИ",
                                    callback_data=f"ai:release:{lead_id}",
                                )
                            ]
                        ]
                    )
                )
            await callback.message.answer(
                f"🙋 Диалог у вас.\n<code>{html.escape(phone)}</code>\n\n"
                f"{html.escape(card)}\n\n"
                "Пишите сюда — текст уйдёт в Telegram. <code>/release</code> — вернуть ИИ."
            )

    @router.callback_query(F.data.startswith("ai:release:"))
    async def cb_ai_release(callback: "CallbackQuery") -> None:
        lead_id = int(callback.data.split(":")[2])
        if not ai_dialog.release_dialog(lead_id):
            await callback.answer("Диалог не найден", show_alert=True)
            return
        ai_dialog.resume_dialog(lead_id)
        await callback.answer("Возвращено ИИ")
        if callback.message:
            with suppress(Exception):
                await callback.message.edit_reply_markup(reply_markup=None)

    @router.message(F.text & ~F.text.startswith("/"))
    async def on_operator_text(message: "Message") -> None:
        """Текст оператора уходит в Telegram лида, которого он взял."""
        if message.from_user is None or not message.text:
            return
        state = ai_dialog.operator_dialog(message.from_user.id)
        if state is None:
            return
        with SessionLocal() as db:
            lead = db.get(Lead, state.lead_id)
            phone = lead.phone if lead else None
        if not phone or state.account_id is None:
            await message.answer("Не нашёл номер или аккаунт для отправки.")
            return
        try:
            await manager.send_text(state.account_id, phone, message.text)
        except Exception as exc:  # noqa: BLE001
            await message.answer(f"Не отправлено: <code>{html.escape(str(exc))}</code>")
            return
        ai_dialog.append_operator_message(state.id, message.text)
        await message.answer("✅")

    return router


async def _poll(dispatcher, bot) -> None:
    try:
        await dispatcher.start_polling(bot, handle_signals=False)
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001
        log.exception("Telegram-бот остановлен из-за ошибки")


async def create_bot():
    """Возвращает (bot, task) или (None, None), если бот не настроен."""
    if not settings.telegram_bot_token:
        log.info("TELEGRAM_BOT_TOKEN не задан — бот выключен")
        return None, None
    if not settings.admin_ids:
        log.warning("TELEGRAM_ADMIN_IDS не задан — бот выключен")
        return None, None

    try:
        from aiogram import Bot, Dispatcher
        from aiogram.client.default import DefaultBotProperties
        from aiogram.enums import ParseMode
    except Exception as exc:  # noqa: BLE001
        log.error("aiogram не установлен: %s", exc)
        return None, None

    bot = Bot(
        token=settings.telegram_bot_token,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )

    # Polling и webhook взаимоисключающие. У бота мог остаться webhook
    # с прошлой настройки — тогда Telegram отвечает TelegramConflictError.
    # Удаляем webhook перед запуском polling.
    try:
        await bot.delete_webhook(drop_pending_updates=False)
        log.info("Telegram webhook удалён — работаем через polling")
    except Exception as exc:  # noqa: BLE001
        log.warning("Не удалось удалить Telegram webhook: %s", exc)

    dispatcher = Dispatcher()
    dispatcher.include_router(_build_router())
    task = asyncio.get_running_loop().create_task(_poll(dispatcher, bot))
    log.info("Telegram-бот запущен (админов: %s)", len(settings.admin_ids))
    return bot, task


async def create_log_bot():
    """Бот только для отправки логов. Polling ему не нужен."""
    token = (settings.telegram_log_bot_token or "").strip()
    if not token:
        return None
    try:
        from aiogram import Bot
        from aiogram.client.default import DefaultBotProperties
        from aiogram.enums import ParseMode
    except Exception as exc:  # noqa: BLE001
        log.error("aiogram не установлен для лог-бота: %s", exc)
        return None
    bot = Bot(
        token=token,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    log.info("Telegram-бот для логов запущен")
    return bot


async def shutdown_bot(bot, task) -> None:
    if task is not None:
        task.cancel()
        with suppress(asyncio.CancelledError, Exception):
            await task
    if bot is not None:
        with suppress(Exception):
            await bot.session.close()
