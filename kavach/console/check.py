"""The pre-trade check behind the console's "Check an order" page.

For an order that is not sent it returns:
- the gate's decision;
- every control with the numbers the order was judged on;
- a safer order that passes (resized, repriced, or a reduce-only exit);
- a hedge when the key's net delta runs high;
- what the live market says about the order: spread, order-book depth for this size, recent moves, and option-price
  outliers.

What-ifs (a different position, a price move, a day's loss) are applied to a copy of the key's state, so a trader can
see the decision change without touching anything. The gate (Cedar) is the only judge. The market warnings are
advice: they turn a green light amber, they never block. Every number comes from the state cache or Delta's live data
(rule 4).
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from kavach.delta.models import CALL, PERPETUAL, PUT, Product, round_to_tick
from kavach.gateway import reasons as R
from kavach.gateway.service import GatewayService, OrderCheck
from kavach.state import risk
from kavach.state.cache import PositionView, StateSnapshot
from kavach.venue.base import Venue
from kavach.venue.delta_testnet import DeltaTestnetVenue
from kavach.venue.live_market import LiveMarket
from kavach.venue.paper import PaperVenue

CONTROL_REASONS: dict[str, frozenset[str]] = {
    "market": frozenset({R.SYMBOL_NOT_IN_LANE, R.HEDGE_ONLY_PRODUCT, R.MANDATE_SYMBOL}),
    "order_type": frozenset({R.ORDER_TYPE_NOT_IN_LANE}),
    "size": frozenset({R.SIZE_ABOVE_LANE, R.MANDATE_SIZE}),
    "collar": frozenset({R.PRICE_OUTSIDE_COLLAR}),
    "leverage": frozenset({R.LEVERAGE_ABOVE_LANE, R.MANDATE_LEVERAGE}),
    "pace": frozenset({R.PACE_ABOVE_LANE, R.THROTTLED}),
    "hours": frozenset({R.HOURS_OUTSIDE_LANE}),
    "exposure": frozenset({R.DELTA_ABOVE_LANE}),
    "day_loss": frozenset({R.DAY_LOSS_CAP}),
    "level": frozenset({R.NOT_RISK_REDUCING, R.KEY_FROZEN}),
}
# Blocks a different size or price can fix; anything else gets no resized order (at most a reduce-only exit).
FIXABLE = frozenset({R.SIZE_ABOVE_LANE, R.MANDATE_SIZE, R.DELTA_ABOVE_LANE, R.PRICE_OUTSIDE_COLLAR,
                     R.ORDER_TYPE_NOT_IN_LANE})  # fmt: skip
EXIT_ONLY = frozenset({R.NOT_RISK_REDUCING, R.DAY_LOSS_CAP, R.KEY_FROZEN})
KIND_LABELS = {PERPETUAL: "perpetual", CALL: "call option", PUT: "put option", "futures": "future"}
MODE_LABELS = {
    "NORMAL": "Normal",
    "L1_NUDGE": "L1 nudge",
    "L2_THROTTLE": "L2 throttle",
    "L3_RISK_REDUCING": "L3, risk-reducing orders only",
    "L4_FLATTEN": "L4, flattening",
    "FROZEN_2FA": "frozen until the owner's 2FA",
}
HEDGE_AT = Decimal("0.8")  # suggest a hedge once net delta reaches 80% of the key's cap
WIDE_SPREAD_BPS = 15.0  # perpetuals: a wider gap between bid and ask than this is worth a warning
WIDE_OPTION_SPREAD = 0.10  # options: bid-ask wider than 10% of the mark
THIN_BOOK_BPS = 25.0  # a market order that would walk the book further than this
FAST_MARKET_BPS = 50.0  # the mark moved this much within the last minute
IV_OUTLIER_POINTS = 0.08  # 8 vol points away from the neighbouring strikes' smile
EXPIRY_SOON_HOURS = 12.0
BOOK_TIMEOUT_SECONDS = 2.5
OPTION_SYMBOL = re.compile(r"^([CP])-([A-Z]+)-(\d+(?:\.\d+)?)-(\d{6})$")


def _num(value: Any) -> Decimal | None:
    try:
        return None if value is None or value == "" else Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


def rupees(value: float | int | Decimal) -> str:
    """Rs with Indian digit grouping: Rs 2,55,000."""
    whole = round(abs(float(value)))
    digits = str(whole)
    if len(digits) > 3:
        head, tail = digits[:-3], digits[-3:]
        groups = []
        while len(head) > 2:
            groups.insert(0, head[-2:])
            head = head[:-2]
        digits = ",".join(([head] if head else []) + groups + [tail])
    return f"{'-' if float(value) < 0 else ''}Rs {digits}"


def _pct(bps: float) -> str:
    return f"{bps / 100:.2f}%"


def _price(value: Decimal | float) -> str:
    """A price with the decimals that matter: 47,081.0, 1,465.40, 57.739."""
    number = float(value)
    digits = 1 if abs(number) >= 1000 else 2 if abs(number) >= 100 else 3 if abs(number) >= 1 else 6
    return f"{number:,.{digits}f}"


def _contracts(n: int) -> str:
    return f"{n:,} contract" + ("" if n == 1 else "s")


# ---------------------------------------------------------------------- what-ifs


def what_if_state(
    service: GatewayService, principal: str, what_if: Mapping[str, Any], *, inr_per_usd: float
) -> StateSnapshot:
    """A copy of the key's state with the trader's what-ifs applied: positions replaced, every mark moved by
    ``move_pct`` (the day's P&L moves with the key's net delta: a delta approximation), and a day's loss set outright.
    The live cache is not touched."""
    base = service.state.snapshot(principal)
    market = base.market
    positions = dict(base.positions)
    net = base.net_delta_btc
    for symbol, size in (what_if.get("positions") or {}).items():
        product = service.store.product(str(symbol))
        if product is None:
            continue
        old = positions.pop(product.symbol, None)
        if old is not None and old.delta_btc is not None:
            net -= old.delta_btc
        size = int(size)
        if size:
            unit = market.unit_delta_btc(product)
            mark = market.mark(product.symbol) or Decimal(0)
            delta = None if unit is None else unit * size
            positions[product.symbol] = PositionView(size=size, entry_price=mark, mark_price=mark, delta_btc=delta)
            net += delta or Decimal(0)
    day_pnl = base.day_pnl_inr
    move = _num(what_if.get("move_pct"))
    if move:
        btc = market.underlying_price("BTC") or Decimal(0)
        day_pnl += int(net * btc * move / 100 * Decimal(str(inr_per_usd)))  # the move's P&L through the net delta
        moved = {s: m * (1 + move / 100) for s, m in market.marks.items()}
        market = replace(market, marks=moved)
    loss = _num(what_if.get("day_loss_inr"))
    if loss is not None:
        day_pnl = -abs(int(loss))
    return replace(base, market=market, positions=positions, net_delta_btc=net, day_pnl_inr=day_pnl)


# ---------------------------------------------------------------------- the controls, explained


def _status(check: OrderCheck, key: str, breached: bool) -> str:
    if CONTROL_REASONS[key] & set(check.decision.reasons):
        return "fail"
    if breached and check.context.risk_reducing:
        return "waived"  # risk-reducing orders pass every lane limit, so a bot can always get out
    return "pass"


def explain(check: OrderCheck, order: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Each control with its status and the numbers behind it. Cedar's reasons decide fail; the numbers say why."""
    ctx, lane, product = check.context, check.principal.lane, check.product
    mark = check.state.market.mark(product.symbol)
    kinds = ", ".join(KIND_LABELS.get(k, k) + "s" for k in lane.allowed_kinds)
    in_lane = product.underlying in lane.allowed_underlyings and product.contract_type in lane.allowed_kinds
    hedge_only = lane.perp_hedge_only and product.contract_type == PERPETUAL
    market_detail = (
        f"{product.symbol} is a {product.underlying} {KIND_LABELS.get(product.contract_type, product.contract_type)}; "
        f"this key trades {', '.join(lane.allowed_underlyings)} {kinds}"
        + (" (perpetuals only to hedge)" if lane.perp_hedge_only else "")
    )
    after = ctx.abs_net_delta_after_milli
    rows: list[dict[str, Any]] = [
        {"key": "market", "name": "Allowed market", "breached": not in_lane or hedge_only, "detail": market_detail},
        {
            "key": "order_type",
            "name": "Order type",
            "breached": ctx.order_type not in lane.allowed_order_types,
            "detail": f"{ctx.order_type.replace('_', ' ')}; this key sends "
            + " and ".join(t.replace("_order", "") for t in lane.allowed_order_types),
        },
        {
            "key": "size",
            "name": "Order size",
            "breached": ctx.size > lane.max_size,
            "detail": f"{_contracts(ctx.size)} asked; the lane allows {lane.max_size:,}",
        },
        _collar_row(ctx, order, mark),
        {
            "key": "leverage",
            "name": "Leverage",
            "breached": ctx.leverage_x100 > lane.max_leverage_x100,
            "detail": f"{ctx.leverage_x100 / 100:g}x; the lane allows {lane.max_leverage_x100 / 100:g}x",
        },
        {
            "key": "pace",
            "name": "Order rate",
            "breached": ctx.pace_1m > lane.max_pace_1m,
            "detail": f"this would be order {ctx.pace_1m} this minute; the lane allows {lane.max_pace_1m}",
        },
        {
            "key": "hours",
            "name": "Trading hours",
            "breached": not ctx.in_lane_hours,
            "detail": "inside the key's usual hours" if ctx.in_lane_hours else "outside the key's usual hours (IST)",
        },
        {
            "key": "exposure",
            "name": "Net exposure after the order",
            "breached": after > lane.max_net_delta_milli,
            "detail": f"net delta would be {after / 1000:.3f} BTC; the cap is {lane.max_net_delta_milli / 1000:g} BTC",
        },
        {
            "key": "day_loss",
            "name": "Day-loss cap",
            "breached": ctx.day_loss_inr >= lane.day_loss_cap_inr,
            "detail": f"loss today {rupees(ctx.day_loss_inr)}; the cap is {rupees(lane.day_loss_cap_inr)}",
        },
        {
            "key": "level",
            "name": "Safety level",
            "breached": check.principal.lane_mode in ("L3_RISK_REDUCING", "L4_FLATTEN", "FROZEN_2FA"),
            "detail": MODE_LABELS.get(check.principal.lane_mode, check.principal.lane_mode),
        },
    ]
    out = []
    for row in rows:
        breached = row.pop("breached")
        status = row.get("status") or _status(check, row["key"], breached)
        hit = sorted(CONTROL_REASONS[row["key"]] & set(check.decision.reasons))
        out.append(row | {"status": status, "reasons": hit})
    if check.decision.fail_safe:
        out.append(
            {
                "key": "fail_safe",
                "name": "Data the gate needs",
                "status": "fail",
                "detail": "prices are stale or a delta is unknown, so new risk is refused (exits still pass)",
                "reasons": [R.CHECK_ERROR_FAIL_SAFE],
            }
        )
    return out


