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


def test_fetch_stops_reading_at_byte_limit(monkeypatch):
    import httpx
    from app.services import site_reader

    read = []
    closed = []

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            for index in range(1000):
                read.append(index)
                yield ("я" * (32 * 1024)).encode("utf-8")

        async def aclose(self):
            closed.append(True)

    async def public(_host):
        return True

    async def request(_request):
        return httpx.Response(200, headers={"content-type": "text/html; charset=utf-8"}, stream=Body())

    async def fetch():
        async with httpx.AsyncClient(transport=httpx.MockTransport(request)) as client:
            return await site_reader._fetch(client, "https://example.com/")

    monkeypatch.setattr(site_reader, "_public_host", public)
    result = asyncio.run(fetch())
    assert result is not None
    assert len(result[1].encode("utf-8")) <= site_reader.MAX_HTML_BYTES
    assert len(read) == (site_reader.MAX_HTML_BYTES + 65535) // 65536
    assert closed == [True]


def test_fetch_checks_redirect_host_before_request(monkeypatch):
    import httpx
    from app.services import site_reader

    requested = []

    async def public(host):
        return host == "example.com"

    async def request(request):
        requested.append(str(request.url))
        return httpx.Response(302, headers={"location": "http://127.0.0.1/secret"})

    async def fetch():
        async with httpx.AsyncClient(transport=httpx.MockTransport(request)) as client:
            return await site_reader._fetch(client, "https://example.com/")

    monkeypatch.setattr(site_reader, "_public_host", public)
    import pytest
    with pytest.raises(ValueError, match="публичным"):
        asyncio.run(fetch())
    assert requested == ["https://example.com/"]
