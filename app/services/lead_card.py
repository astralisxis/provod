"""Карточка лида: что за бизнес, что продаёт, на каком языке говорить.

Карточка строится один раз после чтения сайта и дальше подмешивается в каждый
запрос к модели. Это единственный источник фактов о продавце: модель не должна
придумывать товары и цены, которых нет в карточке.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import asdict, dataclass, field

from ..config import settings
from . import ai
from .site_reader import SiteContent

log = logging.getLogger("provod.card")

MAX_PRODUCTS = 8
FIELD_LIMIT = 300


@dataclass
class LeadCard:
    business: str = ""
    niche: str = ""
    language: str = ""
    currency: str = ""
    summary: str = ""
    products: list[dict] = field(default_factory=list)
    picked_product: str = ""
    picked_price: str = ""
    contact_name: str = ""
    tone: str = ""
    site_url: str = ""

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False)

    @classmethod
    def from_json(cls, raw: str | None) -> "LeadCard | None":
        if not raw:
            return None
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        products = data.get("products")
        if not isinstance(products, list):
            products = []
        return cls(
            business=_text(data.get("business")),
            niche=_text(data.get("niche")),
            language=_text(data.get("language"))[:16],
            currency=_text(data.get("currency"))[:16],
            summary=_text(data.get("summary")),
            products=[item for item in products if isinstance(item, dict)][:MAX_PRODUCTS],
            picked_product=_text(data.get("picked_product")),
            picked_price=_text(data.get("picked_price")),
            contact_name=_text(data.get("contact_name")),
            tone=_text(data.get("tone")),
            site_url=_text(data.get("site_url")),
        )

    def prompt_block(self) -> str:
        products = "; ".join(
            f"{_text(item.get('name'))} — {_text(item.get('price')) or 'цена не указана'}"
            for item in self.products[:MAX_PRODUCTS]
        )
        return (
            f"Бизнес: {self.business or 'неизвестно'}\n"
            f"Ниша: {self.niche or 'неизвестно'}\n"
            f"Язык сайта: {self.language or 'неизвестен'}\n"
            f"Валюта: {self.currency or 'неизвестна'}\n"
            f"О чём сайт: {self.summary or 'нет описания'}\n"
            f"Товары: {products or 'каталог не найден'}\n"
            f"Выбранный товар: {self.picked_product or 'не выбран'}\n"
            f"Цена выбранного: {self.picked_price or 'не указана'}\n"
            f"Контакт: {self.contact_name or 'не указан'}\n"
            f"Манера общения: {self.tone or 'обычная'}"
        )


def _text(value: object, limit: int = FIELD_LIMIT) -> str:
    if value is None:
        return ""
    return " ".join(str(value).split())[:limit]


_CYRILLIC = re.compile(r"[а-яё]")
_UKRAINIAN = re.compile(r"[іїєґ]")
_CZECH = re.compile(r"[ěščřžůťďň]")
_SLOVAK = re.compile(r"[ľĺŕô]")
_POLISH = re.compile(r"[ąćęłńóśźż]")
_GERMAN = re.compile(r"[äöüß]")


def detect_language(text: str) -> str:
    """Грубое определение языка по алфавиту и диакритике.

    Нужно только как страховка: если модель не собрала карточку, мы всё равно
    должны ответить продавцу на его языке, а не по-русски.
    """
    value = (text or "").lower()
    if not value:
        return ""
    if _UKRAINIAN.search(value):
        return "uk"
    if _CYRILLIC.search(value):
        return "ru"
    if _CZECH.search(value):
        return "cs"
    if _SLOVAK.search(value):
        return "sk"
    if _POLISH.search(value):
        return "pl"
    if _GERMAN.search(value):
        return "de"
    return "en"


def _fold(card: LeadCard) -> LeadCard:
    card.business = card.business[:200]
    card.niche = card.niche[:120]
    card.summary = _text(card.summary, 500)
    card.picked_product = card.picked_product[:200]
    card.picked_price = card.picked_price[:80]
    card.contact_name = card.contact_name[:120]
    card.tone = card.tone[:120]
    return card


_GENERIC_NAV = (
    "o nás",
    "o nas",
    "about",
    "kontakt",
    "contact",
    "prodejn",
    "obchodní podmínky",
    "obchodni podminky",
    "terms",
    "privacy",
    "b2b",
    "velkoobchod",
    "přihlásit",
    "prihlasit",
    "login",
    "hledat",
    "search",
    "košík",
    "kosik",
    "cart",
    "oblíbené",
    "porovnat",
    "zpět",
    "doprava",
    "shipping",
    "platba",
    "payment",
    "reklamace",
    "cookie",
    "souhlas",
    "nastavení",
    "můj účet",
    "newsletter",
    "blog",
    "články",
    "clanky",
    "akce",
    "značky",
    "znacky",
    "brands",
    "zboží",
    "zbozi",
    "sortiment",
    "doplňky",
    "doplnky",
    "vybavení",
    "vybaveni",
    "potřeby",
    "potreby",
    "kolekce",
    "dárky",
    "novinky",
    "kategorie",
    "menu",
    "vyhledávání",
    "registrace",
    "napište",
    "napiste",
    "pište",
    "piste",
    "e-mail",
    "email",
    "kdykoliv",
    "kdykoli",
    "volejte",
    "tel.",
    "telefon",
    "mobil",
    "adresa",
    "otevřeno",
    "otevírací",
    "oteviraci",
    "pondělí",
    "pondeli",
    "sídlo",
    "sidlo",
    "ičo",
    "ico",
    "dič",
    "dic",
    "dle ",
    "nebo",
    "jsme tu",
    "máte dotaz",
    "pro vás",
    "pro vas",
    "czk",
    "eur",
    "huf",
    "pln",
    "česky",
    "cesky",
    "english",
    "slovenčina",
    "slovencina",
    "magyar",
    "polski",
    "italiano",
)


def _nav_products(text: str) -> list[dict]:
    """Товары из меню сайта — страховка, когда модель не вернула JSON.

    Названия берём только из коротких строк-пунктов меню, без цен и
    выдумывания: лучше показать «Autopotahy univerzální», чем просить
    продавца перечислить весь каталог.
    """
    items: list[str] = []
    for raw in (text or "").splitlines():
        line = " ".join(raw.split())
        if not 4 <= len(line) <= 60:
            continue
        if any(char.isdigit() for char in line):
            continue
        low = line.lower()
        if "@" in line or "http" in low or "www." in low or " - " in line:
            continue
        if any(char in line for char in "/|•·+"):
            continue
        if line[-1] in ".,:;!?…":
            continue
        words = line.split()
        if not 2 <= len(words) <= 5:
            continue
        if not any(char.islower() for char in line):
            continue
        if any(part in low for part in _GENERIC_NAV):
            continue
        if line not in items:
            items.append(line)
    return [{"name": name, "price": ""} for name in items[:MAX_PRODUCTS]]


def _prose(text: str) -> str:
    """Первые связные предложения сайта: меню и заголовки в описание не идут."""
    parts: list[str] = []
    for raw in (text or "").splitlines():
        line = " ".join(raw.split())
        if len(line) < 40 or len(line.split()) < 7:
            continue
        if line.count(" ") > 40:
            continue
        low = line.lower()
        if any(part in low for part in _GENERIC_NAV):
            continue
        parts.append(line)
        if sum(len(part) for part in parts) > 400:
            break
    return _text(" ".join(parts), 500)


def _heuristic(site: SiteContent) -> LeadCard:
    """Страховка, если модель вернула не JSON: без выдуманных цен."""
    products = _nav_products(site.text)
    return LeadCard(
        business=site.title[:200],
        summary=_prose(site.text) or site.title[:200],
        products=products,
        picked_product=products[0]["name"] if products else "",
        site_url=site.url,
        language=detect_language(site.text),
    )


def card_from_template(body: str, title: str = "") -> LeadCard:
    """Карточка из текста шаблона, когда сайта нет.

    Шаблон — это то, что мы сами предложили продавцу, поэтому он и есть
    источник фактов: бизнес, предложение, рамки сделки. Ничего не
    выдумываем, просто разбираем текст на поля.
    """
    text = _text(body, 2000)
    language = detect_language(text)
    return LeadCard(
        business=_text(title, 200) or _text(text, 120),
        niche="",
        language=language,
        summary=_text(text, 600),
        products=[],
        picked_product="",
        picked_price="",
        contact_name="",
        tone="",
    )


async def build_card(site: SiteContent) -> tuple[LeadCard | None, str]:
    messages = [
        {
            "role": "system",
            "content": (
                "Ты аналитик сайтов. По тексту собери карточку продавца для частного "
                "покупателя. Верни только JSON-объект:\n"
                "{\n"
                '  "business": "название",\n'
                '  "niche": "чем занимается",\n'
                '  "language": "код языка сайта, например ru/en/es",\n'
                '  "currency": "валюта цен",\n'
                '  "summary": "1-2 предложения о бизнесе",\n'
                '  "products": [{"name": "товар", "price": "цена как на сайте"}],\n'
                '  "picked_product": "один товар, который реально заказать",\n'
                '  "picked_price": "его цена",\n'
                '  "contact_name": "имя человека, если указано",\n'
                '  "tone": "деловая/простая/премиальная манера"\n'
                "}\n"
                "Не выдумывай товары, цены, имена и валюту. Если данных нет — "
                "пустая строка или пустой список. picked_product выбирай только "
                "из списка products."
            ),
        },
        {
            "role": "user",
            "content": (
                f"Сайт: {site.url}\n"
                f"Заголовок: {site.title}\n\n"
                f"{site.text[: settings.ai_max_site_chars]}"
            ),
        },
    ]

    result = await ai.complete(
        messages,
        model=settings.ai_model_cheap,
        temperature=0.1,
        json_mode=True,
        max_tokens=1200,
    )
    data = result.as_json() if result.ok else None

    if data is None:
        # Один повтор с коротким текстом и жёсткой схемой: дешёвые модели
        # иногда отвечают прозой или пустотой на длинный запрос.
        log.warning(
            "Карточка: повторный запрос (первый ответ: %s)",
            result.error or "не JSON",
        )
        short_messages = [
            {
                "role": "system",
                "content": (
                    "Верни только JSON без пояснений и markdown. Схема: "
                    '{"business":"", "niche":"", "language":"", "currency":"", '
                    '"summary":"", "products":[{"name":"","price":""}], '
                    '"picked_product":"", "picked_price":"", "contact_name":"", '
                    '"tone":""}'
                ),
            },
            {
                "role": "user",
                "content": (
                    f"Сайт: {site.url}\nЗаголовок: {site.title}\n\n"
                    f"{site.text[:6000]}"
                ),
            },
        ]
        result = await ai.complete(
            short_messages,
            model=settings.ai_model_cheap,
            temperature=0.0,
            json_mode=True,
            max_tokens=1200,
        )
        data = result.as_json() if result.ok else None

    if data is None:
        log.warning("Карточка: модель вернула не JSON, беру заголовок сайта")
        return _fold(_heuristic(site)), ""

    card = LeadCard.from_json(json.dumps(data, ensure_ascii=False))
    if card is None:
        return _fold(_heuristic(site)), ""

    card.site_url = site.url
    if not card.business:
        card.business = site.title[:200]
    if not card.summary:
        card.summary = _text(site.text, 500)
    if not card.language:
        card.language = detect_language(site.text)
    products = []
    for item in card.products:
        name = _text(item.get("name"), 120)
        if not name:
            continue
        products.append({"name": name, "price": _text(item.get("price"), 80)})
    card.products = products[:MAX_PRODUCTS]
    if card.products and not any(
        card.picked_product.lower() == item["name"].lower() for item in card.products
    ):
        card.picked_product = card.products[0]["name"]
        card.picked_price = card.products[0]["price"]
    return _fold(card), ""
