"""The pre-trade check on a paper server (Delta's public endpoints mocked in the shapes Delta India sent on 14 Dec
2026): green lights, refusals with a safer order the gate passes, what-ifs, a hedge, book depth and option smiles."""

from decimal import Decimal

import httpx
import pytest
import respx
from pydantic import SecretStr

from kavach.config import Settings
from kavach.console.check import _smile_gap, book_impact, market_view
from kavach.delta.models import Product
from kavach.delta.rest import DeltaRest
from kavach.server import create_server_app
from kavach.venue.live_market import LiveMarket

ADMIN = {"kavach-admin": "admin"}
PUBLIC = "https://api.india.delta.exchange"
MARK = 46_900.0
BOOK = {
    "symbol": "BTCUSD",
    "buy": [{"price": "46899.5", "size": 300, "depth": "300"}, {"price": "46899", "size": 400, "depth": "700"}],
    "sell": [{"price": "46900.5", "size": 200, "depth": "200"}, {"price": "46905", "size": 300, "depth": "500"},
             {"price": "46950", "size": 500, "depth": "1000"}],
}  # fmt: skip


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch):
    for name in Settings.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)


def mock_public():
    products = [
        {"id": 27, "symbol": "BTCUSD", "contract_type": "perpetual_futures", "contract_value": "0.001",
         "tick_size": "0.5", "underlying_asset": {"symbol": "BTC"}, "state": "live"},
        {"id": 3136, "symbol": "ETHUSD", "contract_type": "perpetual_futures", "contract_value": "0.01",
         "tick_size": "0.05", "underlying_asset": {"symbol": "ETH"}, "state": "live"},
    ]  # fmt: skip
    tickers = [
        {"symbol": "BTCUSD", "contract_type": "perpetual_futures", "underlying_asset_symbol": "BTC",
         "mark_price": str(MARK), "spot_price": str(MARK), "tick_size": "0.5",
         "quotes": {"best_bid": "46899.5", "best_ask": "46900.5"}},
        {"symbol": "ETHUSD", "contract_type": "perpetual_futures", "underlying_asset_symbol": "ETH",
         "mark_price": "1450", "quotes": {"best_bid": "1449.95", "best_ask": "1450.05"}},
    ]  # fmt: skip

    def ok(result):
        return httpx.Response(200, json={"success": True, "result": result})

    respx.get(f"{PUBLIC}/v2/products").mock(return_value=ok(products))
    respx.get(f"{PUBLIC}/v2/tickers").mock(return_value=ok(tickers))
    respx.get(f"{PUBLIC}/v2/history/candles").mock(return_value=ok([]))
    respx.get(f"{PUBLIC}/v2/l2orderbook/BTCUSD").mock(return_value=ok(BOOK))


def paper_app(tmp_path):
    settings = Settings(
        _env_file=None,
        kavach_client_keys=SecretStr("fleet:tok-fleet"),
        kavach_admin_token=SecretStr("admin"),
        forecaster="ewma",
        kavach_venue="paper",
    )
    return create_server_app(settings, db=tmp_path / "kavach.duckdb")


def order(**changes):
    return {"principal": "fleet", "product_symbol": "BTCUSD", "side": "buy", "size": 1,
            "order_type": "limit_order", "limit_price": "46900"} | changes  # fmt: skip


async def check(client, **changes):
    reply = await client.post("/kavach/console/check", json=order(**changes), headers=ADMIN)
    assert reply.status_code == 200, reply.text
    return reply.json()


