"""Клиент OpenAI-совместимого API.

Ошибки возвращаются значением, а не исключением: диалог не должен падать
из-за одного таймаута, но и отправлять выдуманный ответ при сбое нельзя.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass

import httpx

from ..config import settings

log = logging.getLogger("provod.ai")

RETRY_STATUSES = {429, 500, 502, 503, 504}
RETRY_DELAYS = (1.0, 2.5)


@dataclass(frozen=True)
class AICredentials:
    """Набор параметров OpenAI-совместимого API."""

    base_url: str
    api_key: str
    model: str
    timeout: float = 45.0
    temperature: float = 0.85


def default_credentials() -> AICredentials:
    return AICredentials(
        base_url=settings.ai_base_url,
        api_key=settings.ai_api_key,
        model=settings.ai_model,
        timeout=settings.ai_timeout,
        temperature=settings.ai_temperature,
    )


@dataclass(frozen=True)
class AIResult:
    ok: bool
    text: str = ""
    error: str = ""

    def as_json(self) -> dict | None:
        """Разбирает ответ модели как JSON. None — если это не объект."""
        raw = (self.text or "").strip()
        if raw.startswith("```"):
            raw = raw.strip("`")
            if raw.startswith("json"):
                raw = raw[4:]
            raw = raw.strip()
        start = raw.find("{")
        end = raw.rfind("}")
        if start < 0 or end <= start:
            return None
        try:
            value = json.loads(raw[start : end + 1])
        except (TypeError, ValueError):
            return None
        return value if isinstance(value, dict) else None


def configured() -> bool:
    return bool(settings.ai_api_key.strip())


def configured_with(credentials: AICredentials) -> bool:
    """Проверка ключа для конкретного контура (например, прогрева)."""
    return bool((credentials.api_key or "").strip())


def _message_text(message: dict) -> str:
    """Текст ответа: строка, список частей или объект с text."""
    content = message.get("content")
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, dict) and isinstance(content.get("text"), str):
        return content["text"].strip()
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
        return "\n".join(parts).strip()
    return ""


@dataclass(frozen=True)
class AICheck:
    """Результат проверки связи с моделью для кнопки в панели."""

    ok: bool
    ms: int
    model: str
    text: str = ""
    error: str = ""


async def check(
    timeout: float = 25.0, credentials: AICredentials | None = None
) -> AICheck:
    """Короткий запрос к модели: отвечает ли она вообще."""
    creds = credentials or default_credentials()
    model = creds.model
    ready = configured() if credentials is None else configured_with(creds)
    if not ready:
        return AICheck(False, 0, model, error="API-ключ не задан")

    started = time.monotonic()
    try:
        result = await asyncio.wait_for(
            complete(
                [{"role": "user", "content": "Hi"}],
                temperature=0,
                max_tokens=256,
                credentials=creds,
            ),
            timeout=timeout,
        )
    except asyncio.TimeoutError:
        elapsed = int((time.monotonic() - started) * 1000)
        return AICheck(
            False, elapsed, model, error=f"таймаут {timeout:.0f} с — модель не ответила"
        )
    except Exception as exc:  # noqa: BLE001
        elapsed = int((time.monotonic() - started) * 1000)
        return AICheck(False, elapsed, model, error=f"{type(exc).__name__}: {exc}")

    elapsed = int((time.monotonic() - started) * 1000)
    return AICheck(
        result.ok,
        elapsed,
        model,
        text=result.text[:200],
        error=result.error[:300],
    )


async def complete(
    messages: list[dict],
    *,
    model: str | None = None,
    temperature: float | None = None,
    json_mode: bool = False,
    max_tokens: int = 600,
    credentials: AICredentials | None = None,
) -> AIResult:
    creds = credentials or default_credentials()
    if not configured_with(creds):
        return AIResult(False, error="API-ключ не задан")

    url = creds.base_url.rstrip("/") + "/chat/completions"
    payload: dict = {
        "model": model or creds.model,
        "messages": messages,
        "temperature": creds.temperature if temperature is None else temperature,
        "max_tokens": max_tokens,
    }
    if json_mode:
        payload["response_format"] = {"type": "json_object"}

    headers = {
        "Authorization": f"Bearer {creds.api_key.strip()}",
        "Content-Type": "application/json",
    }

    last_error = ""
    attempt = 0
    token_escalated = False
    async with httpx.AsyncClient(timeout=creds.timeout) as client:
        while attempt < len(RETRY_DELAYS) + 1:
            try:
                response = await client.post(url, headers=headers, json=payload)
            except httpx.HTTPError as exc:
                last_error = f"{type(exc).__name__}: {exc}"
            else:
                # Часть OpenAI-совместимых серверов не умеет response_format.
                # Повторяем тот же запрос без него — JSON всё равно просим в промпте.
                if (
                    response.status_code == 400
                    and payload.get("response_format") is not None
                ):
                    payload.pop("response_format", None)
                    continue
                if response.status_code == 200:
                    try:
                        data = response.json()
                        choice = data["choices"][0]
                        message = choice.get("message") or {}
                        content = _message_text(message)
                        if not content and isinstance(choice.get("text"), str):
                            content = choice["text"].strip()
                        reasoning = (
                            message.get("reasoning_content")
                            or message.get("reasoning")
                            or ""
                        )
                        finish = choice.get("finish_reason") or ""
                    except (ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
                        last_error = f"неожиданный ответ API: {exc}"
                    else:
                        if content:
                            return AIResult(True, text=content)
                        # Reasoning-модели иногда тратят весь лимит на размышления
                        # и оставляют content пустым. Это не сбой сети — покажем
                        # причину, чтобы было понятно, что увеличить.
                        if isinstance(reasoning, str) and reasoning.strip():
                            last_error = (
                                f"модель вернула только reasoning "
                                f"(finish_reason={finish or '—'}); увеличьте max_tokens"
                            )
                        else:
                            last_error = (
                                f"пустой ответ модели "
                                f"(finish_reason={finish or '—'})"
                            )
                        log.warning(
                            "AI вернул пустой ответ: %s, поля message=%s",
                            last_error,
                            sorted(message.keys()),
                        )
                        # Некоторые прокси принимают response_format, но с ним
                        # отдают пустой content. Один раз пробуем без него.
                        if payload.get("response_format") is not None:
                            payload.pop("response_format", None)
                            log.warning("AI: повтор без response_format")
                            continue
                        # Обрезанный по лимиту ответ тоже повторяем с запасом.
                        if finish == "length" and not token_escalated:
                            token_escalated = True
                            payload["max_tokens"] = min(
                                int(payload.get("max_tokens") or 600) * 2, 4000
                            )
                            log.warning(
                                "AI: ответ обрезан, повтор с max_tokens=%s",
                                payload["max_tokens"],
                            )
                            continue
                        # Пустой ответ не лечится повтором того же запроса —
                        # возвращаем сразу, чтобы вызывающий код успел взять шаблон.
                        return AIResult(False, error=last_error)
                else:
                    snippet = (response.text or "")[:300]
                    last_error = f"HTTP {response.status_code}: {snippet}"
                    if response.status_code not in RETRY_STATUSES:
                        log.warning("AI отказал без повтора: %s", last_error)
                        return AIResult(False, error=last_error)

            attempt += 1
            if attempt < len(RETRY_DELAYS) + 1:
                await asyncio.sleep(RETRY_DELAYS[min(attempt - 1, len(RETRY_DELAYS) - 1)])

    log.warning("AI недоступен после повторов: %s", last_error)
    return AIResult(False, error=last_error)
