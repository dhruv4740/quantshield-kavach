"""Demo principals and their starting lanes.

Riya's lane matches the lane card in the finals deck (BTC weekly options, perps only to hedge, at most 2 lots of 100
contracts per leg, net delta at most 0.30 BTC, at most 20 orders a minute, a Rs 15,000 day-loss cap she set herself).
Phase 4 replaces these hand-written lanes with lanes learned from a shadow week and approved with TOTP.
"""

from __future__ import annotations

from kavach.delta.models import CALL, PERPETUAL, PUT
from kavach.gateway.entities import Lane, PrincipalRecord

RIYA_ID = "riya-7f2a"
AGENT_ID = "agent-01"
FLEET_ID = "fleet"
STRATEGY_ID = "btc-3x-trend"

RIYA = PrincipalRecord(
    id=RIYA_ID,
    lane=Lane(
        allowed_underlyings=("BTC",),
        allowed_kinds=(CALL, PUT, PERPETUAL),
        perp_hedge_only=True,
        allowed_order_types=("limit_order", "market_order"),
        max_size=200,
        max_leverage_x100=1000,
        max_pace_1m=20,
        max_net_delta_milli=300,
        day_loss_cap_inr=15_000,
    ),
    l4_enabled=True,
    archetype="options_seller",
    label="Riya's BTC strangle bot",
)

AGENT = PrincipalRecord(
    id=AGENT_ID,
    lane=Lane(
        allowed_underlyings=("BTC",),
        allowed_kinds=(PERPETUAL,),
        allowed_order_types=("limit_order",),
        max_size=10,
        max_leverage_x100=500,
        max_pace_1m=10,
        max_net_delta_milli=50,
        day_loss_cap_inr=5_000,
    ),
    archetype="agent_default",
    label="AI trading agent (MCP)",
)

FLEET = PrincipalRecord(
    id=FLEET_ID,
    lane=Lane(
        allowed_underlyings=("BTC", "ETH"),
        allowed_kinds=(PERPETUAL,),
        max_size=10,  # 0.01 BTC, about $46 margin at $46k and 10x
        max_leverage_x100=1000,
        max_pace_1m=60,
        max_net_delta_milli=1_000,
        day_loss_cap_inr=50_000,
    ),
    archetype="perp_grid",
    label="Normal fleet",
)

BTC_3X_TREND = PrincipalRecord(
    id=STRATEGY_ID,
    kind="Strategy",
    lane=Lane(
        allowed_underlyings=("BTC",),
        allowed_kinds=(PERPETUAL,),
        max_size=1_000,
        max_leverage_x100=300,
        max_pace_1m=10,
        max_net_delta_milli=5_000,
        day_loss_cap_inr=100_000,
    ),
    archetype="trend_follower",
    label="BTC 3x Trend (Marketplace)",
)

DEMO_PRINCIPALS = (RIYA, AGENT, FLEET, BTC_3X_TREND)