def _collar_row(ctx: Any, order: Mapping[str, Any], mark: Decimal | None) -> dict[str, Any]:
    row: dict[str, Any] = {"key": "collar", "name": "Price collar", "breached": ctx.price_dev_bps > ctx.collar_bps}
    if not ctx.collar_bps:
        return row | {"status": "off", "detail": "options are not collared (their prices sit far from the mark)"}
    if order.get("order_type") == "market_order":
        return row | {"detail": f"market order: it fills at the touch; the collar ({_pct(ctx.collar_bps)}) "
                                "applies to limit prices"}  # fmt: skip
    if mark is None:
        return row | {"detail": "no live mark yet to measure the price against"}
    through = f"{_pct(ctx.price_dev_bps)} through" if ctx.price_dev_bps else "not through"
    return row | {"detail": f"limit {order.get('limit_price')} is {through} the mark {_price(mark)}; "
                            f"the collar allows {_pct(ctx.collar_bps)}"}  # fmt: skip


# ---------------------------------------------------------------------- safer orders


def _max_size_inside_delta(check: OrderCheck, side: str, upper: int) -> int:
    """The largest size up to ``upper`` that keeps the projected |net delta| inside the key's cap (0 if none)."""
    cap = check.principal.lane.max_net_delta_milli
    lo, hi = 0, upper
    while lo < hi:
        mid = (lo + hi + 1) // 2
        projected = risk.projected_abs_net_delta_milli(product=check.product, side=side, size=mid, state=check.state)
        if projected is not None and projected <= cap:
            lo = mid
        else:
            hi = mid - 1
    return lo


