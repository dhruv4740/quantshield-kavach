# Hosting for demo day

The live link runs from one Windows laptop. These steps keep it up and give it a standby.

## 1. Host laptop (PowerShell as Administrator)

```powershell
powercfg /change standby-timeout-ac 0
powercfg /change hibernate-timeout-ac 0
powercfg /change monitor-timeout-ac 0
powercfg /setacvalueindex SCHEME_CURRENT SUB_BUTTONS LIDACTION 0   # lid closed: do nothing (on mains power)
powercfg /setactive SCHEME_CURRENT
```

Then pause Windows Update for a week (Settings > Windows Update > Pause updates), keep the laptop on its charger and wired or on a reliable Wi-Fi.

## 2. Watchdog

Run the launcher through the watchdog, not by hand:

```powershell
powershell -ExecutionPolicy Bypass -File deploy\watchdog.ps1 -PublicUrl https://kavach.tail51db02.ts.net
```

To start it at logon: Task Scheduler > Create Task > Trigger "At log on" > Action `powershell.exe` with arguments `-ExecutionPolicy Bypass -File <repo>\deploy\watchdog.ps1`, "Start in" the repo folder, and tick "Run only when user is logged on" (the launcher needs the user's Tailscale session).

## 3. Toto on the host

```powershell
uv sync --project forecast_worker
uv run --project forecast_worker python forecast_worker/toto_worker.py --check
```

`--check` prints the load time and the time per forecast. Set `FORECASTER_TIMEOUT_SECONDS` in `.env` to at least 3x the forecast time (default now 30). After a restart, `/kavach/watch` should show `"forecaster": "toto..."`; if it falls back to EWMA, the server retries every `FORECASTER_RETRY_SECONDS` (60). Look for "forecaster" lines in `data/logs/server.log`.

## 4. Owner PIN

Set `KAVACH_OWNER_PIN` in `.env` to a PIN only the team knows and restart. Without it, every visitor can change keys and lanes, as before. With it, visitors can still check, place and cancel orders and run the desk and replays (rate-limited); owner actions need "Owner mode" in the sidebar, and "Reset demo" also needs the TOTP code.

## 5. Backup instance (standby)

A second machine on a different network, running the same commit:

- Linux VM in an Indian region (Delta's API key may need a whitelisted Indian IP), or a teammate's laptop.
- Use a **separate testnet API key**: two instances on one key fight over the dead man's switch heartbeat and cancel-all.
- Install uv, Node and Tailscale, clone, `uv sync --locked`, `cd dashboard && npm ci && npm run build`, copy `.env` with the second key, then `deploy/kavach.service` (systemd). It gets its own Funnel URL (`https://<vm-name>.<tailnet>.ts.net`); keep it in the submission notes as the fallback link.
- On demo day, also run a local copy on the presenting laptop (`http://127.0.0.1:4173`) as the last fallback.
