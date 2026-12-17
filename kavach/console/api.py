"""Console routes for the dashboard (owner only, like every /kavach route but health).

- ``GET /kavach/console/status``: venue, where prices come from, alert channel, whether 2FA is set up, and whether
  the gate's own data is fresh (on testnet, how its feed is doing).
- ``GET /kavach/market``: the live watchlist (Delta India's public prices, or testnet's).
- ``GET /kavach/account``: the paper account, or the testnet account read from Delta.
- ``POST /kavach/console/check``: the pre-trade check. The gate's decision for an order that is not sent, each control
  with its numbers, a safer order, a hedge, and the live market's warnings, with what-ifs on the key's state.
- ``GET /kavach/console/impact``: the numbers behind "Impact for Delta" (live refusals, the last crash backtest).
- ``GET /kavach/market/options``: the live option chain, for picking a contract to check.
- ``POST /kavach/console/order`` and ``/cancel``: the order ticket. The order goes through the same gate as a bot's,
  as the key the owner picks; nothing here can skip a check.
- ``GET /kavach/desk``, ``POST /kavach/desk/start``, ``/stop`` and ``/mistake``: the sample desk on live prices, and
  one of the mistakes real bots make, sent through the gate when the owner clicks it.
- ``POST /kavach/console/reset``: the team's reset between visitors (owner PIN and TOTP): stop the desk and the replay,
  cancel resting orders, put every key back to Normal and start the drift watch afresh.

On a public link (KAVACH_OWNER_PIN set) checks and writes count against limits every visitor shares; see
``kavach.gateway.app.OwnerGuard``.
"""

from __future__ import annotations

import time
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from kavach.console.account import account_view
from kavach.console.check import fetch_book, report, what_if_state
from kavach.console.impact import backtest_numbers, live_numbers, option_chain
from kavach.delta.models import CANCEL_EVERY_KIND
from kavach.gateway.app import (
    OWNER_HEADER,
    KavachHTTPError,
    json_body,
    owner_guard,
    require_admin,
    require_owner,
    visitor_limit,
)
from kavach.gateway.service import GatewayService
from kavach.sims.bots.live_desk import MISTAKES, LiveDesk
from kavach.sims.principals import FLEET_ID
from kavach.venue.replay import ReplayVenue
from kavach.watch.ladder import NORMAL

ORDER_TYPES = ("limit_order", "market_order")
MAX_TICKET_SIZE = 1_000_000  # a sanity bound on the form; the lane's own size limit is the real check


def _service(request: Request) -> GatewayService:
    return request.app.state.gateway


def _api_key(request: Request, principal: Any) -> str:
    record = _service(request).store.principal(str(principal or ""))
    if record is None:
        raise KavachHTTPError(404, "UNKNOWN_KEY", f"no key {principal}")
    if record.kind != "ApiKey":
        raise KavachHTTPError(400, "bad_request", "the ticket trades as an API key, not as a Marketplace strategy")
    return record.id


def ticket_order(body: dict[str, Any]) -> dict[str, Any]:
    """The order fields the ticket may send, checked for shape only (the gate checks the risk)."""
    side = body.get("side")
    order_type = body.get("order_type", "limit_order")
    if side not in ("buy", "sell") or order_type not in ORDER_TYPES:
        raise KavachHTTPError(400, "bad_request", "side must be buy or sell and order_type limit_order or market_order")
    try:
        size = int(body.get("size"))
    except (TypeError, ValueError) as exc:
        raise KavachHTTPError(400, "bad_request", "size must be a whole number of contracts") from exc
    if not 1 <= size <= MAX_TICKET_SIZE:
        raise KavachHTTPError(400, "bad_request", "size must be at least 1 contract")
    order: dict[str, Any] = {
        "product_symbol": str(body.get("product_symbol") or ""),
        "side": side,
        "size": size,
        "order_type": order_type,
        "client_order_id": f"console-{int(time.time() * 1000) % 10**12}",
    }
    if order_type == "limit_order":
        price = str(body.get("limit_price") or "").strip()
        try:
            if float(price) <= 0:
                raise ValueError
        except ValueError as exc:
            raise KavachHTTPError(400, "bad_request", "a limit order needs a positive limit_price") from exc
        order |= {"limit_price": price, "time_in_force": body.get("time_in_force") or "gtc"}
    for flag in ("post_only", "reduce_only"):
        if body.get(flag):
            order[flag] = True
    return order


MOVE_LIMIT_PCT = 50.0


