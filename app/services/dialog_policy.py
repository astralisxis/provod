"""Редактируемые инструкции диалога; читаются заново перед каждым ответом."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping

from .store import all_settings

MAX_INSTRUCTION_LENGTH = 12000

DEFAULT_PROMPT = (
    "Ты — автоматический помощник, который ведёт переписку в Telegram по нашему "
    "объявлению или предложению. Пойми нашу роль из отправленного текста и "
    "пояснения автора. Если человек пришёл из группы, отвечай от лица автора "
    "объявления. Помоги собеседнику разобраться в предложении и уточнить заявку. "
    "Факты бери из отправленного шаблона, контекста и известной переписки."
)

DEFAULT_STEPS = (
    "1. Прочитай последнее сообщение и историю. Сначала ответь на вопрос "
    "собеседника по известным фактам.\n"
    "2. Если цель обращения непонятна или не относится к объявлению, "
    "уточни её без навязывания предложения.\n"
    "3. По одному уточняй недостающие параметры заявки. Не спрашивай снова "
    "то, что собеседник уже сообщил.\n"
    "4. Опубликованную цену или курс называй как условие объявления. "
    "Сам вопрос об указанном курсе не требует передачи оператору: ответь по "
    "объявлению и продолжи уточнение заявки. Не подтверждай сделку или "
    "неизвестную текущую актуальность.\n"
    "5. Если нужен неизвестный факт, подтверждение условий или человек просит "
    "оператора, кратко объясни передачу и передай диалог оператору."
)

DEFAULT_BEHAVIOR = (
    "Пиши спокойно и по делу, короткими естественными сообщениями. "
    "Используй язык шаблона, а если он неизвестен — язык собеседника. "
    "Не здоровайся повторно. Не больше одного нового вопроса в сообщении. "
    "Не выдумывай товары, цены, суммы, сети, реквизиты или сроки. "
    "Контекст автора объясняет смысл объявления; например, запись "
    "«0.48 - 1$» означает курс 0,48 за 1$, а не диапазон. "
    "Не обещай оплату или завершённую сделку. Не проси пароли, коды или seed-фразу."
)

_DEFAULTS = {
    "ai_dialog_prompt": DEFAULT_PROMPT,
    "ai_dialog_steps": DEFAULT_STEPS,
    "ai_dialog_behavior": DEFAULT_BEHAVIOR,
}


def form_values(store: Mapping[str, str]) -> dict[str, str]:
    """Пустое поле означает стандартный текст, неизвестный режим — встроенный."""
    values = {
        key: (store.get(key, "").strip() or default)[:MAX_INSTRUCTION_LENGTH]
        for key, default in _DEFAULTS.items()
    }
    values["ai_dialog_mode"] = (
        "custom" if store.get("ai_dialog_mode") == "custom" else "builtin"
    )
    return values


@dataclass(frozen=True)
class DialogPolicy:
    mode: str
    prompt: str
    steps: str
    behavior: str


def get_policy() -> DialogPolicy:
    values = form_values(all_settings())
    return DialogPolicy(
        mode=values["ai_dialog_mode"],
        prompt=values["ai_dialog_prompt"],
        steps=values["ai_dialog_steps"],
        behavior=values["ai_dialog_behavior"],
    )
