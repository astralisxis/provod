"""ИИ-помощник для профилей: генерация данных и оценка гармонии."""

from __future__ import annotations

import asyncio
import base64
import io
import logging
import random
import re
from pathlib import Path
from typing import Any

from ..config import settings
from . import ai

log = logging.getLogger("provod.profile_ai")

USERNAME_RE = re.compile(r"^[a-z][a-z0-9_]{4,31}$")
_CYRILLIC_RE = re.compile(r"[\u0400-\u04FF]")

DEFAULT_LANGUAGE = "en"

# Языки, на которых ИИ может собрать профиль. Ключ хранится в ProfilePack.language.
PROFILE_LANGUAGES: dict[str, str] = {
    "en": "English",
    "ru": "Русский",
    "uk": "Українська",
    "cs": "Čeština",
    "sk": "Slovenčina",
    "pl": "Polski",
    "de": "Deutsch",
    "es": "Español",
}

_LANGUAGE_PROMPT: dict[str, str] = {
    "en": "английском",
    "ru": "русском",
    "uk": "украинском",
    "cs": "чешском",
    "sk": "словацком",
    "pl": "польском",
    "de": "немецком",
    "es": "испанском",
}

# Какие имена уместны для выбранного языка. Для английского явно запрещаем
# русские имена: иначе модель предлагает «Ivan Petrov» для американца.
_NAME_STYLE: dict[str, str] = {
    "en": "типичное американское или британское",
    "ru": "типичное русское",
    "uk": "типичное украинское",
    "cs": "типичное чешское",
    "sk": "типичное словацкое",
    "pl": "типичное польское",
    "de": "типичное немецкое",
    "es": "типичное испанское",
}


def normalize_language(value: Any) -> str:
    code = str(value or "").strip().lower()[:2]
    return code if code in PROFILE_LANGUAGES else DEFAULT_LANGUAGE


def language_label(value: Any) -> str:
    return PROFILE_LANGUAGES[normalize_language(value)]


def language_prompt(value: Any) -> str:
    return _LANGUAGE_PROMPT[normalize_language(value)]


def _clean_username(value: Any) -> str:
    text = str(value or "").strip().lstrip("@").lower()
    text = re.sub(r"[^a-z0-9_]", "", text)
    if len(text) > 32:
        text = text[:32]
    return text


def _clean_text(value: Any, limit: int) -> str:
    text = " ".join(str(value or "").replace("\n", " ").split())
    return text[:limit].strip()


def _clean_name(value: Any, limit: int = 80) -> str:
    text = " ".join(str(value or "").replace("\n", " ").split())
    return text[:limit].strip()


# Частые русские/славянские имена латиницей. Модель иногда предлагает
# «Dmitry Volkov» для английского профиля — такие пары отсекаем.
_SLAVIC_FIRST_NAMES = {
    "ivan", "dmitry", "dmitri", "sergey", "sergei", "alexei", "alexey",
    "andrei", "andrey", "nikolai", "nikolay", "vladimir", "vladislav",
    "maksim", "maxim", "artem", "artyom", "yuri", "yuriy", "pavel", "oleg",
    "igor", "denis", "anton", "egor", "kirill", "mikhail", "pyotr", "petr",
    "semyon", "stepan", "boris", "gleb", "timur", "ruslan", "ilya",
    "natasha", "tatiana", "tatyana", "ekaterina", "katya", "olga", "irina",
    "anastasia", "nastya", "svetlana", "yelena", "galina", "lyudmila",
}
_SLAVIC_LAST_NAMES = {
    "ivanov", "petrov", "smirnov", "kuznetsov", "popov", "vasiliev",
    "vasilyev", "sokolov", "mikhailov", "novikov", "morozov", "volkov",
    "solovyov", "soloviev", "lebedev", "kozlov", "semenov", "pavlov",
    "fedorov", "orlov", "andreev", "nikolaev", "makarov", "zakharov",
    "zaitsev", "kuzmin", "dmitriev", "kiselev", "stepanov", "egorov",
    "ivanova", "petrova", "smirnova", "kuznetsova", "popova", "sokolova",
}


def _looks_slavic_name(first: str, last: str) -> bool:
    head = (first or "").strip().lower()
    tail = (last or "").strip().lower()
    if head not in _SLAVIC_FIRST_NAMES:
        return False
    if tail in _SLAVIC_LAST_NAMES:
        return True
    return bool(re.search(r"(ov|ev|in|sky|skaya|enko)$", tail))


def _pack_context(pack: Any, photo_count: int, hints: str = "") -> str:
    return (
        f"Имя: {pack.first_name or '—'}\n"
        f"Фамилия: {pack.last_name or '—'}\n"
        f"Текущий username: {pack.username or '—'}\n"
        f"Текущее описание: {pack.bio or '—'}\n"
        f"Подпись к истории: {pack.story_caption or '—'}\n"
        f"Язык профиля: {language_label(getattr(pack, 'language', DEFAULT_LANGUAGE))}\n"
        f"Количество фото в паке: {photo_count}\n"
        + (f"Пожелания владельца: {hints}\n" if hints else "")
    )