def what_if_input(raw: Any) -> dict[str, Any] | None:
    """The trader's what-ifs, checked for shape: positions {symbol: contracts}, a move in percent, a day's loss."""
    if not raw:
        return None
    if not isinstance(raw, dict):
        raise KavachHTTPError(400, "bad_request", "what_if must be an object")
    out: dict[str, Any] = {}
    try:
        if raw.get("positions"):
            out["positions"] = {str(k): int(v) for k, v in dict(raw["positions"]).items()}
        if raw.get("move_pct") not in (None, "", 0):
            move = float(raw["move_pct"])
            if not -MOVE_LIMIT_PCT <= move <= MOVE_LIMIT_PCT:
                raise ValueError
            out["move_pct"] = move
        if raw.get("day_loss_inr") not in (None, ""):
            out["day_loss_inr"] = abs(int(raw["day_loss_inr"]))
    except (TypeError, ValueError) as exc:
        message = "what_if: positions are whole contracts and a move is -50 to 50%"
        raise KavachHTTPError(400, "bad_request", message) from exc
    return out or None


def _drift_model(state: Any) -> dict[str, Any] | None:
    """Which model serves the drift watch right now (Toto 2, or the EWMA it falls back to), for the console's label."""
    watcher = getattr(state, "watcher", None)
    if watcher is None:
        return None
    status = watcher.status()
    return {
        "model": status["forecaster_model"],
        "toto_active": status["toto_active"],
        "note": status["forecaster_note"],
        "restarts": status["toto_restarts"],
    }


def _gate_data(state: Any, service: GatewayService) -> dict[str, Any]:
    """Whether the gate's own data is fresh and, on testnet, how its feed is doing. The prices above come from the
    console's display feed, so they can look live while the gate refuses new risk because its own feed is down."""
    feed = getattr(state, "state_feed", None)
    return {"stale": service.state.is_stale(), "feed": feed.health.as_dict() if feed is not None else None}


def _desk(request: Request) -> LiveDesk | None:
    return getattr(request.app.state, "desk", None)