@respx.mock
async def test_the_check_explains_refuses_and_suggests(tmp_path):
    mock_public()
    app = paper_app(tmp_path)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://kavach") as client:
            green = await check(client)
            assert green["verdict"] == "green" and green["decision"] == "allow" and green["alternative"] is None
            assert {c["key"]: c["status"] for c in green["controls"]}["size"] == "pass"
            assert green["market"]["mark"] == MARK and green["market"]["spread_bps"] == pytest.approx(0.2, abs=0.05)

            typo = await check(client, limit_price="48307")  # 3% through the mark
            assert typo["verdict"] == "blocked" and typo["reasons"] == ["PRICE_OUTSIDE_COLLAR"]
            collar = next(c for c in typo["controls"] if c["key"] == "collar")
            assert collar["status"] == "fail" and "3.00% through the mark 46,900.0" in collar["detail"]
            alt = typo["alternative"]
            assert alt["kind"] == "resize" and alt["order"]["limit_price"] == "46900.5"  # the best ask, not the edge
            assert "best ask" in alt["changes"][0]

            fat = await check(client, size=100, limit_price="40000")
            assert "SIZE_ABOVE_LANE" in fat["reasons"]
            assert fat["alternative"]["order"]["size"] == 10
            again = await check(
                client, **{k: v for k, v in fat["alternative"]["order"].items() if k != "time_in_force"}
            )
            assert again["decision"] == "allow"  # the suggestion is something the gate passes

            walk = await check(client, order_type="market_order", size=300, limit_price=None)
            assert walk["impact"]["filled_now"] == 300 and walk["impact"]["levels"] == 2  # a 2-level walk, a few bps
            deep = await check(client, order_type="market_order", size=1200, limit_price=None)
            assert deep["impact"]["filled_now"] == 1000 and deep["impact"]["rests_or_unfilled"] == 200
            assert any(w["code"] == "THIN_BOOK" for w in deep["warnings"])  # more than the visible book holds

            # nothing was sent, counted or recorded by any of these checks
            assert app.state.gateway.venue.orders_received == 0
            assert app.state.gateway.bus.recent("decision") == []


@respx.mock
async def test_what_ifs_change_the_answer_and_bring_a_hedge(tmp_path):
    mock_public()
    app = paper_app(tmp_path)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://kavach") as client:
            big = {"positions": {"BTCUSD": 995}}  # 0.995 BTC: 99.5% of the fleet's 1 BTC cap
            report = await check(client, size=10, what_if=big)
            assert report["reasons"] == ["DELTA_ABOVE_LANE"] and report["position"]["net_delta_btc"] == 0.995
            assert report["alternative"]["order"]["size"] == 5  # the most that keeps net delta inside the cap
            hedge = report["hedge"]
            assert hedge["order"] == {
                "product_symbol": "BTCUSD",
                "side": "sell",
                "size": 10,
                "order_type": "market_order",
            }
            assert hedge["net_delta_after_btc"] == pytest.approx(0.985)

            losing = await check(client, what_if={"positions": {"BTCUSD": 100}, "day_loss_inr": 60_000})
            assert losing["reasons"] == ["DAY_LOSS_CAP"]
            assert losing["alternative"]["kind"] == "exit" and losing["alternative"]["order"]["reduce_only"] is True

            crash = await check(client, what_if={"positions": {"BTCUSD": 500}, "move_pct": -30})
            assert crash["position"]["day_pnl_inr"] < -50_000 and "DAY_LOSS_CAP" in crash["reasons"]

            bad = await client.post("/kavach/console/check", json=order(what_if={"move_pct": 90}), headers=ADMIN)
            assert bad.status_code == 400
            assert (
                await client.post("/kavach/console/check", json=order(principal="x"), headers=ADMIN)
            ).status_code == 404
            # the live state was never touched by the what-ifs
            assert app.state.gateway.state.snapshot("fleet").positions == {}


def test_book_impact_walks_the_levels():
    impact = book_impact(BOOK, {"side": "buy", "size": 250, "order_type": "market_order"})
    assert impact["filled_now"] == 250 and impact["levels"] == 2
    assert impact["average_price"] == pytest.approx((200 * 46900.5 + 50 * 46905) / 250)
    limited = book_impact(BOOK, {"side": "buy", "size": 600, "order_type": "limit_order", "limit_price": "46905"})
    assert limited["filled_now"] == 500 and limited["rests_or_unfilled"] == 100
    assert book_impact(None, {"side": "buy", "size": 1}) is None