def _touch(market: LiveMarket | None, symbol: str, side: str) -> Decimal | None:
    quote = market.quote(symbol) if market is not None else None
    if quote is None:
        return None
    touch = quote.ask if side == "buy" else quote.bid
    return _num(touch if touch else quote.mark)


def safer_order(
    service: GatewayService, check: OrderCheck, order: Mapping[str, Any], market: LiveMarket | None
) -> dict[str, Any] | None:
    """An order like this one that passes: resized to the lane or the delta cap, priced inside the collar, a limit
    instead of a market order; or, when only risk-reducing orders pass, a reduce-only exit of the key's position.
    Each candidate is re-checked by the gate, so a suggestion is never something it would refuse."""
    reasons = set(check.decision.reasons)
    if not reasons or check.decision.allow:
        return None
    product, lane = check.product, check.principal.lane
    side = str(order.get("side"))
    alt = dict(order)
    changes: list[str] = []
    if reasons <= FIXABLE:
        for _ in range(3):  # each pass fixes what the gate still objects to
            current = service.check_order(check.principal.id, alt, state=check.state)
            if current is None:
                return None
            left = set(current.decision.reasons)
            if current.decision.allow:
                return {"kind": "resize", "order": alt, "changes": changes}
            if not left <= FIXABLE:
                return None
            if left & {R.SIZE_ABOVE_LANE, R.MANDATE_SIZE} and int(alt["size"]) > lane.max_size:
                changes.append(f"size {int(alt['size']):,} → {lane.max_size:,} contracts (the lane's largest order)")
                alt["size"] = lane.max_size
            if R.DELTA_ABOVE_LANE in left:
                fit = _max_size_inside_delta(current, side, int(alt["size"]))
                if fit < 1:
                    return None
                changes.append(f"size {int(alt['size']):,} → {fit:,} contracts (keeps net delta inside the cap)")
                alt["size"] = fit
            if R.PRICE_OUTSIDE_COLLAR in left:
                # The price the trader most likely meant: the live touch (the best ask for a buy, the best bid for a
                # sell), which fills now at a fair price; without a book, half-way inside the collar. Never the
                # collar's edge: a live mark moves between the check and the send.
                mark = current.state.market.mark(product.symbol)
                if mark is None:
                    return None
                touch = _touch(market, product.symbol, side)
                half = Decimal(current.context.collar_bps) / 20_000
                fair = touch if touch is not None else mark * (1 + half if side == "buy" else 1 - half)
                price = round_to_tick(product, fair, side=side)
                where = "the best ask" if side == "buy" else "the best bid"
                changes.append(
                    f"limit {alt.get('limit_price')} → {price} ({where if touch is not None else 'inside the collar'})"
                )
                alt["limit_price"] = price
            if R.ORDER_TYPE_NOT_IN_LANE in left and alt.get("order_type") == "market_order":
                touch = _touch(market, product.symbol, side)
                if touch is None:
                    return None
                price = round_to_tick(product, touch, side=side)
                changes.append(f"market order → limit at the touch {price}")
                alt |= {"order_type": "limit_order", "limit_price": price, "time_in_force": "gtc"}
        return None
    if reasons & EXIT_ONLY:
        position = check.state.positions.get(product.symbol)
        if position is None or not position.size:
            return None
        exit_order = {
            "product_symbol": product.symbol,
            "side": "sell" if position.size > 0 else "buy",
            "size": abs(position.size),
            "order_type": "market_order" if "market_order" in lane.allowed_order_types else "limit_order",
            "reduce_only": True,
        }
        if exit_order["order_type"] == "limit_order":
            touch = _touch(market, product.symbol, exit_order["side"])
            if touch is None:
                return None
            exit_order["limit_price"] = round_to_tick(product, touch, side=exit_order["side"])
        verdict = service.check_order(check.principal.id, exit_order, state=check.state)
        if verdict is not None and verdict.decision.allow:
            changes.append(f"only risk-reducing orders pass now: close the {position.size:+,} contract position")
            return {"kind": "exit", "order": exit_order, "changes": changes}
    return None


