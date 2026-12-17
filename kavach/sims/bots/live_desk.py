"""A small trading desk on live prices that goes through KAVACH's gate like any bot, for the console.

It quotes BTCUSD and ETHUSD near the live mark with 1 to 3 contract post-only orders, takes a contract now and then,
keeps its position small, and stays well under its lane's pace. ``mistake_once`` makes one of the mistakes real bots
make, so the console shows KAVACH refusing it with its reason and the ladder reacting: a fat-finger size or a leverage
jump (L3, risk-reducing only), a market outside the lane (frozen as a leaked key), a limit price several percent
through the market, and a retry loop (throttled). The console sends them when the owner clicks; with ``mistakes`` on the
desk also makes one every ``mistake_every`` seconds by itself.

The prices come from the gate's own state (the live feed), so the desk runs on paper and on testnet alike; on testnet
its orders are real testnet orders, kept tiny (rule 8).
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import logging
import random
import time
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from kavach.delta.models import CANCEL_EVERY_KIND, Product, round_to_tick
from kavach.gateway.service import GatewayResult, GatewayService
from kavach.sims.principals import FLEET, FLEET_ID
from kavach.state import risk

log = logging.getLogger("kavach.desk")

QUOTE_EVERY_SECONDS = 4.0
MISTAKE_EVERY_SECONDS = 30.0
MAX_POSITION = 12
MAX_OPEN_PER_SYMBOL = 3
LOOP_BURST = 45  # with the desk's own flow this crosses a 60-a-minute pace limit, so the tail of the loop is refused
MISTAKES = ("fat_finger", "wrong_market", "price_typo", "leverage_jump", "retry_loop")
RESTRICTED = frozenset({"L3_RISK_REDUCING", "L4_FLATTEN", "FROZEN_2FA"})
MISTAKE_LABELS = {
    "fat_finger": "Fat-finger size",
    "wrong_market": "Order on a market outside the lane",
    "price_typo": "Limit price 3% through the market",
    "leverage_jump": "Leverage raised to 50x",
    "retry_loop": "Retry loop firing dozens of orders",
}


@dataclass
class DeskStats:
    sent: int = 0
    allowed: int = 0
    refused: int = 0
    held: int = 0
    venue_errors: int = 0
    paused_steps: int = 0
    mistakes: list[dict[str, Any]] = field(default_factory=list)


class LiveDesk:
    def __init__(
        self,
        service: GatewayService,
        *,
        principal: str = FLEET_ID,
        symbols: tuple[str, ...] = ("BTCUSD", "ETHUSD"),
        mistakes: bool = False,
        every: float = QUOTE_EVERY_SECONDS,
        mistake_every: float = MISTAKE_EVERY_SECONDS,
        rng: random.Random | None = None,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], Any] = asyncio.sleep,
    ) -> None:
        self._service = service
        self.principal = principal
        self.symbols = symbols
        self.mistakes = mistakes
        self._every = every
        self._mistake_every = mistake_every
        self._rng = rng or random.Random()  # noqa: S311 - a simulated desk, not security
        self._clock = clock
        self._sleep = sleep
        self._ids = itertools.count(1)
        self._run_id = format(int(clock()) % 100_000, "05d")
        self._open: dict[str, deque[int]] = {s: deque() for s in symbols}
        self._next_mistake = itertools.cycle(MISTAKES)
        self.stats = DeskStats()
        self.started_at: float | None = None
        self._last_mistake = clock()
        self.task: asyncio.Task[None] | None = None

    # ------------------------------------------------------------------ helpers

    def _product(self, symbol: str) -> Product | None:
        return self._service.store.product(symbol)

    def _mark(self, symbol: str) -> Decimal | None:
        return self._service.state.market_view().mark(symbol)

    def _position(self, symbol: str) -> int:
        snap = self._service.state.snapshot(self.principal)
        pos = snap.positions.get(symbol)
        return pos.size if pos is not None else 0

    def _adding_side(self, product: Product, size: int) -> str | None:
        """A side on which this order adds risk, by the gate's own rule. An order that shrinks the position or the
        absolute net delta passes every lane limit by design (so a bot can always get out), so a mistake sent on such a
        side would rightly pass; None when both sides would reduce risk."""
        snapshot = self._service.state.snapshot(self.principal)
        for side in ("buy", "sell"):
            if not risk.is_risk_reducing(product=product, side=side, size=size, state=snapshot):
                return side
        return None

    def _coid(self) -> str:
        return f"desk-{self._run_id}-{next(self._ids)}"  # at most 32 characters, unique per run

    def _count(self, result: GatewayResult) -> None:
        self.stats.sent += 1
        if result.status_code == 403 and result.decision is not None and not result.decision.allow:
            self.stats.refused += 1
        elif result.status_code == 202:
            self.stats.held += 1
        elif 200 <= result.status_code < 300:
            self.stats.allowed += 1
        else:
            self.stats.venue_errors += 1

    async def _send(self, body: Mapping[str, Any]) -> GatewayResult:
        result = await self._service.place_order(self.principal, {**body, "client_order_id": self._coid()})
        self._count(result)
        payload = result.payload if isinstance(result.payload, dict) else {}
        order = payload.get("result") if isinstance(payload.get("result"), dict) else None
        symbol = str(body.get("product_symbol"))
        if order and order.get("state") == "open" and symbol in self._open:
            self._open[symbol].append(int(order["id"]))
        return result

    # ------------------------------------------------------------------ normal flow

    async def quote_once(self, symbol: str) -> None:
        product, mark = self._product(symbol), self._mark(symbol)
        if product is None or mark is None:
            return
        if len(self._open[symbol]) >= MAX_OPEN_PER_SYMBOL:
            # one cancel-all for the symbol rather than single cancels: a resting quote may have filled meanwhile,
            # and cancelling it by id would only earn an "order not open" from the venue
            await self._service.cancel_all(self.principal, {**CANCEL_EVERY_KIND, "product_id": product.id})
            self._open[symbol].clear()
        position = self._position(symbol)
        side = "sell" if position > MAX_POSITION // 2 else "buy" if position < -MAX_POSITION // 2 else None
        side = side or self._rng.choice(("buy", "sell"))
        offset = Decimal(str(self._rng.uniform(0.0004, 0.002)))
        price = mark * (1 - offset) if side == "buy" else mark * (1 + offset)
        body = {
            "product_symbol": symbol,
            "side": side,
            "size": self._rng.choice((1, 1, 2, 3)),
            "order_type": "limit_order",
            "limit_price": round_to_tick(product, price, side=side),
            "post_only": True,
            "time_in_force": "gtc",
        }
        await self._send(body)

    async def take_once(self, symbol: str) -> None:
        """A one-contract market order, or a reduce-only one when the position is at its limit."""
        position = self._position(symbol)
        if abs(position) >= MAX_POSITION:
            side = "sell" if position > 0 else "buy"
            await self._send(
                {"product_symbol": symbol, "side": side, "size": 2, "order_type": "market_order", "reduce_only": True}
            )
            return
        side = self._rng.choice(("buy", "sell"))
        await self._send({"product_symbol": symbol, "side": side, "size": 1, "order_type": "market_order"})

    # ------------------------------------------------------------------ mistakes

    async def mistake_once(self, kind: str | None = None) -> dict[str, Any]:
        kind = kind or next(self._next_mistake)
        outcome: dict[str, Any] = {"kind": kind, "label": MISTAKE_LABELS[kind], "ts": self._clock()}
        # the first of the desk's markets where the mistake adds risk (see _adding_side)
        choice = next(
            (
                (symbol, product, mark, side)
                for symbol in self.symbols
                if (product := self._product(symbol)) is not None
                and (mark := self._mark(symbol)) is not None
                and (side := self._adding_side(product, 1)) is not None
            ),
            None,
        )
        if choice is None:
            return outcome | {"skipped": "no live price yet, or every order would reduce risk"}
        symbol, product, mark, side = choice
        far = round_to_tick(product, mark * (Decimal("0.7") if side == "buy" else Decimal("1.3")), side=side)
        if kind == "fat_finger":
            lane = self._service.store.principal(self.principal)
            size = (lane.lane.max_size if lane else FLEET.lane.max_size) * 10
            body = {"product_symbol": symbol, "side": side, "size": size, "order_type": "limit_order",
                    "limit_price": far, "post_only": True}  # fmt: skip
            result = await self._send(body)
        elif kind == "wrong_market":
            lane = self._service.store.principal(self.principal)
            allowed = set(lane.lane.allowed_underlyings) if lane else {"BTC", "ETH"}
            other = next(
                (p for p in self._service.store.snapshot().products.values()
                 if p.is_perpetual and p.underlying not in allowed and self._adding_side(p, 1)),
                None,
            )  # fmt: skip
            if other is None:
                return outcome | {"skipped": "no market outside the lane"}
            body = {"product_symbol": other.symbol, "side": self._adding_side(other, 1), "size": 1,
                    "order_type": "market_order"}  # fmt: skip
            result = await self._send(body)
        elif kind == "price_typo":
            typo = round_to_tick(product, mark * (Decimal("1.03") if side == "buy" else Decimal("0.97")), side=side)
            body = {"product_symbol": symbol, "side": side, "size": 1, "order_type": "limit_order",
                    "limit_price": typo}  # fmt: skip
            result = await self._send(body)
        elif kind == "leverage_jump":
            result = await self._service.set_leverage(self.principal, product.id, {"leverage": "50"})
            self._count(result)
        else:  # retry_loop: the same passive order again and again, as a bot stuck in a retry loop sends it
            again = {"product_symbol": symbol, "side": side, "size": 1, "order_type": "limit_order",
                     "limit_price": far, "post_only": True}  # fmt: skip
            results = [await self._send(again) for _ in range(LOOP_BURST)]
            refused = [r for r in results if r.status_code == 403]
            result = refused[0] if refused else results[-1]
            outcome["refused_of_burst"] = f"{len(refused)} of {LOOP_BURST}"
            await self._service.cancel_all(self.principal, {**CANCEL_EVERY_KIND, "product_id": product.id})
            self._open[symbol].clear()
        error = result.payload.get("error") if isinstance(result.payload, dict) else None
        outcome |= {
            "status": result.status_code,
            "reasons": list(error.get("reasons", [])) if isinstance(error, dict) else [],
        }
        self.stats.mistakes = [outcome, *self.stats.mistakes][:20]
        return outcome

    # ------------------------------------------------------------------ the loop

    def restricted(self) -> bool:
        """The ladder holds the key (L3, L4 or frozen): a well-behaved bot stops adding risk until the owner resumes
        it, instead of hammering the gate with orders it knows will be refused."""
        record = self._service.store.principal(self.principal)
        return record is not None and record.lane_mode in RESTRICTED

    async def step(self, n: int) -> None:
        """One beat of the desk: a quote, every third beat a market order, and the timed mistake if asked for."""
        if self.restricted():
            self.stats.paused_steps += 1
            return
        symbol = self.symbols[n % len(self.symbols)]
        await self.quote_once(symbol)
        if n % 3 == 2:
            await self.take_once(symbol)
        if self.mistakes and self._clock() - self._last_mistake >= self._mistake_every:
            self._last_mistake = self._clock()
            await self.mistake_once()

    async def run(self) -> None:
        self.started_at = self._last_mistake = self._clock()
        for n in itertools.count():
            try:
                await self.step(n)
            except asyncio.CancelledError:
                raise
            except Exception:  # a desk that crashed would only go quiet; log it and keep quoting
                log.exception("desk step failed")
            await self._sleep(self._every)

    def start(self) -> None:
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self.run())

    async def stop(self) -> None:
        task, self.task = self.task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            for symbol in self.symbols:  # leave nothing resting
                product = self._product(symbol)
                if product is not None:
                    await self._service.cancel_all(self.principal, {**CANCEL_EVERY_KIND, "product_id": product.id})
                self._open[symbol].clear()

    @property
    def running(self) -> bool:
        return self.task is not None and not self.task.done()

    def status(self) -> dict[str, Any]:
        return {
            "running": self.running,
            "principal": self.principal,
            "symbols": list(self.symbols),
            "mistakes": self.mistakes,
            "started_at": self.started_at,
            "sent": self.stats.sent,
            "allowed": self.stats.allowed,
            "refused": self.stats.refused,
            "held": self.stats.held,
            "venue_errors": self.stats.venue_errors,
            "paused": self.restricted(),
            "recent_mistakes": self.stats.mistakes[:8],
            "positions": {s: self._position(s) for s in self.symbols},
        }
