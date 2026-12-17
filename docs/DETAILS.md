[Back to the short README](../README.md) | Full original README below.

# KAVACH: pre-trade safety for automated trading on Delta Exchange India

**KAVACH stops a runaway bot before the exchange sees its order.** It sits between automated traders and Delta
Exchange India. It checks every order in about a millisecond against a lane: limits learned from how that bot, AI
agent or Marketplace strategy normally trades. An out-of-line order is refused with a plain reason and a safer order
the trader can send instead. When behaviour turns, a safety ladder alerts, throttles, allows only risk-reducing
orders or flattens, and a paused key comes back only with the owner's 2FA.

**Live prototype: https://kavach.tail51db02.ts.net**. It runs on Delta India testnet with live prices and places real
orders that get real order IDs (test funds).

Team QuantShield: Deven Mahajan (lead), Shubham Chavan, Akshat Kumar, Dhruv Kothari. Delta Exchange × Techfest, IIT
Bombay: the Algo Trading Innovation Challenge (APIs and Algo Marketplace).

![Check an order: a fat-finger order refused, with the safer order ready to send](images/check-an-order.png)

On the default **fleet** key, **Fat finger** requests 100 BTCUSD contracts. KAVACH refuses the order and offers
10 contracts instead, about $46 in margin at a BTC price of $46,000 and 10× leverage.

## The problem

Bots, TradingView alerts, AI agents on Delta's MCP server and Algo Marketplace copies all reach Delta's matching engine
through the same pre-trade checks: signature, IP whitelist, rate quota and margin. Those checks are the same for
everyone. None of them knows what is *normal* for a given key or strategy. So these go through, and margin and
liquidation act only after the loss:

- a fat finger;
- a retry loop that resends a hedge;
- a leaked key;
- a prompt-injected agent;
- a strategy that jumps from 3x to 20x.

## What KAVACH does

| Step | What happens |
|---|---|
| **Learn** | A shadow week turns each key's real orders into a **lane**: its markets, size, leverage, pace, hours and exposure. The owner approves the lane with 2FA. Each Marketplace strategy gets a **mandate** the same way. |
| **Lock** | The lane compiles to a **Cedar** policy. Every order is checked against it and against a live risk state (position, net delta, day P&L) fed by Delta's private WebSocket. **No model sits in the order path.** If the check cannot decide, new risk is refused and exits pass. |
| **Watch** | Beside the stream, a forecast of each key's behaviour (Toto 2, or EWMA as a fallback) and conformal p-values (W1-ACAS) raise an alarm only within a false-alarm budget the owner picks. |
| **Act** | A safety ladder: L1 alert, L2 throttle, L3 risk-reducing only, L4 flatten (opt-in). A frozen key needs the owner's 2FA, and so does close-all. Delta's own dead man's switch backs it up: if KAVACH stops, Delta cancels the open orders. |
| **Explain** | Every refusal returns HTTP 403 with reason codes and the numbers behind each check. Alerts come in English, Hindi or Hinglish, and every number in them comes from the event log. |

A bot changes one base URL and sends one `kavach-key` header. KAVACH speaks Delta's own REST API, so nothing else
in the bot changes.

## What is real (measured on this build)

| Claim | Evidence |
|---|---|
| Orders reach **Delta India testnet** through KAVACH | Allowed orders return Delta's real order IDs (for example `2182377367`, sent from Check an order). Refused ones never leave KAVACH. |
| Exchange-side backstop | KAVACH arms Delta's dead man's switch. We stopped KAVACH with an order resting, and Delta cancelled it 12 s later (`cancelled_due_to_deadman_switch_trigger`, order `2182312339`). |
| Under a millisecond per order | Median time KAVACH adds is under 1 ms (Cedar alone about 0.3 ms on a quiet laptop; p99 under 2.5 ms even while the demo was being screen-recorded). Delta testnet's own round trip measured 274 ms. |
| The 10 Oct 2025 crash, on Delta's real BTC prices | The same short-strangle bot without KAVACH is liquidated and loses **₹71,811**. With KAVACH it stops at its owner's cap and loses **₹16,478**. All **31** duplicate hedges of its retry storm are refused. |
| Engineering | 565 tests (signing, gate, ladder, venues, scenarios). CI runs lint, tests and the console build on every push. Signing refuses every production host, and a test proves it. |

Modelled, and labelled as such in the app: the option prices inside the crash backtest (Black-76 on the real BTC
price), the AI-agent and Marketplace incidents, and the people in the stories.

## The prototype

| | |
|---|---|
| ![Overview](images/overview.png) **Overview:** live order flow on testnet, each order checked before it reaches Delta. | ![Bots and keys](images/bots-and-keys.png) **Bots & keys:** each key's lane, and a sample desk that makes five classic bot mistakes. |
| ![Decision](images/decision.png) **Order activity:** every decision, with the numbers behind each check. | ![Crash replay](images/crash-replay.png) **Crash replays:** 10 Oct 2025, the AI-agent attack and a Marketplace strategy that breaks its mandate. |
| ![Guardrails](images/guardrails.png) **Guardrails:** each control mapped to FIA, MiFID II, SEC 15c3-5 and SEBI's retail algo rules. | ![Impact for Delta](images/impact.png) **Impact for Delta:** refusals priced at Delta's marks, plus the backtest. |

