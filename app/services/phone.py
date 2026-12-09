from __future__ import annotations

import re

import phonenumbers
from phonenumbers import NumberParseException, PhoneNumberFormat

from ..config import settings


def _clean(raw: object) -> str:
    value = str(raw or "").strip()
    value = value.replace("\u00a0", " ").replace("(", "").replace(")", "")
    value = value.replace("-", "").replace(" ", "")
    value = re.sub(r"[^\d+]", "", value)
    return value


def normalize_phone(raw: object, region: str | None = None) -> str | None:
    """Normalize a phone number to E.164 (+79991234567) or return None."""
    cleaned = _clean(raw)
    if not cleaned:
        return None

    if cleaned.startswith("00"):
        cleaned = "+" + cleaned[2:]

    region = (region or settings.default_region).upper()

    # Типичная российская запись: 8XXXXXXXXXX -> +7XXXXXXXXXX
    digits = re.sub(r"\D", "", cleaned)
    if not cleaned.startswith("+") and region == "RU" and len(digits) == 11 and digits.startswith("8"):
        cleaned = "+7" + digits[1:]
    elif not cleaned.startswith("+") and region == "RU" and len(digits) == 10:
        cleaned = "+7" + digits

    parsed = None
    if cleaned.startswith("+"):
        try:
            parsed = phonenumbers.parse(cleaned, None)
        except NumberParseException:
            return None
    else:
        # Сначала пробуем локальный формат выбранной страны: так находятся
        # номера без международного префикса (US 212..., UK 020...).
        try:
            parsed = phonenumbers.parse(cleaned, region)
        except NumberParseException:
            parsed = None
        if parsed is None or not phonenumbers.is_valid_number(parsed):
            # Затем — как международный номер без плюса (4420..., 1212...).
            try:
                parsed = phonenumbers.parse("+" + cleaned, None)
            except NumberParseException:
                return None

    if not phonenumbers.is_possible_number(parsed):
        return None
    if not phonenumbers.is_valid_number(parsed):
        return None

    return phonenumbers.format_number(parsed, PhoneNumberFormat.E164)


def digits_only(phone: str) -> str:
    """Цифры номера без плюса — для внутренних ключей и ссылок."""
    return re.sub(r"\D", "", phone or "")