def test_an_option_off_its_smile_is_flagged():
    def option(strike, iv):
        return {"symbol": f"C-BTC-{strike}-181226", "contract_type": "call_options", "underlying_asset_symbol": "BTC",
                "mark_price": "500", "greeks": {"delta": "0.4"}, "quotes": {"best_bid": "480", "best_ask": "520",
                "mark_iv": str(iv)}}  # fmt: skip

    market = LiveMarket(DeltaRest(PUBLIC), source="test")
    market.apply([option(46000, 0.50), option(47000, 0.62), option(48000, 0.52)])
    assert _smile_gap(market, "C-BTC-47000-181226") == pytest.approx(0.11)
    product = Product(id=1, symbol="C-BTC-47000-181226", contract_type="call_options",
                      contract_value=Decimal("0.001"), tick_size=Decimal("0.1"), underlying="BTC")  # fmt: skip
    view, warnings = market_view(market, product, {"order_type": "limit_order"}, None)
    assert view["smile_gap_vol_points"] == pytest.approx(11.0)
    assert [w["code"] for w in warnings] == ["IV_OUTLIER"]


@respx.mock
async def test_impact_counts_what_the_gate_refused(tmp_path):
    mock_public()
    app = paper_app(tmp_path)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://kavach") as client:
            fat = order(size=100, limit_price="40000")
            assert (await client.post("/kavach/console/order", json=fat, headers=ADMIN)).json()["status"] == 403
            impact = (await client.get("/kavach/console/impact", headers=ADMIN)).json()
            live = impact["live"]
            assert live["blocked"] == 1 and "SIZE_ABOVE_LANE" in live["blocked_by_reason"]
            assert live["checked"] >= 1  # the ladder's own cancel-all after the refusal is counted too
            assert live["blocked_notional_usd"] == pytest.approx(100 * 0.001 * MARK)
            assert impact["backtest"] is None  # no crash replay has run on this server yet


def test_backtest_numbers_come_from_the_replays_own_result():
    from kavach.console.impact import backtest_numbers

    summary = {"a_pnl_inr": -71_811, "b_pnl_inr": -16_478, "a_liquidated_at": 1760131219.0, "b_liquidated_at": None,
               "blocked_orders": 372, "storm": {"a_sent": 31, "a_fills": 0, "b_sent": 31, "b_denied": 31},
               "capital_inr": 255_000}  # fmt: skip
    runs = {"s1_crash": [{"data": {"kind": "start"}}, {"data": {"kind": "result", "summary": summary}}]}
    numbers = backtest_numbers(runs)
    assert numbers["loss_without_inr"] == 71_811 and numbers["loss_with_inr"] == 16_478
    assert numbers["loss_avoided_inr"] == 55_333 and numbers["liquidated_without"] and not numbers["liquidated_with"]
    assert backtest_numbers({}) is None


def test_the_option_chain_lists_live_contracts():
    from kavach.console.impact import option_chain

    market = LiveMarket(DeltaRest(PUBLIC), source="test")
    market.apply(
        [
            {
                "symbol": "P-BTC-45000-181226",
                "contract_type": "put_options",
                "underlying_asset_symbol": "BTC",
                "mark_price": "300",
                "greeks": {"delta": "-0.3"},
                "quotes": {"mark_iv": "0.6"},
            },
            {
                "symbol": "C-BTC-48000-171226",
                "contract_type": "call_options",
                "underlying_asset_symbol": "BTC",
                "mark_price": "200",
                "greeks": {"delta": "0.25"},
                "quotes": {"mark_iv": "0.55"},
            },
            {"symbol": "BTCUSD", "contract_type": "perpetual_futures", "mark_price": str(MARK)},
        ]
    )
    chain = option_chain(market, "BTC")
    assert chain["expiries"] == ["2026-12-17", "2026-12-18"]
    assert [c["symbol"] for c in chain["contracts"]] == ["C-BTC-48000-171226", "P-BTC-45000-181226"]
    assert chain["contracts"][1] | {"mark": 300.0} == chain["contracts"][1] and chain["contracts"][1]["kind"] == "put"
    assert option_chain(None, "BTC")["contracts"] == []