def hedge_order(service: GatewayService, check: OrderCheck, market: LiveMarket | None) -> dict[str, Any] | None:
    """A perpetual order that brings the key's net delta back to about zero, when it is at 80% of the cap or more (or
    the order was refused for exposure). It is re-checked by the gate: a hedge always reduces risk, so it passes."""
    state, lane = check.state, check.principal.lane
    net = state.net_delta_btc
    cap = Decimal(lane.max_net_delta_milli) / 1000
    if not net or (abs(net) < HEDGE_AT * cap and R.DELTA_ABOVE_LANE not in check.decision.reasons):
        return None
    underlyings = sorted(lane.allowed_underlyings, key=lambda u: u != "BTC")  # BTC first: deltas are in BTC
    perp = next(
        (p for u in underlyings if (p := service.store.product(f"{u}USD")) is not None and p.is_perpetual), None
    )
    unit = state.market.unit_delta_btc(perp) if perp is not None else None
    if perp is None or not unit:
        return None
    contracts = min(int(abs(net) / unit), lane.max_size)
    if contracts < 1:
        return None
    side = "sell" if net > 0 else "buy"
    hedge = {"product_symbol": perp.symbol, "side": side, "size": contracts, "order_type": "market_order"}
    if "market_order" not in lane.allowed_order_types:
        touch = _touch(market, perp.symbol, side)
        if touch is None:
            return None
        hedge |= {"order_type": "limit_order", "limit_price": round_to_tick(perp, touch, side=side)}
    verdict = service.check_order(check.principal.id, hedge, state=state)
    if verdict is None or not verdict.decision.allow:
        return None
    after = net - unit * contracts if side == "sell" else net + unit * contracts
    return {
        "order": hedge,
        "net_delta_before_btc": float(round(net, 4)),
        "net_delta_after_btc": float(round(after, 4)),
        "cap_btc": float(cap),
    }


