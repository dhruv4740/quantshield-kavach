"""The account the console shows: the paper account, or the testnet account read from Delta.

On testnet the balances, positions and open orders come from Delta's signed reads (testnet only, rule 1). They are
cached for ``TESTNET_READ_SECONDS`` so a console left open costs about 1% of the 5-minute weight budget; the gate itself
never waits on these reads (it follows the private socket).
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime
from typing import Any

from kavach.delta.errors import DeltaNetworkError, DeltaServerError, DeltaTimeout
from kavach.delta.models import Position
from kavach.delta.rest import DeltaRest
from kavach.state.cache import StateCache
from kavach.venue.base import Venue
from kavach.venue.delta_testnet import DeltaTestnetVenue
from kavach.venue.paper import PaperVenue

TESTNET_READ_SECONDS = 10.0


def _num(value: Any) -> float | None:
    try:
        return None if value is None or value == "" else float(value)
    except (TypeError, ValueError):
        return None


def _epoch(value: Any) -> float | None:
    """When a fill happened, in epoch seconds. Delta's fills say it as ISO 8601 text (``2026-12-17T10:10:35.52Z``);
    a number is read as seconds, milliseconds or microseconds by its size."""
    number = _num(value)
    if number is not None:
        return number / 1e6 if number > 1e14 else number / 1e3 if number > 1e11 else number
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


ORDER_FIELDS = (
    "id",
    "product_id",
    "product_symbol",
    "side",
    "size",
    "unfilled_size",
    "limit_price",
    "order_type",
    "state",
    "reduce_only",
    "client_order_id",
    "created_at",
)


def _order_row(order: Mapping[str, Any], owner: Callable[[str], str | None]) -> dict[str, Any]:
    """An open order as the console shows it, with the key that sent it. Only these fields: Delta's own order also
    carries the account's user id and the IP the order came from, which a public page must not show."""
    row = {field: order.get(field) for field in ORDER_FIELDS}
    row["product_symbol"] = row["product_symbol"] or (order.get("product") or {}).get("symbol")
    row["post_only"] = bool(order.get("post_only") or (order.get("meta_data") or {}).get("post_only"))
    row["principal"] = owner(str(order.get("id")))
    return row


class TestnetAccount:
    """Delta's view of the testnet account KAVACH trades on, read at most every ``every`` seconds."""

    __test__ = False  # not a pytest class

    def __init__(
        self,
        rest: DeltaRest,
        state: StateCache,
        *,
        every: float = TESTNET_READ_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        name: str = "delta-testnet",
    ) -> None:
        self.name = name
        self._rest = rest
        self._state = state
        self._every = every
        self._clock = clock
        self._cached: dict[str, Any] | None = None
        self._read_at = float("-inf")
        self._lock = asyncio.Lock()

    async def aclose(self) -> None:
        await self._rest.aclose()

    async def read(self, inr_per_usd: float) -> dict[str, Any]:
        async with self._lock:
            if self._cached is None or self._clock() - self._read_at >= self._every:
                self._cached = await self._fetch(inr_per_usd)
                self._read_at = self._clock()
            return self._cached

    async def _fetch(self, inr_per_usd: float) -> dict[str, Any]:
        rest = self._rest

        async def read_with_retry(get: Callable[[], Awaitable[Any]]) -> Any:
            try:
                return await get()
            except (DeltaServerError, DeltaTimeout, DeltaNetworkError):
                await asyncio.sleep(0.5)
                return await get()

        try:
            balances, positions, orders, fills = await asyncio.gather(
                read_with_retry(rest.get_wallet_balances),
                read_with_retry(rest.get_margined_positions),
                read_with_retry(rest.get_open_orders),
                read_with_retry(rest.get_fills),
            )
        except Exception as exc:  # shown on the console; the gate is not affected
            code = getattr(exc, "code", None)  # Delta's own code, such as ip_not_whitelisted_for_api_key
            return {"venue": self.name, "available": False, "error": type(exc).__name__, "error_code": code}
        marks, owner = self._state.market_view(), self._state.owner_of
        rows = []
        for item in rest.result(positions) or []:
            position = Position.from_api(item)
            if not position.size:
                continue
            mark = marks.mark(position.product_symbol)
            rows.append(
                {
                    "symbol": position.product_symbol,
                    "size": position.size,
                    "entry": None if position.entry_price is None else float(position.entry_price),
                    "mark": None if mark is None else float(mark),
                    "upl_usd": _num(item.get("unrealized_pnl")),
                }
            )
        wallets = [
            {
                "asset": (b.get("asset_symbol") or (b.get("asset") or {}).get("symbol") or "?"),
                "balance": _num(b.get("balance")),
                "available": _num(b.get("available_balance")),
            }
            for b in rest.result(balances) or []
            if _num(b.get("balance"))
        ]
        usd = next((w for w in wallets if w["asset"] in ("USD", "USDT")), None)
        recent = [
            {
                "ts": _epoch(f.get("created_at")),
                "symbol": f.get("product_symbol") or (f.get("product") or {}).get("symbol"),
                "side": f.get("side"),
                "size": _num(f.get("size")),
                "price": _num(f.get("price")),
                "fee_usd": _num(f.get("commission")),
                "order_id": f.get("order_id"),
            }
            for f in rest.result(fills) or []
        ]
        return {
            "venue": self.name,
            "available": True,
            "currency": "USD",
            "inr_per_usd": inr_per_usd,
            "wallets": wallets,
            "balance_usd": usd["balance"] if usd else None,
            "available_usd": usd["available"] if usd else None,
            "unrealized_usd": sum(r["upl_usd"] or 0.0 for r in rows),
            "positions": rows,
            "open_orders": [_order_row(o, owner) for o in rest.result(orders) or []],
            "fills": recent,
        }


async def account_view(
    venue: Venue, testnet: TestnetAccount | None, inr_per_usd: float, state: StateCache | None = None
) -> dict[str, Any]:
    """The account for the console; each open order carries the key that sent it, when KAVACH placed it."""
    if isinstance(venue, PaperVenue):
        return {"available": True, **venue.account(inr_per_usd, state.owner_of if state is not None else None)}
    if isinstance(venue, DeltaTestnetVenue) and testnet is not None:
        return await testnet.read(inr_per_usd)
    return {"venue": venue.name, "available": False}
