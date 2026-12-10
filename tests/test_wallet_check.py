from __future__ import annotations

import asyncio

from app.services import wallet_check

TRC20 = "TXYZabcdefghijkmnopqrstuvwxyz12345"  # 34 символа, валидный алфавит base58
ERC20 = "0x" + "a1" * 20
BTC = "bc1qar0srrr7xfkvy5l643lydnw9re59gtzzwf5mdq"


def test_parse_trc20():
    network, address = wallet_check.parse(f"USDT TRC20 {TRC20}")
    assert network == "TRC20"
    assert address == TRC20
    assert wallet_check.validate_address(network, address) is True


def test_parse_erc20_by_address():
    network, address = wallet_check.parse(f"кинь на {ERC20}")
    assert network == "ERC20"
    assert address == ERC20
    assert wallet_check.validate_address(network, address) is True


def test_parse_btc():
    network, address = wallet_check.parse(f"btc: {BTC}")
    assert network == "BTC"
    assert address == BTC
    assert wallet_check.validate_address(network, address) is True


def test_parse_garbage_returns_empty():
    assert wallet_check.parse("спасибо, скоро свяжемся") == ("", "")


def test_validate_rejects_broken_address():
    assert wallet_check.validate_address("TRC20", "T123") is False
    assert wallet_check.validate_address("ERC20", "0xzz") is False


def test_number_formatting():
    assert wallet_check._number(1_500_000, 6) == "1.5"
    assert wallet_check._number(0, 6) == "0"


class _FakeResponse:
    def __init__(self, payload, status_code: int = 200, headers=None):
        self._payload = payload
        self.status_code = status_code
        self.headers = headers or {}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise wallet_check.httpx.HTTPStatusError(
                f"Client error '{self.status_code}'",
                request=wallet_check.httpx.Request("GET", "https://example.test"),
                response=self,
            )
        return None

    def json(self):
        return self._payload


class _FakeTronClient:
    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, url, **kwargs):
        return _FakeResponse(
            {
                "data": [
                    {
                        "balance": 12_345_678,
                        "trc20": [{wallet_check._TRON_USDT: "2500000"}],
                    }
                ]
            }
        )


def test_check_balance_trc20(monkeypatch):
    monkeypatch.setattr(wallet_check.httpx, "AsyncClient", _FakeTronClient)
    result = asyncio.run(wallet_check.check_balance("TRC20", TRC20))
    assert result.ok is True
    assert result.lines == ("12.345678 TRX", "2.5 USDT")
    assert "2.5 USDT" in result.describe()


class _FlakyTronClient:
    def __init__(self, *args, **kwargs):
        self.calls = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, url, **kwargs):
        self.calls += 1
        if self.calls == 1:
            return wallet_check.httpx.Response(
                429,
                headers={"Retry-After": "0"},
                request=wallet_check.httpx.Request("GET", url),
            )
        return _FakeResponse(
            {
                "data": [
                    {
                        "balance": 12_345_678,
                        "trc20": [{wallet_check._TRON_USDT: "2500000"}],
                    }
                ]
            }
        )


def test_check_balance_trc20_retries_after_429(monkeypatch):
    monkeypatch.setattr(wallet_check.httpx, "AsyncClient", _FlakyTronClient)
    monkeypatch.setattr(wallet_check.settings, "wallet_retries", 1)
    monkeypatch.setattr(wallet_check.settings, "wallet_retry_base", 0.01)
    result = asyncio.run(wallet_check.check_balance("TRC20", TRC20))
    assert result.ok is True
    assert result.lines == ("12.345678 TRX", "2.5 USDT")


class _Always429TronClient:
    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, url, **kwargs):
        return wallet_check.httpx.Response(
            429,
            headers={"Retry-After": "0"},
            request=wallet_check.httpx.Request("GET", url),
        )


def test_check_balance_trc20_429_is_graceful(monkeypatch):
    monkeypatch.setattr(wallet_check.httpx, "AsyncClient", _Always429TronClient)
    monkeypatch.setattr(wallet_check.settings, "wallet_retries", 1)
    monkeypatch.setattr(wallet_check.settings, "wallet_retry_base", 0.01)
    result = asyncio.run(wallet_check.check_balance("TRC20", TRC20))
    assert result.ok is False
    assert "429" in result.error or "огранич" in result.error
    assert "не проверен" in result.describe()


class _FakeBtcClient:
    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, url, **kwargs):
        return _FakeResponse(
            {
                "chain_stats": {"funded_txo_sum": 100_000_000, "spent_txo_sum": 25_000_000},
                "mempool_stats": {},
            }
        )


def test_check_balance_btc(monkeypatch):
    monkeypatch.setattr(wallet_check.httpx, "AsyncClient", _FakeBtcClient)
    result = asyncio.run(wallet_check.check_balance("BTC", BTC))
    assert result.ok is True
    assert result.lines == ("0.75 BTC",)


class _FakeEvmClient:
    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, json):
        if json["method"] == "eth_getBalance":
            return _FakeResponse({"result": "0xde0b6b3a7640000"})  # 1 ETH
        return _FakeResponse({"result": hex(2_500_000)})  # 2.5 USDT (6 decimals)


def test_check_balance_erc20(monkeypatch):
    monkeypatch.setattr(wallet_check.httpx, "AsyncClient", _FakeEvmClient)
    result = asyncio.run(wallet_check.check_balance("ERC20", ERC20))
    assert result.ok is True
    assert result.lines == ("1 ETH", "2.5 USDT")


def test_check_balance_never_raises(monkeypatch):
    class _Broken:
        def __init__(self, *args, **kwargs):
            raise RuntimeError("сеть недоступна")

    monkeypatch.setattr(wallet_check.httpx, "AsyncClient", _Broken)
    result = asyncio.run(wallet_check.check_balance("BTC", BTC))
    assert result.ok is False
    assert "сеть недоступна" in result.error


def test_check_balance_rejects_broken_address():
    result = asyncio.run(wallet_check.check_balance("TRC20", "T123"))
    assert result.ok is False
    assert "формат" in result.error


def test_check_balance_unsupported_network():
    result = asyncio.run(wallet_check.check_balance("XMR", "1" * 95))
    assert result.ok is False
    assert "XMR" in result.error



def test_trongrid_key_is_not_sent_to_other_networks(monkeypatch):
    headers = []

    class Client:
        def __init__(self, **kwargs):
            headers.append(kwargs["headers"])

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

    async def balance(*_args):
        return ["0 BTC"]

    monkeypatch.setattr(wallet_check.httpx, "AsyncClient", Client)
    monkeypatch.setattr(wallet_check.settings, "trongrid_api_key", "private-key")
    monkeypatch.setattr(wallet_check, "_utxo", balance)
    monkeypatch.setattr(wallet_check, "_tron", balance)
    assert asyncio.run(wallet_check.check_balance("BTC", BTC)).ok
    assert asyncio.run(wallet_check.check_balance("TRC20", TRC20)).ok
    assert "TRON-PRO-API-KEY" not in headers[0]
    assert headers[1]["TRON-PRO-API-KEY"] == "private-key"