def create_console_router() -> APIRouter:
    router = APIRouter(prefix="/kavach", dependencies=[Depends(require_admin)])

    @router.get("/console/status")
    async def status(request: Request) -> dict[str, Any]:
        state = request.app.state
        settings = getattr(state, "settings", None)
        market = getattr(state, "market", None)
        service = _service(request)
        return {
            "venue": service.venue.name,
            "prices": None if market is None else {"source": market.source, "age_seconds": market.age()},
            "alerts": {
                "channel": getattr(state, "alert_channel", "console"),
                "lang": getattr(settings, "alert_lang", None),
            },
            "owner_2fa": getattr(settings, "totp_secret", None) is not None,
            "collar_bps": service.collar_bps,
            "keys": len(service.store.snapshot().principals),
            "products": len(service.store.snapshot().products),
            "started_at": state.started_at,
            "inr_per_usd": getattr(settings, "inr_per_usd", None),
            "drift": _drift_model(state),
            "gate": _gate_data(state, service),
            "owner_pin": owner_guard(request).enabled,
            "owner": owner_guard(request).is_owner(request.headers.get(OWNER_HEADER)),
        }

    @router.get("/market")
    async def market(request: Request) -> dict[str, Any]:
        live = getattr(request.app.state, "market", None)
        if live is None:
            return {"source": None, "age_seconds": None, "quotes": []}
        return live.snapshot()

    @router.get("/market/options")
    async def options(request: Request, underlying: str = "BTC") -> dict[str, Any]:
        return option_chain(getattr(request.app.state, "market", None), underlying.upper())

    @router.get("/console/impact")
    async def impact(request: Request) -> dict[str, Any]:
        settings = getattr(request.app.state, "settings", None)
        rate = float(getattr(settings, "inr_per_usd", 85.0))
        scenarios = getattr(request.app.state, "scenarios", None)
        return {
            "live": live_numbers(_service(request), rate),
            "backtest": backtest_numbers(scenarios.runs if scenarios is not None else {}),
            "inr_per_usd": rate,
        }

    @router.get("/account")
    async def account(request: Request) -> dict[str, Any]:
        settings = getattr(request.app.state, "settings", None)
        rate = float(getattr(settings, "inr_per_usd", 85.0))
        service = _service(request)
        testnet = getattr(request.app.state, "testnet_account", None)
        return await account_view(service.venue, testnet, rate, service.state)

    @router.post("/console/check", dependencies=[Depends(visitor_limit("check"))])
    async def check(request: Request) -> dict[str, Any]:
        body = await json_body(request)
        service = _service(request)
        principal = str(body.get("principal") or "")
        if service.store.principal(principal) is None:
            raise KavachHTTPError(404, "UNKNOWN_KEY", f"no key {principal}")
        order = ticket_order(body)
        order.pop("client_order_id", None)
        what_if = what_if_input(body.get("what_if"))
        settings = getattr(request.app.state, "settings", None)
        rate = float(getattr(settings, "inr_per_usd", 85.0))
        state = what_if_state(service, principal, what_if, inr_per_usd=rate) if what_if else None
        result = service.check_order(principal, order, state=state)
        if result is None:
            raise KavachHTTPError(404, "UNKNOWN_PRODUCT", f"no product {order['product_symbol']}")
        book = await fetch_book(service.venue, result.product.symbol)
        watcher = getattr(request.app.state, "watcher", None)
        watch = watcher.latest.get(principal) if watcher is not None else None
        market = getattr(request.app.state, "market", None)
        return report(service, result, order, market=market, book=book, watch=watch, what_if=what_if)

    @router.post("/console/order", dependencies=[Depends(visitor_limit("write"))])
    async def place(request: Request) -> JSONResponse:
        body = await json_body(request)
        principal = _api_key(request, body.get("principal"))
        result = await _service(request).place_order(principal, ticket_order(body))
        return JSONResponse({"status": result.status_code, "response": result.payload})

    @router.post("/console/cancel", dependencies=[Depends(visitor_limit("write"))])
    async def cancel(request: Request) -> JSONResponse:
        body = await json_body(request)
        principal = _api_key(request, body.get("principal"))
        try:
            order = {"id": int(body.get("id")), "product_id": body.get("product_id")}
        except (TypeError, ValueError) as exc:
            raise KavachHTTPError(400, "bad_request", "id must be an order id") from exc
        result = await _service(request).cancel_order(principal, order)
        return JSONResponse({"status": result.status_code, "response": result.payload})

    @router.get("/desk")
    async def desk_status(request: Request) -> dict[str, Any]:
        desk = _desk(request)
        return desk.status() if desk is not None else {"running": False, "principal": FLEET_ID}

    @router.post("/desk/start", status_code=202, dependencies=[Depends(visitor_limit("write"))])
    async def desk_start(request: Request) -> dict[str, Any]:
        service = _service(request)
        if isinstance(service.venue, ReplayVenue) and service.venue.name == "replay":
            raise KavachHTTPError(409, "REPLAY_VENUE", "the sample desk needs live prices; this server runs the replay")
        body = await json_body(request)
        desk = _desk(request)
        if desk is not None and desk.running:
            return desk.status()
        desk = LiveDesk(service, mistakes=body.get("mistakes") is True)
        request.app.state.desk = desk
        desk.start()
        return desk.status()

    @router.post("/desk/mistake", dependencies=[Depends(visitor_limit("write"))])
    async def desk_mistake(request: Request) -> dict[str, Any]:
        desk = _desk(request)
        if desk is None or not desk.running:
            raise KavachHTTPError(409, "DESK_NOT_RUNNING", "start the sample desk first")
        kind = (await json_body(request)).get("kind")
        if kind not in MISTAKES:
            raise KavachHTTPError(400, "bad_request", f"kind must be one of {list(MISTAKES)}")
        return await desk.mistake_once(kind)

    @router.post("/desk/stop", status_code=202, dependencies=[Depends(visitor_limit("write"))])
    async def desk_stop(request: Request) -> dict[str, Any]:
        desk = _desk(request)
        if desk is None or not desk.running:
            raise KavachHTTPError(409, "DESK_NOT_RUNNING", "the sample desk is not running")
        await desk.stop()
        return desk.status()

    @router.post("/console/reset", dependencies=[Depends(require_owner)])
    async def reset_demo(request: Request) -> dict[str, Any]:
        """Back to a clean demo after a visitor's session. Needs the owner's TOTP as well as the PIN: it lowers keys
        out of L3, L4 and FROZEN_2FA, which is the owner's call everywhere else too."""
        body = await json_body(request)
        service = _service(request)
        if not service.verify_owner_code(str(body.get("code") or "")):
            raise KavachHTTPError(403, "TOTP_INVALID", "invalid TOTP code")
        state = request.app.state
        desk = _desk(request)
        desk_stopped = bool(desk is not None and desk.running)
        if desk is not None and desk_stopped:
            await desk.stop()
        scenarios = getattr(state, "scenarios", None)
        replay_stopped = bool(scenarios is not None and scenarios.stop())
        cancel = await service.cancel_all(FLEET_ID, dict(CANCEL_EVERY_KIND))  # every resting order on the account
        ladder = getattr(state, "ladder", None)
        resumed = []
        if ladder is not None:
            for key, info in ladder.ladder.modes().items():
                if info["mode"] != NORMAL:
                    ladder.resume(key)
                    resumed.append(key)
        # Drift calibration takes about 17 minutes at alpha 0.001 (1,000 scores), so a reset between judges keeps it
        # unless the owner asks for a fresh start with {"recalibrate": true}.
        watcher = getattr(state, "watcher", None)
        recalibrate = watcher is not None and body.get("recalibrate") is True
        if recalibrate:
            watcher.reset_drift()
        return {
            "desk_stopped": desk_stopped,
            "replay_stopped": replay_stopped,
            "orders_cancelled": cancel.status_code == 200,
            "keys_back_to_normal": resumed,
            "drift_reset": recalibrate,
        }

    return router
