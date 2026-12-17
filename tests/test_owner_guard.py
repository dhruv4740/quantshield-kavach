"""A public link's protection: owner actions need the team's PIN, visitors share rate limits, the owner can reset the
demo, and without a PIN nothing changes."""

import httpx
import pyotp
import pytest
from pydantic import SecretStr

from kavach.config import Settings
from kavach.gateway.app import KavachHTTPError, OwnerGuard
from kavach.server import create_server_app

ADMIN = {"kavach-admin": "admin"}
PIN = "481516"
OWNER = {**ADMIN, "kavach-owner-pin": PIN}
SECRET = pyotp.random_base32()
KEYS = "riya-7f2a:tok-riya,agent-01:tok-agent,fleet:tok-fleet"


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch):
    for name in Settings.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)


def settings(pin: str | None = PIN) -> Settings:
    return Settings(
        _env_file=None,
        kavach_client_keys=SecretStr(KEYS),
        kavach_admin_token=SecretStr("admin"),
        totp_secret=SecretStr(SECRET),
        kavach_owner_pin=SecretStr(pin) if pin else None,
        forecaster="ewma",
    )


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def code_of(error: pytest.ExceptionInfo[KavachHTTPError]) -> tuple[int, str]:
    return error.value.status_code, error.value.code


def test_the_pin_is_checked_and_guessing_locks_owner_actions():
    clock = Clock()
    guard = OwnerGuard(PIN, clock=clock)
    guard.check(PIN)  # the owner passes
    assert guard.is_owner(f" {PIN} ") and not guard.is_owner("000000") and not guard.is_owner(None)
    with pytest.raises(KavachHTTPError) as missing:
        guard.check(None)
    assert code_of(missing) == (403, "OWNER_PIN_REQUIRED") and "Owner mode" in missing.value.message
    for _ in range(4):
        with pytest.raises(KavachHTTPError) as wrong:
            guard.check("000000")
        assert code_of(wrong) == (403, "OWNER_PIN_INVALID")
    with pytest.raises(KavachHTTPError):
        guard.check("111111")  # the fifth wrong PIN in ten minutes locks owner actions
    with pytest.raises(KavachHTTPError) as locked:
        guard.check(PIN)  # even the right PIN waits out the lock
    assert code_of(locked) == (429, "OWNER_LOCKED")
    clock.now += 601
    guard.check(PIN)


def test_visitors_share_a_per_minute_limit():
    clock = Clock()
    guard = OwnerGuard(PIN, limits={"check": 3, "write": 2}, clock=clock)
    for _ in range(3):
        guard.allow("check")
    with pytest.raises(KavachHTTPError) as limited:
        guard.allow("check")
    assert code_of(limited) == (429, "RATE_LIMITED") and "try again in" in limited.value.message
    guard.allow("write")  # each kind has its own budget
    clock.now += 60
    guard.allow("check")  # the window slides


def test_without_a_pin_nothing_is_locked_or_limited():
    guard = OwnerGuard(None, limits={"check": 1})
    guard.check(None)
    for _ in range(5):
        guard.allow("check")
    assert not guard.enabled and not guard.is_owner("anything")


async def test_a_public_server_locks_owner_actions_and_lets_visitors_try_everything_else(tmp_path):
    app = create_server_app(settings(), db=tmp_path / "kavach.duckdb")
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://kavach") as client:
            status = (await client.get("/kavach/console/status", headers=ADMIN)).json()
            assert status["owner_pin"] is True and status["owner"] is False
            assert (await client.get("/kavach/console/status", headers=OWNER)).json()["owner"] is True

            # a visitor cannot freeze a key, resume one, or change a lane or a drift budget
            freeze = {"mode": "FROZEN_2FA", "cause": "a visitor"}
            refused = await client.post("/kavach/keys/fleet/mode", json=freeze, headers=ADMIN)
            assert refused.status_code == 403 and refused.json()["error"]["code"] == "OWNER_PIN_REQUIRED"
            for path in ("/kavach/keys/fleet/resume", "/kavach/lanes/fleet/learn", "/kavach/watch/fleet/alpha"):
                assert (await client.post(path, json={}, headers=ADMIN)).status_code == 403, path
            wrong = await client.post(
                "/kavach/keys/fleet/mode", json=freeze, headers={**ADMIN, "kavach-owner-pin": "1"}
            )
            assert wrong.json()["error"]["code"] == "OWNER_PIN_INVALID"

            # ... but can check an order, place one through the gate, and run the desk
            check = {"principal": "fleet", "product_symbol": "BTCUSD", "side": "buy", "size": 1,
                     "order_type": "limit_order", "limit_price": "60000"}  # fmt: skip
            assert (await client.post("/kavach/console/check", json=check, headers=ADMIN)).status_code == 200
            assert (await client.post("/kavach/console/order", json=check, headers=ADMIN)).status_code == 200
            assert (await client.post("/kavach/desk/start", json={}, headers=ADMIN)).status_code == 202

            # the owner freezes a key, then resets the demo with a TOTP code
            frozen = await client.post("/kavach/keys/fleet/mode", json=freeze, headers=OWNER)
            assert frozen.status_code == 200 and frozen.json()["mode"] == "FROZEN_2FA"
            no_code = await client.post("/kavach/console/reset", json={"code": "000000"}, headers=OWNER)
            assert no_code.status_code == 403 and no_code.json()["error"]["code"] == "TOTP_INVALID"
            assert (await client.post("/kavach/console/reset", json={}, headers=ADMIN)).status_code == 403
            reset = await client.post("/kavach/console/reset", json={"code": pyotp.TOTP(SECRET).now()}, headers=OWNER)
            body = reset.json()
            assert reset.status_code == 200 and body["desk_stopped"] is True and body["drift_reset"] is False
            assert "fleet" in body["keys_back_to_normal"] and body["orders_cancelled"] is True
            ladder = (await client.get("/kavach/ladder", headers=ADMIN)).json()
            assert all(info["mode"] == "NORMAL" for info in ladder["modes"].values())
            assert not (await client.get("/kavach/desk", headers=ADMIN)).json()["running"]


async def test_visitors_hit_the_shared_limit_and_the_owner_does_not(tmp_path):
    app = create_server_app(settings(), db=tmp_path / "kavach.duckdb")
    async with app.router.lifespan_context(app):
        app.state.owner_guard = OwnerGuard(PIN, limits={"check": 2, "write": 1})
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://kavach") as client:
            check = {"principal": "fleet", "product_symbol": "BTCUSD", "side": "buy", "size": 1,
                     "order_type": "limit_order", "limit_price": "60000"}  # fmt: skip
            codes = [
                (await client.post("/kavach/console/check", json=check, headers=ADMIN)).status_code for _ in range(3)
            ]
            assert codes == [200, 200, 429]
            assert (await client.post("/kavach/console/check", json=check, headers=OWNER)).status_code == 200
            assert (await client.post("/kavach/scenarios/s3", json={}, headers=ADMIN)).status_code == 202
            limited = await client.post("/kavach/scenarios/s2", json={}, headers=ADMIN)
            assert limited.status_code == 429 and limited.json()["error"]["code"] == "RATE_LIMITED"


async def test_without_a_pin_the_server_behaves_as_before(tmp_path):
    app = create_server_app(settings(pin=None), db=tmp_path / "kavach.duckdb")
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://kavach") as client:
            assert (await client.get("/kavach/console/status", headers=ADMIN)).json()["owner_pin"] is False
            freeze = {"mode": "FROZEN_2FA", "cause": "the owner"}
            assert (await client.post("/kavach/keys/fleet/mode", json=freeze, headers=ADMIN)).status_code == 200
