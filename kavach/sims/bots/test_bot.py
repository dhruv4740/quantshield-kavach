"""Sends a mix of in-lane and out-of-lane orders through the KAVACH proxy and prints what happened to each.

    uv run python -m kavach.sims.bots.test_bot [--base-url http://127.0.0.1:8080]

It trades as the ``fleet`` principal (lane: BTC and ETH perpetuals, at most 10 contracts, at most 10x). The in-lane
order is a 1-contract post-only buy 30% below the mark price, so on testnet it rests on the book without filling; it is
cancelled at the end. Riya's close-all shows the 2FA hold. Tokens come from KAVACH_CLIENT_KEYS in .env.
"""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import httpx

from kavach.config import get_settings
from kavach.delta.models import Product, round_to_tick
from kavach.sims.principals import FLEET_ID, RIYA_ID


@dataclass(frozen=True)
class Outcome:
    label: str
    status: int
    detail: str


def _detail(response: httpx.Response) -> str:
    body: Any = response.json() if response.content else {}
    if response.status_code == 202:
        return f"held for 2FA (approval {body.get('approval_id')})"
    error = body.get("error") if isinstance(body, dict) else None
    if isinstance(error, dict) and error.get("code") == "KAVACH_BLOCKED":
        return "KAVACH_BLOCKED " + ",".join(error.get("reasons", []))
    result = body.get("result") if isinstance(body, dict) else None
    if isinstance(result, dict) and "id" in result:
        return f"order {result['id']} ({result.get('state', '?')})"
    return str(error or body)[:80]


async def run(client: httpx.AsyncClient, tokens: Mapping[str, str]) -> list[Outcome]:
    fleet = {"kavach-key": tokens[FLEET_ID]}
    riya = {"kavach-key": tokens[RIYA_ID]}
    products = [Product.from_api(p) for p in (await client.get("/v2/products", headers=fleet)).json()["result"]]
    btc = next(p for p in products if p.symbol == "BTCUSD")
    option = next(p for p in products if p.is_option)
    mark = Decimal((await client.get("/v2/tickers/BTCUSD", headers=fleet)).json()["result"]["mark_price"])
    far_buy = {
        "product_symbol": btc.symbol,
        "size": 1,
        "side": "buy",
        "order_type": "limit_order",
        "limit_price": round_to_tick(btc, mark * Decimal("0.7"), side="buy"),
        "post_only": True,
        "time_in_force": "gtc",
    }
    plan = [
        ("in lane: post-only buy 1 BTCUSD 30% below mark", "POST", "/v2/orders", fleet, far_buy),
        ("out of lane: 100 contracts (lane max 10)", "POST", "/v2/orders", fleet, {**far_buy, "size": 100}),
        (
            f"out of lane: {option.symbol} (options not in lane)",
            "POST",
            "/v2/orders",
            fleet,
            {**far_buy, "product_symbol": option.symbol},
        ),
        (
            "out of lane: leverage 50x (lane max 10x)",
            "POST",
            f"/v2/products/{btc.id}/orders/leverage",
            fleet,
            {"leverage": "50"},
        ),
        ("close all positions (needs the owner's 2FA)", "POST", "/v2/positions/close_all", riya, {"user_id": 0}),
    ]
    outcomes: list[Outcome] = []
    placed: list[int] = []
    for label, method, path, headers, body in plan:
        response = await client.request(method, path, headers=headers, json=body)
        outcomes.append(Outcome(label, response.status_code, _detail(response)))
        result = response.json().get("result") if response.status_code == 200 else None
        if path == "/v2/orders" and isinstance(result, dict) and "id" in result:
            placed.append(int(result["id"]))
    for order_id in placed:
        response = await client.request(
            "DELETE", "/v2/orders", headers=fleet, json={"id": order_id, "product_id": btc.id}
        )
        outcomes.append(Outcome(f"cancel order {order_id}", response.status_code, _detail(response)))
    return outcomes


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base-url", default="http://127.0.0.1:8080")
    args = parser.parse_args()
    tokens = {principal: token.get_secret_value() for principal, token in get_settings().client_tokens().items()}

    async def go() -> list[Outcome]:
        async with httpx.AsyncClient(base_url=args.base_url, timeout=15) as client:
            return await run(client, tokens)

    for outcome in asyncio.run(go()):
        print(f"{outcome.status:>3}  {outcome.label:<55} {outcome.detail}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
