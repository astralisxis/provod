"""Сохраняемый чат симулятора: настоящий сценарий, отдельная история и доставка."""

from __future__ import annotations

import json
import uuid
from dataclasses import asdict, fields
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select, update

from ..config import settings
from ..db import SessionLocal
from ..models import (
    AiTestChat, DIALOG_AWAITING_SITE, DIALOG_MODE_BUYER,
    DIALOG_MODE_GROUP_SELLER, DIALOG_NEGOTIATING, DIALOG_OPERATOR,
    DIALOG_SKIPPED, Template,
)
from ..utils import utcnow
from . import ai, ai_dialog, lead_card

STAGE_LABELS = {
    "awaiting_site": "Начало диалога",
    "negotiating": "Обсуждение заявки",
    "payment": "Обсуждение оплаты",
    "awaiting_amount": "Уточнение суммы",
    "awaiting_wallet": "Уточнение реквизитов",
    "operator": "Передано оператору",
    "skipped": "Диалог завершён",
}
MAX_MESSAGES = 200
MAX_TEXT = 2000


class ChatError(Exception):
    def __init__(self, message: str, status: int = 400, chat: dict | None = None):
        super().__init__(message)
        self.status = status
        self.chat = chat


def _encode_state(dialog: ai_dialog.Dialog, receipts: list[dict] | None = None) -> str:
    state = asdict(dialog)
    if receipts:
        state["_request_receipts"] = receipts
    return json.dumps(state, ensure_ascii=False, default=lambda value: value.isoformat())


def _request_receipts(row: AiTestChat) -> list[dict]:
    receipts = json.loads(row.state_json).get("_request_receipts", [])
    # Сохраняем повторяемость для чатов, созданных до появления полного списка.
    if row.last_request_id and not any(item["id"] == row.last_request_id for item in receipts):
        receipts.append({"id": row.last_request_id, "text": row.last_request_text})
    return receipts


def _decode_state(raw: str) -> ai_dialog.Dialog:
    data = json.loads(raw)
    for key in ("last_ai_at", "state_updated_at"):
        if data.get(key):
            data[key] = datetime.fromisoformat(data[key])
    names = {item.name for item in fields(ai_dialog.Dialog)}
    return ai_dialog.Dialog(**{key: value for key, value in data.items() if key in names})


def _initial_dialog(row: AiTestChat) -> ai_dialog.Dialog:
    group = row.dialog_mode == DIALOG_MODE_GROUP_SELLER
    return ai_dialog.Dialog(
        lead_id=0, state_id=0, phone="simulation", name="Тестовый клиент", account_id=0,
        stage=DIALOG_NEGOTIATING if group else DIALOG_AWAITING_SITE,
        template_id=row.template_id, template_body=row.body,
        template_ai_context=row.ai_context, template_lang=row.lang, lang=row.lang,
        dialog_mode=row.dialog_mode, group_title="Тестовая группа" if group else "",
        transcript=[{"role": "seller" if group else "buyer", "text": row.body[:2000]}],
    )


def _snapshot(row: AiTestChat) -> dict[str, Any]:
    state = json.loads(row.state_json)
    return {
        "id": row.id, "title": row.title, "template_id": row.template_id,
        "body": row.body, "ai_context": row.ai_context, "lang": row.lang,
        "dialog_mode": row.dialog_mode, "stage": state["stage"],
        "stage_label": STAGE_LABELS.get(state["stage"], state["stage"]),
        "handoff_reason": state.get("skip_reason", ""),
        "ai_messages": state.get("ai_messages", 0), "revision": row.revision,
        "messages": json.loads(row.history_json), "busy": bool(row.busy_token) and not _available(row),
        "last_request_id": row.last_request_id,
        "completed_request_ids": [item["id"] for item in _request_receipts(row)],
        "updated_at": row.updated_at.isoformat(),
    }


def _row(db, chat_id: str) -> AiTestChat:
    row = db.get(AiTestChat, chat_id)
    if row is None:
        raise ChatError("Тестовый чат не найден", 404)
    return row


def get_chat(chat_id: str) -> dict:
    with SessionLocal() as db:
        return _snapshot(_row(db, chat_id))


def list_chats(limit: int = 30) -> list[dict]:
    with SessionLocal() as db:
        rows = db.scalars(select(AiTestChat).order_by(AiTestChat.updated_at.desc()).limit(limit)).all()
        return [
            {key: snapshot[key] for key in ("id", "title", "updated_at", "stage")}
            for snapshot in map(_snapshot, rows)
        ]


def create_chat(
    *, template_id: int | None = None, body: str | None = None,
    ai_context: str | None = None, lang: str = "", dialog_mode: str = DIALOG_MODE_GROUP_SELLER,
) -> dict:
    if dialog_mode not in (DIALOG_MODE_GROUP_SELLER, DIALOG_MODE_BUYER):
        raise ChatError("Выберите тип тестового диалога", 422)
    with SessionLocal() as db:
        template = db.get(Template, template_id) if template_id else None
        if template_id and template is None:
            raise ChatError("Шаблон не найден", 404)
        offer = (body if body is not None else template.body if template else "").strip()
        context = (ai_context if ai_context is not None else (template.ai_context or "") if template else "").strip()
        if not offer or len(offer) > 4000:
            raise ChatError("Введите текст объявления: от 1 до 4000 символов", 422)
        if len(context) > 4000 or len(lang) > 16:
            raise ChatError("Контекст — до 4000 символов, код языка — до 16", 422)
        row = AiTestChat(
            id=str(uuid.uuid4()), title=(template.name if template else "Тест объявления")[:160],
            template_id=template_id, body=offer, ai_context=context,
            lang=lang.strip() or lead_card.detect_language(offer) or "",
            dialog_mode=dialog_mode, revision=0,
            history_json=json.dumps([{"role": "offer", "text": offer}], ensure_ascii=False),
            state_json="{}",
        )
        row.state_json = _encode_state(_initial_dialog(row))
        db.add(row)
        db.commit()
        return _snapshot(row)