# ---------------------------------------------------------------------- the live market's view


async def fetch_book(venue: Venue, symbol: str) -> dict[str, Any] | None:
    """Delta's public order book for the symbol (unsigned): production's on paper, testnet's on testnet."""
    if isinstance(venue, PaperVenue):
        rest = venue.live.rest
    elif isinstance(venue, DeltaTestnetVenue):
        rest = venue.rest
    else:
        return None
    try:
        payload = await asyncio.wait_for(rest.get_orderbook(symbol, depth=50), BOOK_TIMEOUT_SECONDS)
    except Exception:  # the check still answers; it just has no depth to show
        return None
    result = rest.result(payload)
    return result if isinstance(result, dict) else None


def book_impact(book: Mapping[str, Any] | None, order: Mapping[str, Any]) -> dict[str, Any] | None:
    """Walk the book for this size: what fills now, at what average price, and how far that is from the mid."""
    if not book:
        return None
    side, size = str(order.get("side")), int(order.get("size") or 0)
    raw = book.get("sell" if side == "buy" else "buy") or []  # a buy takes the asks, a sell the bids
    levels = [(price, int(lv.get("size") or 0)) for lv in raw if (price := _num(lv.get("price"))) is not None]
    levels = [(price, size) for price, size in levels if size > 0]
    best_bid = _num((book.get("buy") or [{}])[0].get("price"))
    best_ask = _num((book.get("sell") or [{}])[0].get("price"))
    if not levels or best_bid is None or best_ask is None or size <= 0:
        return None
    limit = _num(order.get("limit_price")) if order.get("order_type") == "limit_order" else None
    left, cost, used = size, Decimal(0), 0
    for price, available in levels:
        if limit is not None and (price > limit if side == "buy" else price < limit):
            break
        take = min(left, available)
        cost += price * take
        left -= take
        used += 1
        if not left:
            break
    filled = size - left
    mid = (best_bid + best_ask) / 2
    vwap = cost / filled if filled else None
    slippage = None if vwap is None else float(abs(vwap - mid) / mid * 10_000)
    return {
        "filled_now": filled,
        "rests_or_unfilled": left,
        "average_price": None if vwap is None else float(round(vwap, 6)),
        "slippage_bps": None if slippage is None else round(slippage, 1),
        "levels": used,
        "book_depth_contracts": sum(s for _, s in levels),
    }


