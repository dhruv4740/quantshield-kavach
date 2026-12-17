"""The console routes on the composed server: status, market, account, the order ticket, and the sample desk.

The paper venue is exercised end to end with Delta's public endpoints mocked (no network in tests): products, tickers
and candles answer in the shapes Delta India sent on 14 Dec 2026.
"""

import asyncio
from decimal import Decimal

import httpx
import pytest
import respx
from pydantic import SecretStr

from kavach.config import Settings
from kavach.server import create_server_app

ADMIN = {"kavach-admin": "admin"}
PUBLIC = "https://api.india.delta.exchange"
KEYS = "riya-7f2a:tok-riya,agent-01:tok-agent,fleet:tok-fleet"


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch):
    for name in Settings.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)


def settings(**values) -> Settings:
    return Settings(
        _env_file=None,
        kavach_client_keys=SecretStr(KEYS),
        kavach_admin_token=SecretStr("admin"),
        forecaster="ewma",
        **values,
    )


def product(pid, symbol, underlying, cv="0.001", tick="0.5"):
    return {"id": pid, "symbol": symbol, "contract_type": "perpetual_futures", "contract_value": cv,
            "tick_size": tick, "underlying_asset": {"symbol": underlying}, "state": "live"}  # fmt: skip


def ticker(symbol, mark, underlying):
    return {"symbol": symbol, "contract_type": "perpetual_futures", "underlying_asset_symbol": underlying,
            "mark_price": str(mark), "spot_price": str(mark), "mark_change_24h": "-1.2",
            "quotes": {"best_bid": str(mark - 0.5), "best_ask": str(mark + 0.5)}}  # fmt: skip


def mock_delta_public():
    products = [product(27, "BTCUSD", "BTC"), product(3136, "ETHUSD", "ETH", "0.01", "0.05"),
                product(14969, "SOLUSD", "SOL", "1", "0.001")]  # fmt: skip
    tickers = [ticker("BTCUSD", 46_900, "BTC"), ticker("ETHUSD", 1_457, "ETH"), ticker("SOLUSD", 57.3, "SOL")]
    respx.get(f"{PUBLIC}/v2/products").mock(
        return_value=httpx.Response(200, json={"success": True, "result": products})
    )
    respx.get(f"{PUBLIC}/v2/tickers").mock(return_value=httpx.Response(200, json={"success": True, "result": tickers}))
    respx.get(f"{PUBLIC}/v2/history/candles").mock(
        return_value=httpx.Response(200, json={"success": True, "result": []})
    )


async def test_console_on_a_dry_run_server(tmp_path):
    app = create_server_app(settings(), db=tmp_path / "kavach.duckdb")
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://kavach") as client:
            assert (await client.get("/kavach/console/status")).status_code == 401  # owner only
            status = (await client.get("/kavach/console/status", headers=ADMIN)).json()
            assert status["venue"] == "dry-run" and status["prices"] is None and status["owner_2fa"] is False
            assert status["collar_bps"] == 200
            assert status["drift"]["model"] in {"Toto 2", "EWMA", "EWMA fallback", "EWMA (Toto loading)"}
            assert status["gate"] == {"stale": False, "feed": None}  # the dry run has no feed to follow
            assert (await client.get("/kavach/market", headers=ADMIN)).json()["quotes"] == []
            assert (await client.get("/kavach/account", headers=ADMIN)).json() == {
                "venue": "dry-run",
                "available": False,
            }

            ticket = {"principal": "fleet", "product_symbol": "BTCUSD", "side": "buy", "size": 1,
                      "order_type": "limit_order", "limit_price": "60000", "post_only": True}  # fmt: skip
            allowed = (await client.post("/kavach/console/order", json=ticket, headers=ADMIN)).json()
            assert allowed["status"] == 200 and allowed["response"]["result"]["state"] == "open"
            cancel = {"principal": "fleet", "id": allowed["response"]["result"]["id"]}
            assert (await client.post("/kavach/console/cancel", json=cancel, headers=ADMIN)).json()["status"] == 200
            fat = (await client.post("/kavach/console/order", json=ticket | {"size": 100}, headers=ADMIN)).json()
            assert fat["status"] == 403 and "SIZE_ABOVE_LANE" in fat["response"]["error"]["reasons"]

            unknown = await client.post("/kavach/console/order", json=ticket | {"principal": "nobody"}, headers=ADMIN)
            assert unknown.status_code == 404
            strategy = await client.post(
                "/kavach/console/order", json=ticket | {"principal": "btc-3x-trend"}, headers=ADMIN
            )
            assert strategy.status_code == 400
            bad = await client.post("/kavach/console/order", json=ticket | {"limit_price": "-1"}, headers=ADMIN)
            assert bad.status_code == 400
            decisions = (await client.get("/kavach/decisions", headers=ADMIN)).json()
            places = [(d["decision"], d["size"]) for d in decisions if d["action"] == "PlaceOrder"]
            assert ("allow", 1) in places and ("deny", 100) in places  # the ticket went through the gate


