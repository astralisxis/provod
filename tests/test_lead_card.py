from __future__ import annotations

import asyncio

from app.services import lead_card
from app.services.ai import AIResult
from app.services.site_reader import SiteContent


def test_detect_language_by_script_and_diacritics():
    assert lead_card.detect_language("Dobrý den, náš katalog najdete na stránkách") == "cs"
    assert lead_card.detect_language("Здравствуйте, вот наш сайт") == "ru"
    assert lead_card.detect_language("Вітаю, ось наш сайт") == "uk"
    assert lead_card.detect_language("Hello, here is our website") == "en"


def test_build_card_retries_when_model_returns_plain_text(monkeypatch):
    site = SiteContent(
        ok=True,
        url="https://www.cappa.cz/",
        title="CAPPA - Auto, Moto, Cyklo",
        text="Dobrý den, náš katalog najdete na našich stránkách.",
    )
    calls: list[list[dict]] = []

    async def fake_complete(messages, **_kwargs):
        calls.append(messages)
        if len(calls) == 1:
            return AIResult(True, text="Это просто текст, а не JSON")
        return AIResult(
            True,
            text=(
                '{"business": "CAPPA", "language": "cs", "currency": "Kč", '
                '"products": [{"name": "Kolo", "price": "5000 Kč"}], '
                '"picked_product": "Kolo", "picked_price": "5000 Kč"}'
            ),
        )

    monkeypatch.setattr(lead_card.ai, "complete", fake_complete)

    card, error = asyncio.run(lead_card.build_card(site))

    assert error == ""
    assert card is not None
    assert card.language == "cs"
    assert card.picked_product == "Kolo"
    assert len(calls) == 2


def test_heuristic_card_keeps_site_language(monkeypatch):
    site = SiteContent(
        ok=True,
        url="https://www.cappa.cz/",
        title="CAPPA",
        text="Dobrý den, náš katalog najdete na našich stránkách.",
    )

    async def fake_complete(_messages, **_kwargs):
        return AIResult(False, error="пустой ответ модели")

    monkeypatch.setattr(lead_card.ai, "complete", fake_complete)

    card, error = asyncio.run(lead_card.build_card(site))

    assert error == ""
    assert card is not None
    assert card.language == "cs"


def test_heuristic_card_picks_product_from_navigation(monkeypatch):
    site = SiteContent(
        ok=True,
        url="https://www.cappa.cz/",
        title="CAPPA - Auto, Moto, Cyklo",
        text=(
            "Hledat\n"
            "+420 777 33 88 22Jsme tu pro Vás 24/7\n"
            "Kontakty\n"
            "Prodejny\n"
            "Obchodní podmínky\n"
            "Autopotahy univerzální\n"
            "Potahy sedadel\n"
            "Podložky a trika\n"
            "Autopotahy Perfetto\n"
            "Dongfeng\n"
            "Dobrý den, náš katalog najdete na našich stránkách.\n"
        ),
    )

    async def fake_complete(_messages, **_kwargs):
        return AIResult(False, error="пустой ответ модели")

    monkeypatch.setattr(lead_card.ai, "complete", fake_complete)

    card, error = asyncio.run(lead_card.build_card(site))

    assert error == ""
    assert card is not None
    assert card.language == "cs"
    assert card.picked_product == "Autopotahy univerzální"
    names = [item["name"] for item in card.products]
    assert names[:3] == [
        "Autopotahy univerzální",
        "Potahy sedadel",
        "Podložky a trika",
    ]
    assert "Obchodní podmínky" not in names