def _option_parts(symbol: str) -> tuple[str, str, Decimal, str] | None:
    match = OPTION_SYMBOL.match(symbol)
    if match is None:
        return None
    return match.group(1), match.group(2), Decimal(match.group(3)), match.group(4)


def _smile_gap(market: LiveMarket, symbol: str) -> float | None:
    """How far this option's mark IV sits from the line through its neighbouring strikes (same expiry)."""
    parts = _option_parts(symbol)
    quote = market.quote(symbol)
    if parts is None or quote is None or quote.mark_iv is None:
        return None
    _, asset, strike, expiry = parts
    smile = []
    for other in market.quotes():
        p = _option_parts(other.symbol)
        if p is not None and p[1] == asset and p[3] == expiry and other.mark_iv and other.symbol != symbol:
            smile.append((p[2], other.mark_iv))
    below = max((s for s in smile if s[0] < strike), default=None)
    above = min((s for s in smile if s[0] > strike), default=None)
    if below is None or above is None:
        return None
    weight = float((strike - below[0]) / (above[0] - below[0]))
    expected = below[1] + (above[1] - below[1]) * weight
    return quote.mark_iv - expected


def market_view(
    market: LiveMarket | None, product: Product, order: Mapping[str, Any], impact: Mapping[str, Any] | None
) -> tuple[dict[str, Any] | None, list[dict[str, str]]]:
    """The live quote and the market warnings for this order: advice from Delta's live data, never a block."""
    warnings: list[dict[str, str]] = []
    quote = market.quote(product.symbol) if market is not None else None
    if quote is None:
        return None, warnings
    spread_bps = None
    if quote.bid and quote.ask:
        mid = (quote.bid + quote.ask) / 2
        spread_bps = round((quote.ask - quote.bid) / mid * 10_000, 1)
    range_bps = round(market.minute_range(symbol=product.symbol) / quote.mark * 10_000, 1) if quote.mark else None
    view = {
        "symbol": product.symbol,
        "source": market.source,
        "mark": quote.mark,
        "bid": quote.bid,
        "ask": quote.ask,
        "spread_bps": spread_bps,
        "change_24h_pct": quote.change_24h_pct,
        "range_1m_bps": range_bps,
        "mark_iv": quote.mark_iv,
    }
    if product.is_option:
        width = (quote.ask - quote.bid) / quote.mark if quote.bid and quote.ask else 0.0
        if width > WIDE_OPTION_SPREAD:
            warnings.append({"code": "WIDE_SPREAD", "text": f"the option's bid-ask is {width:.0%} of its price: "
                             "a market order pays much of that"})  # fmt: skip
        gap = _smile_gap(market, product.symbol)
        view["smile_gap_vol_points"] = None if gap is None else round(gap * 100, 1)
        if gap is not None and abs(gap) > IV_OUTLIER_POINTS:
            richer = "richer" if gap > 0 else "cheaper"
            warnings.append({"code": "IV_OUTLIER", "text": f"its implied volatility is {abs(gap) * 100:.1f} points "
                             f"{richer} than the neighbouring strikes: the price looks off the smile"})  # fmt: skip
        if product.settlement_time:
            try:
                expiry = datetime.fromisoformat(product.settlement_time.replace("Z", "+00:00"))
                hours = (expiry - datetime.now(UTC)).total_seconds() / 3600
            except ValueError:
                hours = None
            if hours is not None and 0 < hours < EXPIRY_SOON_HOURS:
                warnings.append({"code": "EXPIRES_SOON", "text": f"it expires in {hours:.1f} hours: gamma is high "
                                 "and the price can jump"})  # fmt: skip
    elif spread_bps is not None and spread_bps > WIDE_SPREAD_BPS:
        warnings.append({"code": "WIDE_SPREAD", "text": f"the spread is {spread_bps:.0f} bps wide right now"})
    if range_bps is not None and range_bps > FAST_MARKET_BPS:
        warnings.append({"code": "FAST_MARKET", "text": f"the mark moved {range_bps:.0f} bps in the last minute"})
    if impact and order.get("order_type") == "market_order":
        if impact["rests_or_unfilled"]:
            warnings.append({"code": "THIN_BOOK", "text": f"the visible book holds {impact['book_depth_contracts']:,} "
                             f"contracts: {impact['rests_or_unfilled']:,} of yours would not fill now"})  # fmt: skip
        elif impact["slippage_bps"] is not None and impact["slippage_bps"] > THIN_BOOK_BPS:
            warnings.append({"code": "THIN_BOOK", "text": f"this size walks {impact['levels']} price levels and costs "
                             f"about {impact['slippage_bps']:.0f} bps against the mid"})  # fmt: skip
    return view, warnings