def _available(row: AiTestChat) -> bool:
    # Устаревший захват после остановки процесса не блокирует тест навсегда.
    timeout = max(900, settings.ai_timeout * 12)
    return not row.busy_token or not row.busy_at or row.busy_at < utcnow() - timedelta(seconds=timeout)


def reset_chat(chat_id: str, revision: int) -> dict:
    with SessionLocal() as db:
        row = _row(db, chat_id)
        if row.revision != revision or not _available(row):
            raise ChatError("Чат изменился или ИИ ещё отвечает. Обновите его и попробуйте снова.", 409, _snapshot(row))
        query = update(AiTestChat).where(AiTestChat.id == chat_id, AiTestChat.revision == revision)
        query = query.where(AiTestChat.busy_token == row.busy_token) if row.busy_token else query.where(AiTestChat.busy_token.is_(None))
        result = db.execute(query.values(
            state_json=_encode_state(_initial_dialog(row)),
            history_json=json.dumps([{"role": "offer", "text": row.body}], ensure_ascii=False),
            revision=revision + 1, last_request_id=None, last_request_text=None,
            busy_token=None, busy_at=None, updated_at=utcnow(),
        ))
        if result.rowcount != 1:
            db.rollback()
            raise ChatError("Чат уже изменён. Обновите страницу.", 409)
        db.commit()
        db.expire_all()
        return _snapshot(_row(db, chat_id))


async def send_message(chat_id: str, *, text: str, request_id: str, revision: int) -> dict:
    text = text.strip()
    if not text or len(text) > MAX_TEXT:
        raise ChatError(f"Введите сообщение: от 1 до {MAX_TEXT} символов", 422)
    try:
        request_id = str(uuid.UUID(request_id))
    except (ValueError, AttributeError):
        raise ChatError("Некорректный идентификатор сообщения. Обновите страницу.", 422) from None
    token = str(uuid.uuid4())
    with SessionLocal() as db:
        row = _row(db, chat_id)
        receipts = _request_receipts(row)
        completed = next((item for item in receipts if item["id"] == request_id), None)
        if completed is not None:
            if completed["text"] == text:
                return _snapshot(row)
            raise ChatError("Идентификатор уже использован другим сообщением", 409, _snapshot(row))
        if row.revision != revision or not _available(row):
            raise ChatError("Чат изменился или ИИ ещё отвечает. Обновите его и попробуйте снова.", 409, _snapshot(row))
        dialog = _decode_state(row.state_json)
        if dialog.stage in (DIALOG_OPERATOR, DIALOG_SKIPPED):
            raise ChatError("Этот диалог завершён. Начните заново, чтобы продолжить тест.", 409, _snapshot(row))
        if not ai.configured():
            raise ChatError("AI_API_KEY не задан — ИИ не сможет ответить", 503)
        history = json.loads(row.history_json)
        if len(history) >= MAX_MESSAGES:
            raise ChatError("История теста заполнена. Начните диалог заново.", 409, _snapshot(row))
        query = update(AiTestChat).where(AiTestChat.id == chat_id, AiTestChat.revision == revision)
        query = query.where(AiTestChat.busy_token == row.busy_token) if row.busy_token else query.where(AiTestChat.busy_token.is_(None))
        result = db.execute(query.values(busy_token=token, busy_at=utcnow()))
        if result.rowcount != 1:
            db.rollback()
            raise ChatError("ИИ уже обрабатывает сообщение. Подождите ответ.", 409)
        db.commit()
    try:
        simulated = await ai_dialog.simulate_turn(dialog, text)
        history.append({"role": "client", "text": text})
        history.extend({"role": "ai", "text": reply} for reply in simulated.replies)
        receipts.append({"id": request_id, "text": text})
        with SessionLocal() as db:
            result = db.execute(update(AiTestChat).where(
                AiTestChat.id == chat_id, AiTestChat.busy_token == token,
                AiTestChat.revision == revision,
            ).values(
                state_json=_encode_state(dialog, receipts), history_json=json.dumps(history, ensure_ascii=False),
                revision=revision + 1, last_request_id=request_id, last_request_text=text,
                busy_token=None, busy_at=None, updated_at=utcnow(),
            ))
            if result.rowcount != 1:
                db.rollback()
                raise ChatError("Диалог был изменён во время ответа. Обновите страницу.", 409)
            db.commit()
            return _snapshot(_row(db, chat_id))
    finally:
        with SessionLocal() as db:
            db.execute(update(AiTestChat).where(
                AiTestChat.id == chat_id, AiTestChat.busy_token == token,
            ).values(busy_token=None, busy_at=None))
            db.commit()
