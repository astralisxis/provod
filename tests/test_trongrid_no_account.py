import asyncio

from app.services import wallet_check


TRC20 = "TXYZabcdefghijkmnopqrstuvwxyz12345"


class EmptyTronClient:
    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, url, **kwargs):
        return wallet_check.httpx.Response(
            200,
            json={"data": []},
            request=wallet_check.httpx.Request("GET", url),
        )


def test_trongrid_no_account_is_not_accepted_as_wallet(monkeypatch):
    monkeypatch.setattr(wallet_check.httpx, "AsyncClient", EmptyTronClient)
    result = asyncio.run(wallet_check.check_balance("TRC20", TRC20))
    assert result.ok is False
    assert "TronGrid" in result.error
    assert "не нашёл аккаунт" in result.error