async def generate_fields(
    pack: Any,
    photo_count: int,
    hints: str = "",
    username_checker: Any = None,
) -> dict[str, Any]:
    """Генерирует имя/фамилию (если пусты), username, описание и подпись.

    ``username_checker`` — необязательная async-функция, которая получает
    username и возвращает ``True`` (свободен), ``False`` (занят) или ``None``
    (проверить не удалось). Занятые варианты ИИ не сохраняет.
    """
    if not ai.configured():
        return {"ok": False, "error": "API-ключ ИИ не задан в настройках"}

    language = normalize_language(getattr(pack, "language", DEFAULT_LANGUAGE))
    lang_label = language_label(language)
    lang_prompt = language_prompt(language)
    name_style = _NAME_STYLE[language]
    name_alphabet = "кириллицей" if language in ("ru", "uk") else "латиницей"
    system = (
        "Ты помогаешь собрать естественный, живой профиль Telegram для "
        "обычного человека. Пиши без канцелярита, без спама, без рекламы и "
        f"без лишних эмодзи. Тексты профиля — на {lang_prompt} языке "
        f"({lang_label}). Отвечай строго JSON-объектом."
    )
    first = _clean_name(getattr(pack, "first_name", ""))
    last = _clean_name(getattr(pack, "last_name", ""))
    generated_name = not first or not last
    requirements = (
        "Заполни профиль Telegram.\n\n"
        f"{_pack_context(pack, photo_count, hints)}\n"
        "Требования:\n"
        "- first_name: если имя уже задано — верни его без изменений; если "
        f"пусто — придумай {name_style} имя.\n"
        "- last_name: если фамилия уже задана — верни её без изменений; если "
        f"пусто — придумай {name_style} фамилию.\n"
        f"- Имя и фамилия пишутся {name_alphabet} и должны соответствовать "
        "языку профиля. Не используй русские или славянские имена, если "
        "язык профиля не русский и не украинский.\n"
        "- username: латиница, 5–32 символа, начинается с буквы, можно цифры "
        "и подчёркивания, без @. Не делай вид, что это бренд.\n"
        f"- bio: до 70 символов, на {lang_prompt} языке, одна короткая фраза "
        "о человеке; без ссылок.\n"
        f"- story_caption: до 90 символов, на {lang_prompt} языке, живая "
        "подпись к первой истории; не рекламная.\n"
        "Верни JSON: {\"first_name\": \"...\", \"last_name\": \"...\", "
        "\"username\": \"...\", \"bio\": \"...\", \"story_caption\": \"...\"}"
    )

    taken: list[str] = []
    last_error = ""
    last_fields: dict[str, Any] | None = None
    checked: bool | None = None

    for attempt in range(3):
        extra = ""
        if taken:
            extra = (
                "\n- Эти username уже заняты, придумай другой: "
                + ", ".join(taken[-5:])
                + ".\n"
            )
        elif attempt and last_error:
            extra = f"\n- {last_error}.\n"
        result = await ai.complete(
            [
                {"role": "system", "content": system},
                {"role": "user", "content": requirements + extra},
            ],
            json_mode=True,
            temperature=0.9,
            max_tokens=450,
        )
        if not result.ok:
            return {"ok": False, "error": result.error}
        data = result.as_json() or {}
        fields = {
            "first_name": first or _clean_name(data.get("first_name")),
            "last_name": last or _clean_name(data.get("last_name")),
            "username": _clean_username(data.get("username")),
            "bio": _clean_text(data.get("bio"), 70),
            "story_caption": _clean_text(data.get("story_caption"), 90),
        }
        if not fields["username"]:
            last_error = "username не должен быть пустым"
            continue
        if not fields["first_name"] and not fields["last_name"]:
            last_error = "имя и фамилия не должны быть пустыми"
            continue
        if generated_name and language not in ("ru", "uk"):
            full_name = f"{fields['first_name']} {fields['last_name']}"
            if _CYRILLIC_RE.search(full_name):
                last_error = "имя и фамилия должны быть латиницей, без кириллицы"
                continue
            if _looks_slavic_name(fields["first_name"], fields["last_name"]):
                last_error = (
                    "имя и фамилия должны соответствовать языку профиля — "
                    "без русских и славянских имён"
                )
                continue

        last_fields = fields
        if username_checker is not None:
            try:
                checked = await username_checker(fields["username"])
            except Exception as exc:  # noqa: BLE001
                log.info("Не удалось проверить username: %s", exc)
                checked = None
            if checked is False:
                taken.append(fields["username"])
                continue
        return {
            "ok": True,
            "fields": fields,
            "username_checked": checked,
            "raw": result.text[:1000],
        }

    # ИИ несколько раз предложил занятые имена. Добавляем цифры к последнему
    # варианту — так username остаётся похожим на человеческий.
    if last_fields is not None and taken and username_checker is not None:
        base = _clean_username(last_fields["username"]) or "user"
        for _ in range(6):
            suffix = str(random.randint(10, 9999))
            candidate = (base[: 32 - len(suffix)] + suffix).lstrip("_")
            if not candidate or not candidate[0].isalpha():
                candidate = "user" + suffix
            try:
                free = await username_checker(candidate)
            except Exception:  # noqa: BLE001
                free = None
            if free is not False:
                last_fields["username"] = candidate
                return {
                    "ok": True,
                    "fields": last_fields,
                    "username_checked": free,
                    "raw": "",
                }

    if last_fields is None:
        return {
            "ok": False,
            "error": last_error
            or "ИИ не придумал имя и фамилию, попробуйте ещё раз",
        }
    return {
        "ok": False,
        "error": "Не удалось подобрать свободный username, попробуйте ещё раз",
    }