Try it on the live link: **Check an order** → press **Fat finger**, **Price typo**, **Near the cap** or **Crash**,
and watch the decision change. Then go to **Bots & keys** → **Start desk** and press a mistake button.

## Architecture

```mermaid
flowchart LR
    subgraph clients["Automated traders"]
        bot["Python bot / webhook"]
        agent["AI agent<br/>(MCP tools)"]
        copy["Marketplace<br/>copy engine"]
    end
    subgraph kavach["KAVACH: one Python process"]
        gate["Gateway<br/>Delta-compatible REST"]
        cedar{"Cedar check<br/>lane per key"}
        state[("Risk state<br/>positions, delta, day P&L")]
        watch["Drift watch<br/>forecast + p-values"]
        ladder["Safety ladder<br/>L1 to L4, 2FA"]
        log[("DuckDB<br/>decisions, events")]
    end
    delta[("Delta India<br/>testnet")]
    console["Console<br/>React + Vite"]
    bot & agent & copy --> gate --> cedar
    cedar -- allowed: signed order --> delta
    cedar -- refused: 403 + reasons --> gate
    delta -- private WebSocket --> state --> cedar
    state --> watch --> ladder --> cedar
    cedar --> log --> console
    ladder -. cancel-all, reduce-only, heartbeat .-> delta
```

More detail: [docs/ARCHITECTURE.md](ARCHITECTURE.md) and the [user guide](USER_GUIDE.md).

## Run it (Windows PowerShell; the commands are the same on macOS and Linux)

You need Python 3.12 with [uv](https://docs.astral.sh/uv/), and Node 20.19 or newer.

```powershell
uv sync
uv run python -m kavach.tools.setup_env    # creates .env and fills the local tokens and the owner's 2FA secret
uv run python -m kavach.tools.owner_2fa    # shows the owner's 2FA as a QR code for an authenticator app
uv run python -m kavach.tools.serve --tunnel none   # builds the console, starts everything: http://127.0.0.1:4173
```

- **No Delta key?** Set `KAVACH_VENUE=paper`. KAVACH then trades a simulated account on Delta India's live prices.
- **Real testnet orders:** create a key at demo.delta.exchange (API Keys, Trading permission, your IP whitelisted).
  Put it in `.env` as `DELTA_API_KEY` and `DELTA_API_SECRET`.
- **Check a key:** `uv run python -m kavach.tools.check_keys`. It never prints a secret.
- **Public link:** drop `--tunnel none` and the launcher opens a Tailscale Funnel (or a Cloudflare tunnel). Every 30 s
  it also checks that the web app and the link still answer: it restarts a hung server and re-opens a dead tunnel.
- **Owner PIN:** with `KAVACH_OWNER_PIN` set (setup_env fills it in), anyone can check, place and cancel orders, run
  the desk and the replays, within limits that all visitors share. Freezing, resuming, lanes, approvals and **Reset
  demo** need **Owner mode** (bottom left of the console) and the PIN.
- **Tests:** `uv run pytest -q`. The full crash replay: `uv run pytest -m replay`.

## Why Delta would ship it

- **Retention and fees.** A liquidated account stops trading for good. KAVACH turns a liquidation into a capped loss
  and refuses only out-of-lane orders, so the trader stays.
- **Safe AI agents.** A prompt-injected agent cannot leave its lane, and close-all waits for the owner's 2FA. Delta's
  MCP server becomes safe to recommend to retail.
- **Marketplace trust.** Subscribers learn that a strategy changed character before their P&L does.
- **Regulation-ready controls.** The controls SEBI, the SEC and MiFID II expect (size, price collar, order rate, kill
  switch), with limits learned per key instead of one static number for everyone.
- **Cheap to run.** About a millisecond per order, one process and Delta's own APIs. No paid model and no external
  service. It could sit in Delta's API gateway, as an AlgoHub setting, or beside a trader's bot.

## Repository

```
kavach/
  delta/        signing (testnet only), REST client, rate limits, WebSocket
  gateway/      Delta-compatible proxy; Cedar schema and policies (one forbid per reason code)
  state/        risk state cache fed by the private WebSocket
  lanes/        lane learning, templates, compiler to Cedar, owner approval
  watch/        telemetry, Toto 2 / EWMA forecasts, ACI and W1-ACAS, market stress, the ladder
  actions/      lane modes, cancel-all, banded reduce-only flatten, dead man's switch
  marketplace/  strategy mandates and the copy-engine simulator
  herd/         look-alike early warnings
  alerts/       English, Hindi and Hinglish templates; console delivery; TOTP approvals
  agent/        MCP server with Delta's tool names, routed through KAVACH
  console/      the console's API: account, Check an order, Impact for Delta, the sample desk
  sims/         bots, the sample desk and the three scenarios
  venue/        Delta testnet, paper (live prices), replay and dry-run venues
  tools/        setup, key checks, 2FA QR, launcher, latency and calibration
dashboard/      the console (Vite, React, TypeScript, Tailwind, Recharts)
tests/          565 tests
```
