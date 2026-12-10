"""Чтение сайта лида: HTML в текст плюс обход каталога.

Сеть — внешняя граница, поэтому всё здесь возвращает значения, а не падает.
Запросы ограничены по времени, размеру и числу страниц; внутренние адреса
(loopback, private, link-local) не запрашиваются.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import re
import socket
from dataclasses import dataclass
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse, urlunparse

import httpx

log = logging.getLogger("provod.site")

MAX_HTML_BYTES = 600_000
MAX_PAGES = 3
MAX_REDIRECTS = 4
TIMEOUT_SECONDS = 12.0
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

CATALOG_HINTS = (
    "catalog",
    "catalogue",
    "shop",
    "store",
    "product",
    "price",
    "каталог",
    "товар",
    "услуг",
    "магазин",
    "прайс",
)

_URL_RE = re.compile(
    r"(?<![@\w.-])"
    r"((?:https?://)?(?:www\.)?(?:[a-zа-яё0-9](?:[a-zа-яё0-9-]{0,61}[a-zа-яё0-9])?\.)+"
    r"[a-zа-яё]{2,24}(?::\d{2,5})?(?:/[^\s<>\"'«»]*)?)",
    re.IGNORECASE,
)

_BLOCK_TAGS = {
    "address",
    "article",
    "aside",
    "blockquote",
    "br",
    "dd",
    "div",
    "dl",
    "dt",
    "figcaption",
    "footer",
    "form",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "header",
    "hr",
    "li",
    "main",
    "nav",
    "ol",
    "p",
    "pre",
    "section",
    "table",
    "td",
    "th",
    "tr",
    "ul",
}

_SKIP_TAGS = {"script", "style", "noscript", "svg", "template", "iframe", "canvas"}


@dataclass(frozen=True)
class SiteContent:
    ok: bool
    url: str = ""
    title: str = ""
    text: str = ""
    pages: tuple[str, ...] = ()
    error: str = ""


class _PageParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip = 0
        self._in_title = False
        self._title: list[str] = []
        self._parts: list[str] = []
        self._links: list[tuple[str, str]] = []
        self._href: str | None = None
        self._anchor: list[str] = []

    def handle_starttag(self, tag: str, attrs) -> None:  # noqa: ANN001
        tag = tag.lower()
        if tag in _SKIP_TAGS:
            self._skip += 1
            return
        if tag == "title":
            self._in_title = True
        elif tag == "a":
            values = dict(attrs)
            href = (values.get("href") or "").strip()
            if href:
                self._href = href
                self._anchor = []
        if tag in _BLOCK_TAGS:
            self._parts.append("\n")

    def handle_startendtag(self, tag: str, attrs) -> None:  # noqa: ANN001
        if tag.lower() in _BLOCK_TAGS:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in _SKIP_TAGS:
            if self._skip:
                self._skip -= 1
            return
        if tag == "title":
            self._in_title = False
        elif tag == "a" and self._href:
            self._links.append((self._href, " ".join(self._anchor).strip()))
            self._href = None
            self._anchor = []
        if tag in _BLOCK_TAGS:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self._title.append(data)
            return
        if self._skip:
            return
        self._parts.append(data)
        if self._href is not None:
            self._anchor.append(data)

    @property
    def title(self) -> str:
        return _squash(" ".join(self._title))

    @property
    def text(self) -> str:
        raw = "".join(self._parts).replace("\xa0", " ")
        lines = [_squash(line) for line in raw.splitlines()]
        return "\n".join(line for line in lines if line)

    @property
    def links(self) -> list[tuple[str, str]]:
        return self._links


def _squash(value: str) -> str:
    return " ".join((value or "").split())


def normalize_url(raw: str) -> str | None:
    value = (raw or "").strip().strip("<>\"'«».,;:!?)]}")
    if not value:
        return None
    if not re.match(r"^https?://", value, re.IGNORECASE):
        value = "https://" + value.lstrip("/")
    try:
        parsed = urlparse(value)
    except ValueError:
        return None
    if parsed.scheme.lower() not in {"http", "https"}:
        return None
    host = (parsed.hostname or "").lower()
    if not host or "." not in host or " " in host:
        return None
    return urlunparse(
        (
            parsed.scheme.lower(),
            parsed.netloc.lower(),
            parsed.path or "/",
            parsed.params,
            parsed.query,
            "",
        )
    )


def extract_url(text: str) -> str | None:
    for match in _URL_RE.finditer(text or ""):
        candidate = match.group(1).rstrip(".,;:!?)]}>\"'«»")
        url = normalize_url(candidate)
        if url:
            return url
    return None


def _is_public_host(host: str) -> bool:
    try:
        addresses = socket.getaddrinfo(host, None)
    except socket.gaierror:
        return False
    for info in addresses:
        try:
            address = ipaddress.ip_address(info[4][0])
        except ValueError:
            return False
        if not address.is_global:
            return False
    return True


async def _public_host(host: str) -> bool:
    return await asyncio.to_thread(_is_public_host, host)


async def _fetch(client: httpx.AsyncClient, url: str) -> tuple[str, str] | None:
    current = url
    for _ in range(MAX_REDIRECTS + 1):
        parsed = urlparse(current)
        host = parsed.hostname or ""
        if not await _public_host(host):
            raise ValueError(f"адрес {host} не является публичным")

        async with client.stream("GET", current, follow_redirects=False) as response:
            if response.is_redirect:
                location = response.headers.get("location", "")
                if not location:
                    return None
                current = urljoin(current, location)
                continue
            if response.status_code != 200:
                return None
            content_type = response.headers.get("content-type", "").lower()
            if content_type and "html" not in content_type and "text" not in content_type:
                return None
            body = bytearray()
            async for chunk in response.aiter_bytes(chunk_size=64 * 1024):
                body.extend(chunk[: MAX_HTML_BYTES - len(body)])
                if len(body) >= MAX_HTML_BYTES:
                    break
            text = body.decode(response.encoding or "utf-8", errors="replace")
            return str(response.url), text
    raise ValueError("слишком много редиректов")


def _parse(html: str) -> _PageParser:
    parser = _PageParser()
    try:
        parser.feed(html)
        parser.close()
    except Exception:  # noqa: BLE001 - битый HTML не должен ронять чтение
        log.debug("HTML разобран частично", exc_info=True)
    return parser


def _catalog_links(base: str, parser: _PageParser) -> list[str]:
    base_host = (urlparse(base).hostname or "").lower()
    found: list[str] = []
    for href, anchor in parser.links:
        if not href or href.startswith(("mailto:", "tel:", "javascript:", "#")):
            continue
        absolute = urljoin(base, href)
        parsed = urlparse(absolute)
        if (parsed.hostname or "").lower() != base_host:
            continue
        if parsed.path in {"", "/"}:
            continue
        haystack = (parsed.path + " " + anchor).lower()
        if not any(hint in haystack for hint in CATALOG_HINTS):
            continue
        clean = normalize_url(absolute)
        if clean and clean not in found:
            found.append(clean)
        if len(found) >= MAX_PAGES - 1:
            break
    return found


async def read_site(
    raw_url: str, limit: int = 12000, follow_catalog: bool = True
) -> SiteContent:
    url = normalize_url(raw_url)
    if url is None:
        return SiteContent(False, error="не похоже на адрес сайта")

    headers = {"User-Agent": USER_AGENT, "Accept-Language": "ru,en;q=0.8"}
    try:
        async with httpx.AsyncClient(
            timeout=TIMEOUT_SECONDS,
            follow_redirects=False,
            headers=headers,
        ) as client:
            first = await _fetch(client, url)
            if first is None:
                return SiteContent(False, url=url, error="сайт не отдал HTML")

            final_url, html = first
            parser = _parse(html)
            texts = [parser.text]
            pages = [final_url]

            if follow_catalog:
                for extra in _catalog_links(final_url, parser):
                    if sum(len(item) for item in texts) >= limit:
                        break
                    try:
                        page = await _fetch(client, extra)
                    except (httpx.HTTPError, ValueError):
                        log.debug("Каталожная страница не прочитана: %s", extra, exc_info=True)
                        continue
                    if page is None:
                        continue
                    pages.append(page[0])
                    texts.append(_parse(page[1]).text)
    except (httpx.HTTPError, ValueError, OSError) as exc:
        log.info("Сайт не прочитан (%s): %s", url, exc)
        return SiteContent(False, url=url, error=f"{type(exc).__name__}: {exc}")

    text = "\n\n".join(texts)
    text = text[:limit]
    if len(text) < 50:
        return SiteContent(False, url=final_url, error="на сайте нет читаемого текста")

    title = parser.title or urlparse(final_url).hostname or final_url
    return SiteContent(True, url=final_url, title=title, text=text, pages=tuple(pages))