def _image_data_urls(paths: list[Path], *, limit: int = 4, max_side: int = 512) -> list[str]:
    try:
        from PIL import Image
    except Exception:  # noqa: BLE001
        return []
    urls: list[str] = []
    for path in paths[:limit]:
        try:
            with Image.open(path) as image:
                image = image.convert("RGB")
                image.thumbnail((max_side, max_side))
                buffer = io.BytesIO()
                image.save(buffer, format="JPEG", quality=72)
            encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
            urls.append(f"data:image/jpeg;base64,{encoded}")
        except Exception:  # noqa: BLE001
            log.debug("Не удалось подготовить фото %s для ИИ", path, exc_info=True)
    return urls


def _parse_check(data: dict[str, Any]) -> dict[str, Any]:
    try:
        score = int(data.get("score"))
    except (TypeError, ValueError):
        score = None
    if score is not None:
        score = max(0, min(100, score))
    issues = data.get("issues")
    if isinstance(issues, list):
        issues = "; ".join(str(item) for item in issues if item)
    return {
        "score": score,
        "verdict": str(data.get("verdict") or "").strip()[:1200],
        "issues": str(issues or "").strip()[:1200],
    }


async def check_harmony(
    pack: Any, photo_paths: list[Path], photo_count: int | None = None
) -> dict[str, Any]:
    """Оценивает, насколько фото, имя и описание выглядят одним человеком."""
    if not ai.configured():
        return {"ok": False, "error": "API-ключ ИИ не задан в настройках"}

    count = photo_count if photo_count is not None else len(photo_paths)
    system = (
        "Ты оцениваешь гармоничность профиля Telegram. Смотри на фото, имя, "
        "фамилию, описание и подпись к истории. Профиль должен выглядеть как "
        "один реальный человек, а не набор случайных данных. Отвечай строго "
        "JSON-объектом на русском."
    )
    prompt = (
        "Оцени профиль по шкале 0–100, где 100 — полностью гармонично.\n\n"
        f"{_pack_context(pack, count)}\n"
        "Учитывай: сочетаются ли фото между собой (возраст, стиль, качество), "
        "подходит ли имя и описание к внешности, нет ли противоречий.\n"
        "Верни JSON: {\"score\": 0-100, \"verdict\": \"краткий вывод\", "
        "\"issues\": [\"что не так\"], \"suggestions\": [\"что исправить\"]}"
    )

    urls = []
    if settings.tg_profile_vision:
        urls = await asyncio.to_thread(_image_data_urls, photo_paths)
    messages: list[dict]
    if urls:
        content: list[dict] = [{"type": "text", "text": prompt}]
        content.extend(
            {"type": "image_url", "image_url": {"url": url}} for url in urls
        )
        messages = [
            {"role": "system", "content": system},
            {"role": "user", "content": content},
        ]
    else:
        messages = [
            {"role": "system", "content": system},
            {"role": "user", "content": prompt},
        ]

    result = await ai.complete(
        messages, json_mode=True, temperature=0.4, max_tokens=700
    )
    # Модель без vision может ответить 400 — повторяем без картинок.
    if not result.ok and urls:
        log.info("ИИ не принял фото (%s), повторяю текстом", result.error[:160])
        result = await ai.complete(
            [
                {"role": "system", "content": system},
                {"role": "user", "content": prompt},
            ],
            json_mode=True,
            temperature=0.4,
            max_tokens=700,
        )
    if not result.ok:
        return {"ok": False, "error": result.error}
    data = result.as_json()
    if not data:
        return {"ok": False, "error": "ИИ вернул ответ не в формате JSON"}
    parsed = _parse_check(data)
    if parsed["score"] is None:
        return {"ok": False, "error": "ИИ не указал оценку гармонии"}
    return {"ok": True, **parsed, "raw": result.text[:1200]}