# ---------------------------------------------------------------------- the report


def report(
    service: GatewayService,
    check: OrderCheck,
    order: Mapping[str, Any],
    *,
    market: LiveMarket | None,
    book: Mapping[str, Any] | None,
    watch: Mapping[str, Any] | None = None,
    what_if: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    decision = check.decision
    impact = book_impact(book, order)
    view, warnings = market_view(market, check.product, order, impact)
    if decision.allow:
        verdict = "caution" if warnings else "green"
    else:
        verdict = "held" if decision.hold_for_2fa else "blocked"
    state, lane = check.state, check.principal.lane
    return {
        "verdict": verdict,
        "decision": "allow" if decision.allow else "hold" if decision.hold_for_2fa else "deny",
        "reasons": list(decision.reasons),
        "fail_safe": decision.fail_safe,
        "risk_reducing": check.context.risk_reducing,
        "principal": {
            "id": check.principal.id,
            "label": check.principal.label,
            "kind": check.principal.kind,
            "mode": check.principal.lane_mode,
        },
        "order": dict(order),
        "controls": explain(check, order),
        "market": view,
        "impact": impact,
        "warnings": warnings,
        "alternative": safer_order(service, check, order, market),
        "hedge": hedge_order(service, check, market),
        "position": {
            "symbol_size": state.positions[check.product.symbol].size if check.product.symbol in state.positions else 0,
            "net_delta_btc": float(round(state.net_delta_btc, 4)),
            "net_delta_cap_btc": lane.max_net_delta_milli / 1000,
            "day_pnl_inr": state.day_pnl_inr,
            "day_loss_cap_inr": lane.day_loss_cap_inr,
        },
        "watch": None
        if not watch
        else {
            "p_value": watch.get("p_value"),
            "alpha": watch.get("alpha"),
            "ts": watch.get("ts"),
            "model": watch.get("forecaster"),
            "threshold": watch.get("threshold"),
            "alarm": watch.get("alarm"),
            "calibrating": watch.get("calibrating"),
            "top_feature": watch.get("top_feature"),
            "top": (watch.get("features") or {}).get(watch.get("top_feature") or ""),
        },
        "what_if": dict(what_if) if what_if else None,
        "latency_us": decision.cedar_us,
    }
