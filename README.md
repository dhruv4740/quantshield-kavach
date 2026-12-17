# KAVACH: pre-trade safety for Delta Exchange India

**A valid API key can still send the wrong order; KAVACH stops it before it reaches Delta.**

**Live prototype: https://kavach.tail51db02.ts.net**. It runs on Delta India testnet with live prices and places real
orders that get real order IDs (test funds).

Team QuantShield: Deven Mahajan (lead), Shubham Chavan, Akshat Kumar, Dhruv Kothari. Delta Exchange × Techfest, IIT
Bombay: the Algo Trading Innovation Challenge.

![Check an order: a fat-finger order refused, with the safer order ready to send](docs/images/check-an-order.png)

On the default **fleet** key, **Fat finger** requests 100 BTCUSD contracts. KAVACH refuses the order and offers
10 contracts instead, about $46 in margin at a BTC price of $46,000 and 10× leverage.

## 60-second judge path

1. Open the live link and go to **Check an order**.
2. Press the **Fat finger** preset.
3. See the refusal, the reasons and the safer order.
4. Press **Place it** on the safer order to get a real Delta testnet order ID.
5. Open **Guardrails** and the drift watch to see the controls and the alarm.

## What is live vs simulated

- **Live:** Delta India testnet prices and orders, the Cedar gate, drift watch on live telemetry.
- **Seeded or modelled:** demo lane histories, option prices in the crash replay, the Impact projection assumptions.

## How a decision flows

A bot changes one base URL and sends one `kavach-key` header. The gateway checks each order against the key's lane
(learned limits, compiled to Cedar) and a live risk state fed by Delta's private WebSocket. No model sits in the
order path. Allowed orders are signed and sent to Delta. Refused ones return HTTP 403 with reason codes and a safer
order. Beside the stream, drift watch can raise a safety ladder (alert, throttle, risk-reducing only, flatten), and a
frozen key needs the owner's 2FA.

## Evidence

| Claim | Evidence |
|---|---|
| Orders reach **Delta India testnet** | Allowed orders return Delta's real order IDs (for example `2182377367`, sent from Check an order). Refused ones never leave KAVACH. |
| Exchange-side backstop | We stopped KAVACH with an order resting, and Delta cancelled it 12 s later (`cancelled_due_to_deadman_switch_trigger`, order `2182312339`). |
| Under a millisecond per order | Median time KAVACH adds is under 1 ms (Cedar alone about 0.3 ms; p99 under 2.5 ms). Delta testnet's own round trip measured 274 ms. |
| 10 Oct 2025 crash: one replayed scenario, BTC marks historical, option prices and account modelled | Without KAVACH the short-strangle bot is liquidated and loses **₹71,811**. With KAVACH it stops at its owner's cap and loses **₹16,478**. All **31** duplicate hedges of its retry storm are refused. |
| Engineering | 565 tests. CI runs lint, tests and the console build on every push. Signing refuses every production host, and a test proves it. |

## Limits

- Testnet only: signing refuses every production host.
- The crash replay is a single scenario with modelled option prices and account, not a forecast of live results.
- The AI-agent and Marketplace incidents, and the people in the stories, are modelled and labelled as such in the app.

## Run it

You need Python 3.12 with [uv](https://docs.astral.sh/uv/), and Node 20.19 or newer.

```powershell
uv sync
uv run python -m kavach.tools.setup_env    # creates .env and fills the local tokens and the owner's 2FA secret
uv run python -m kavach.tools.owner_2fa    # shows the owner's 2FA as a QR code for an authenticator app
uv run python -m kavach.tools.serve --tunnel none   # builds the console, starts everything: http://127.0.0.1:4173
```

- **No Delta key?** Set `KAVACH_VENUE=paper` for a simulated account on Delta India's live prices.
- **Real testnet orders:** put a demo.delta.exchange key in `.env` as `DELTA_API_KEY` and `DELTA_API_SECRET`.
- **Owner PIN:** with `KAVACH_OWNER_PIN` set (setup_env fills it in), anyone can check, place and cancel orders within
  shared limits. Freezing, resuming, lanes, approvals and **Reset demo** need **Owner mode** (bottom left of the
  console) and the PIN.
- **Tests:** `uv run pytest -q`. The full crash replay: `uv run pytest -m replay`.

## More

Full original README, with architecture diagram, screenshots, rationale and repo map: [docs/DETAILS.md](docs/DETAILS.md).
Also [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) and [docs/USER_GUIDE.md](docs/USER_GUIDE.md).

Revision: the live link runs the latest commit on `main`.
