from __future__ import annotations

import asyncio

from app.services.site_reader import _PageParser, _parse, extract_url, normalize_url, read_site


def test_extract_url_from_plain_text():
    assert extract_url("вот наш сайт: example.com, посмотрите") == "https://example.com/"
    assert (
        extract_url("https://Example.COM/shop?x=1.")
        == "https://example.com/shop?x=1"
    )


def test_extract_url_ignores_email_and_plain_text():
    assert extract_url("пишите на ivan@mail.ru") is None
    assert extract_url("цена 10.000 рублей") is None
    assert extract_url("никаких ссылок") is None


def test_normalize_url_rejects_non_http():
    assert normalize_url("ftp://example.com") is None
    assert normalize_url("localhost") is None
    assert normalize_url("http://127.0.0.1") == "http://127.0.0.1/"


def test_parser_drops_scripts_and_keeps_title():
    html = (
        "<html><head><title> Магазин  техники </title>"
        "<script>alert(1)</script></head>"
        "<body><h1>Ноутбуки</h1><p>Цена 1200 USD</p></body></html>"
    )
    parser = _parse(html)
    assert parser.title == "Магазин техники"
    assert "Ноутбуки" in parser.text
    assert "1200 USD" in parser.text
    assert "alert" not in parser.text


def test_catalog_link_detection():
    parser = _PageParser()
    parser.feed(
        '<a href="/catalog">Каталог</a>'
        '<a href="/about">О нас</a>'
        '<a href="https://other.example/catalog">Чужой</a>'
    )
    assert parser.links[0][0] == "/catalog"


def test_read_site_rejects_private_host():
    result = asyncio.run(read_site("http://127.0.0.1:8000"))
    assert result.ok is False
    assert "публичн" in result.error
