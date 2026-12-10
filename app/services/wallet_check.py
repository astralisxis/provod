"""Разбор, проверка и баланс реквизитов продавца для оплаты.

parse(text) возвращает (network, address) в нормализованном виде;
если сеть или адрес не распознаны — ("", ""). validate_address()
проверяет формат, а check_balance() асинхронно спрашивает публичный
API сети и возвращает человекочитаемый баланс.

Проверка баланса не критична для диалога: любая сетевая ошибка
возвращается как Balance(ok=False, error=...), а не выбрасывается
наружу. Поэтому оператор всё равно получит реквизиты.
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx

from ..config import settings

log = logging.getLogger("provod.wallet")

# Алиасы сетей, как их называют в переписке.
_NETWORK_ALIASES: dict[str, str] = {
    "trc20": "TRC20",
    "trx": "TRC20",
    "tron": "TRC20",
    "трон": "TRC20",
    "erc20": "ERC20",
    "eth": "ERC20",
    "ethereum": "ERC20",
    "эфир": "ERC20",
    "эфириум": "ERC20",
    "bep20": "BEP20",
    "bsc": "BEP20",
    "bnb": "BEP20",
    "bitcoin": "BTC",
    "btc": "BTC",
    "биткоин": "BTC",
    "ton": "TON",
    "тон": "TON",
    "sol": "SOL",
    "solana": "SOL",
    "солана": "SOL",
    "ltc": "LTC",
    "litecoin": "LTC",
    "xmr": "XMR",
    "monero": "XMR",
}

_B58 = re.compile(r"^[1-9A-HJ-NP-Za-km-z]+$")
_HEX = re.compile(r"^0x[0-9a-fA-F]{40}$")
_BASE64URL = re.compile(r"^[A-Za-z0-9_\-]+$")
_BECH32_BTC = re.compile(r"^bc1[0-9a-z]{11,71}$", re.IGNORECASE)
_BECH32_LTC = re.compile(r"^ltc1[0-9a-z]{11,71}$", re.IGNORECASE)


def normalize_network(value: str) -> str:
    token = (value or "").strip().lower()
    return _NETWORK_ALIASES.get(token, "")


def detect_network(address: str) -> str:
    """Определяет сеть по формату адреса, когда продавец её не назвал."""
    value = (address or "").strip()
    if value.startswith("0x") and _HEX.match(value):
        return "ERC20"
    if value.startswith("T") and len(value) == 34 and _B58.match(value):
        return "TRC20"
    if value.lower().startswith("bc1") and _BECH32_BTC.match(value):
        return "BTC"
    if value[:1] in ("1", "3") and 26 <= len(value) <= 35 and _B58.match(value):
        return "BTC"
    if value.startswith("ltc1") or (value[:1] in ("L", "M") and 26 <= len(value) <= 35 and _B58.match(value)):
        return "LTC"
    if value[:2] in ("EQ", "UQ") and 48 <= len(value) <= 50 and _BASE64URL.match(value):
        return "TON"
    if 32 <= len(value) <= 44 and _B58.match(value):
        return "SOL"
    return ""


def validate_address(network: str, address: str) -> bool:
    """Проверка формата адреса для известной сети."""
    value = (address or "").strip()
    net = (network or "").upper()
    if net == "TRC20":
        return bool(value.startswith("T") and len(value) == 34 and _B58.match(value))
    if net in ("ERC20", "BEP20"):
        return bool(_HEX.match(value))
    if net == "BTC":
        if value.lower().startswith("bc1"):
            return bool(_BECH32_BTC.match(value))
        return bool(value[:1] in ("1", "3") and 26 <= len(value) <= 35 and _B58.match(value))
    if net == "LTC":
        if value.lower().startswith("ltc1"):
            return bool(_BECH32_LTC.match(value))
        return bool(value[:1] in ("L", "M") and 26 <= len(value) <= 35 and _B58.match(value))
    if net == "TON":
        return bool(
            value[:2] in ("EQ", "UQ")
            and 48 <= len(value) <= 50
            and _BASE64URL.match(value)
        )
    if net == "XMR":
        return bool(95 <= len(value) <= 106 and _B58.match(value))
    if net == "SOL":
        return bool(32 <= len(value) <= 44 and _B58.match(value))
    return False


def parse(text: str) -> tuple[str, str]:
    """Достаёт из сообщения сеть и адрес. Возвращает ("", "") при промахе."""
    raw = (text or "")
    network = ""

    # Сеть ищем по словам; берём первое совпадение.
    for token in re.findall(r"[A-Za-zА-Яа-я0-9]+", raw):
        found = normalize_network(token)
        if found:
            network = found
            break

    candidates: list[str] = []
    candidates += re.findall(r"0x[0-9a-fA-F]{40}", raw)
    candidates += re.findall(r"(?:bc1|ltc1)[0-9a-zA-Z]{11,71}", raw)
    candidates += re.findall(r"(?:EQ|UQ)[0-9A-Za-z_\-]{44,46}", raw)
    candidates += re.findall(r"[1-9A-HJ-NP-Za-km-z]{26,44}", raw)

    address = ""
    detected = ""
    for candidate in candidates:
        detected = detect_network(candidate)
        if detected:
            address = candidate
            break
    if not address and candidates:
        address = candidates[0]

    if not network and address:
        network = detected
    if network and address and not detected:
        # Адрес не распознан по префиксу — доверяем названной сети.
        detected = network

    if not network or not address:
        return "", ""
    return network, address


def describe(network: str, address: str) -> str:
    """Короткая строка для карточки оператору."""
    ok = validate_address(network, address)
    state = "формат ок" if ok else "формат не подтверждён"
    return f"{network}: {address} ({state})"


# --------------------------------------------------------------------------- #
# Баланс через публичные API (без ключей)
# --------------------------------------------------------------------------- #

BALANCE_TIMEOUT = 8.0

_TRON_API = "https://api.trongrid.io"
_TRON_USDT = "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"
_ETH_RPC = "https://ethereum-rpc.publicnode.com"
_ETH_USDT = "0xdac17f958d2ee523a2206206994597c13d831ec7"
_BSC_RPC = "https://bsc-rpc.publicnode.com"
_BSC_USDT = "0x55d398326f99059ff775485246999027b3197955"
_SOL_RPC = "https://api.mainnet-beta.solana.com"
_SOL_USDT = "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB"
_BTC_API = "https://mempool.space"
_LTC_API = "https://litecoinspace.org"
_TON_API = "https://toncenter.com/api/v2/getAddressBalance"

_HEADERS = {
    "User-Agent": "Provod/0.1 (wallet balance check)",
    "Accept": "application/json",
}


def _retry_after_seconds(response: httpx.Response | Any) -> float | None:
    """Retry-After в секундах (или None)."""
    headers = getattr(response, "headers", None) or {}
    try:
        raw = headers.get("Retry-After")
    except Exception:  # noqa: BLE001
        return None
    if not raw:
        return None
    try:
        return max(0.0, float(str(raw).strip()))
    except (TypeError, ValueError):
        return None


def _status_code(response: Any) -> int:
    try:
        return int(getattr(response, "status_code", 200) or 200)
    except (TypeError, ValueError):
        return 200


async def _get_json(
    client: httpx.AsyncClient,
    url: str,
    *,
    params: dict | None = None,
    what: str = "баланс",
) -> Any:
    """GET с терпимостью к 429/5xx: Retry-After и экспоненциальный backoff."""
    attempts = max(1, int(settings.wallet_retries) + 1)
    base = max(0.1, float(settings.wallet_retry_base))
    last_error: Exception | None = None
    for attempt in range(attempts):
        try:
            response = await client.get(url, params=params) if params else await client.get(url)
            status = _status_code(response)
            if status in (429, 500, 502, 503, 504) and attempt + 1 < attempts:
                wait = _retry_after_seconds(response)
                if wait is None:
                    wait = min(15.0, base * (2**attempt))
                wait = min(15.0, wait)
                log.info("%s: HTTP %s, повтор через %.1f c", what, status, wait)
                await asyncio.sleep(wait)
                continue
            response.raise_for_status()
            return response.json()
        except httpx.HTTPStatusError as exc:
            last_error = exc
            status = exc.response.status_code
            if status in (429, 500, 502, 503, 504) and attempt + 1 < attempts:
                wait = _retry_after_seconds(exc.response)
                if wait is None:
                    wait = min(15.0, base * (2**attempt))
                wait = min(15.0, wait)
                log.info("%s: HTTP %s, повтор через %.1f c", what, status, wait)
                await asyncio.sleep(wait)
                continue
            raise
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            last_error = exc
            if attempt + 1 < attempts:
                wait = min(15.0, base * (2**attempt))
                log.info("%s: сетевая ошибка (%s), повтор через %.1f c", what, exc, wait)
                await asyncio.sleep(wait)
                continue
            raise
    if last_error is not None:
        raise last_error
    raise RuntimeError(f"{what}: не удалось получить ответ")


@dataclass(frozen=True)
class Balance:
    """Результат проверки баланса. ok=False — сеть/адрес не проверен."""

    network: str
    address: str
    ok: bool
    lines: tuple[str, ...] = ()
    error: str = ""

    def describe(self) -> str:
        if not self.ok:
            return f"не проверен: {self.error}" if self.error else "не проверен"
        return ", ".join(self.lines) if self.lines else "0"


def _number(raw: int | str, decimals: int) -> str:
    """Целое количество минимальных единиц → строка без хвостовых нулей."""
    try:
        value = Decimal(int(raw)) / (Decimal(10) ** decimals)
    except (ArithmeticError, TypeError, ValueError):
        return "0"
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _stats_net(stats: dict) -> int:
    return int(stats.get("funded_txo_sum") or 0) - int(stats.get("spent_txo_sum") or 0)


def _trc20_amount(items: list, contract: str) -> int:
    wanted = contract.lower()
    for item in items or []:
        if not isinstance(item, dict):
            continue
        for key, value in item.items():
            if str(key).lower() != wanted:
                continue
            try:
                return int(value)
            except (TypeError, ValueError):
                return 0
    return 0


async def _rpc(client: httpx.AsyncClient, url: str, method: str, params: list) -> object:
    response = await client.post(
        url,
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
    )
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict):
        raise ValueError("RPC вернул не JSON-объект")
    if payload.get("error"):
        error = payload["error"]
        message = error.get("message") if isinstance(error, dict) else error
        raise ValueError(f"RPC: {message}")
    return payload.get("result")


async def _tron(client: httpx.AsyncClient, address: str) -> list[str]:
    payload = await _get_json(
        client, f"{_TRON_API}/v1/accounts/{address}", what="TronGrid"
    )
    rows = (payload or {}).get("data") or []
    if not rows or not isinstance(rows[0], dict):
        raise ValueError("TronGrid не нашёл аккаунт по этому адресу")
    account = rows[0]
    trx = int(account.get("balance") or 0)
    usdt = _trc20_amount(account.get("trc20") or [], _TRON_USDT)
    return [f"{_number(trx, 6)} TRX", f"{_number(usdt, 6)} USDT"]


async def _evm(
    client: httpx.AsyncClient,
    rpc_url: str,
    address: str,
    symbol: str,
    usdt_contract: str,
    usdt_decimals: int,
) -> list[str]:
    native = await _rpc(client, rpc_url, "eth_getBalance", [address, "latest"])
    data = "0x70a08231" + address[2:].lower().rjust(64, "0")
    token = await _rpc(
        client,
        rpc_url,
        "eth_call",
        [{"to": usdt_contract, "data": data}, "latest"],
    )
    native_raw = int(native or "0x0", 16)
    token_raw = int(token or "0x0", 16)
    return [
        f"{_number(native_raw, 18)} {symbol}",
        f"{_number(token_raw, usdt_decimals)} USDT",
    ]


async def _utxo(
    client: httpx.AsyncClient, api: str, address: str, symbol: str
) -> list[str]:
    response = await client.get(f"{api}/api/address/{address}")
    response.raise_for_status()
    payload = response.json()
    stats = payload.get("chain_stats") or {}
    mempool = payload.get("mempool_stats") or {}
    sats = _stats_net(stats) + _stats_net(mempool)
    return [f"{_number(sats, 8)} {symbol}"]


async def _ton(client: httpx.AsyncClient, address: str) -> list[str]:
    response = await client.get(_TON_API, params={"address": address})
    response.raise_for_status()
    payload = response.json()
    if not payload.get("ok"):
        raise ValueError(payload.get("error") or "TON API отклонил адрес")
    return [f"{_number(int(payload.get('result') or 0), 9)} TON"]


async def _solana(client: httpx.AsyncClient, address: str) -> list[str]:
    native = await _rpc(
        client, _SOL_RPC, "getBalance", [address, {"commitment": "confirmed"}]
    )
    lamports = int((native or {}).get("value") or 0) if isinstance(native, dict) else 0

    token = await _rpc(
        client,
        _SOL_RPC,
        "getTokenAccountsByOwner",
        [
            address,
            {"mint": _SOL_USDT},
            {"encoding": "jsonParsed", "commitment": "confirmed"},
        ],
    )
    usdt = Decimal(0)
    rows = (token or {}).get("value") if isinstance(token, dict) else None
    for row in rows or []:
        try:
            info = row["account"]["data"]["parsed"]["info"]["tokenAmount"]
            usdt += Decimal(str(info.get("uiAmountString") or info.get("uiAmount") or 0))
        except (KeyError, TypeError, ValueError, InvalidOperation):
            continue

    usdt_text = format(usdt, "f")
    if "." in usdt_text:
        usdt_text = usdt_text.rstrip("0").rstrip(".")
    return [
        f"{_number(lamports, 9)} SOL",
        f"{usdt_text or '0'} USDT",
    ]


async def check_balance(
    network: str, address: str, timeout: float = BALANCE_TIMEOUT
) -> Balance:
    """Проверяет баланс адреса через публичный API сети.

    Никогда не бросает исключение: при любой проблеме возвращает
    Balance(ok=False, error=...). Для XMR публичного API нет.
    """
    net = (network or "").strip().upper()
    value = (address or "").strip()
    if not net or not value:
        return Balance(net, value, False, error="нет сети или адреса")
    if not validate_address(net, value):
        return Balance(net, value, False, error="адрес не прошёл проверку формата")
    if net == "XMR":
        return Balance(net, value, False, error="баланс XMR не проверяется автоматически")

    try:
        headers = dict(_HEADERS)
        if net == "TRC20" and settings.trongrid_api_key:
            headers["TRON-PRO-API-KEY"] = settings.trongrid_api_key.strip()
        async with httpx.AsyncClient(timeout=timeout, headers=headers) as client:
            if net == "TRC20":
                lines = await _tron(client, value)
            elif net == "ERC20":
                lines = await _evm(client, _ETH_RPC, value, "ETH", _ETH_USDT, 6)
            elif net == "BEP20":
                lines = await _evm(client, _BSC_RPC, value, "BNB", _BSC_USDT, 18)
            elif net == "BTC":
                lines = await _utxo(client, _BTC_API, value, "BTC")
            elif net == "LTC":
                lines = await _utxo(client, _LTC_API, value, "LTC")
            elif net == "TON":
                lines = await _ton(client, value)
            elif net == "SOL":
                lines = await _solana(client, value)
            else:
                return Balance(net, value, False, error="сеть не поддерживается")
    except Exception as exc:  # noqa: BLE001 - баланс не должен ломать диалог
        log.info("Баланс %s %s не получен: %s", net, value, exc)
        status = getattr(getattr(exc, "response", None), "status_code", None)
        if net == "TRC20" and status == 429:
            return Balance(
                net, value, False, error="TronGrid ограничил запросы (429), проверьте позже"
            )
        return Balance(net, value, False, error=f"{type(exc).__name__}: {exc}"[:300])

    return Balance(net, value, True, lines=tuple(lines))