@respx.mock
async def test_paper_server_on_live_prices(tmp_path):
    mock_delta_public()
    app = create_server_app(settings(kavach_venue="paper"), db=tmp_path / "kavach.duckdb")
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://kavach") as client:
            health = (await client.get("/kavach/health")).json()
            assert health["venue"] == "paper"
            market = (await client.get("/kavach/market", headers=ADMIN)).json()
            assert market["source"].startswith("Delta India") and market["quotes"][0]["symbol"] == "BTCUSD"

            # a bot's market order fills at the live ask, and KAVACH's state books it for that bot
            order = {"product_symbol": "BTCUSD", "side": "buy", "size": 2, "order_type": "market_order"}
            reply = await client.post("/v2/orders", json=order, headers={"kavach-key": "tok-fleet"})
            assert reply.status_code == 200 and reply.json()["result"]["state"] == "closed"
            await asyncio.sleep(0.7)  # the paper driver delivers fills on its next step
            account = (await client.get("/kavach/account", headers=ADMIN)).json()
            assert account["available"] and account["positions"][0]["size"] == 2
            assert account["fills"][0]["price"] == 46_900.5
            keys = {k["id"]: k for k in (await client.get("/kavach/keys", headers=ADMIN)).json()}
            assert keys["fleet"]["positions"] == {"BTCUSD": 2}

            wrong = await client.post(
                "/v2/orders", json=order | {"product_symbol": "SOLUSD"}, headers={"kavach-key": "tok-fleet"}
            )
            assert wrong.status_code == 403 and wrong.json()["error"]["reasons"] == ["SYMBOL_NOT_IN_LANE"]


@respx.mock
async def test_the_sample_desk_trades_through_the_gate_and_stops_clean(tmp_path):
    mock_delta_public()
    app = create_server_app(settings(kavach_venue="paper"), db=tmp_path / "kavach.duckdb")
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://kavach") as client:
            assert (await client.get("/kavach/desk", headers=ADMIN)).json()["running"] is False
            started = await client.post("/kavach/desk/start", json={"mistakes": False}, headers=ADMIN)
            assert started.status_code == 202 and started.json()["running"] is True
            desk = app.state.desk
            bad = await client.post("/kavach/desk/mistake", json={"kind": "typo"}, headers=ADMIN)
            assert bad.status_code == 400
            leverage = (await client.post("/kavach/desk/mistake", json={"kind": "leverage_jump"}, headers=ADMIN)).json()
            assert leverage["status"] == 403 and leverage["reasons"] == ["LEVERAGE_ABOVE_LANE"]
            # with a short position a buy would reduce risk and pass any limit: the typo must sell into the book
            app.state.gateway.state.set_position("fleet", "BTCUSD", -2, Decimal("46900"))
            typo = await desk.mistake_once("price_typo")
            assert typo["status"] == 403 and typo["reasons"] == ["PRICE_OUTSIDE_COLLAR"], typo
            for kind, reason in (("fat_finger", "SIZE_ABOVE_LANE"), ("wrong_market", "SYMBOL_NOT_IN_LANE")):
                outcome = await desk.mistake_once(kind)
                assert outcome["status"] == 403 and reason in outcome["reasons"], outcome
            assert desk.status()["refused"] >= 3
            # the hard-limit refusals put the key on L3 (the ladder follows the event stream in its own task): the desk
            # now waits instead of sending orders the gate would refuse
            for _ in range(40):
                if desk.restricted():
                    break
                await asyncio.sleep(0.05)
            assert desk.restricted() and desk.status()["paused"]
            sent = desk.stats.sent
            await desk.step(0)
            await desk.step(1)
            assert desk.stats.sent == sent and desk.stats.paused_steps >= 2
            await asyncio.sleep(0.1)
            stopped = await client.post("/kavach/desk/stop", headers=ADMIN)
            assert stopped.status_code == 202 and stopped.json()["running"] is False
            assert (await client.post("/kavach/desk/stop", headers=ADMIN)).status_code == 409
            assert app.state.gateway.venue.open_orders == {}  # nothing left resting
