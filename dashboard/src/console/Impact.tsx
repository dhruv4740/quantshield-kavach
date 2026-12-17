// "Impact for Delta": what this prototype measured (live refusals, the crash backtest), and what it means for Delta
// under assumptions the user can see and change. Measured numbers come from the server; the projection is plain
// arithmetic on them and on the visible assumptions, with each formula written next to its result.
import { useEffect, useState } from "react";
import { getJSON, inr, ms, rupees, usd } from "../api";
import { Icon } from "../components/icons";
import { Card, Empty, Pill } from "../components/ui";
import { useLive } from "../live";
import { reasonLabel } from "../reasons";
import { go } from "../router";
import { Kpi } from "./bits";

type Assumptions = { traders: number; incidentPct: number; quitPct: number; feesInr: number };

function Field({ label, hint, value, onChange, suffix, max }: { label: string; hint: string; value: number; onChange: (v: number) => void; suffix?: string; max?: number }) {
  return (
    <div>
      <label className="label">{label}</label>
      <div className="flex items-center gap-2">
        <input className="field" inputMode="decimal" value={value} onChange={(e) => onChange(Math.min(max ?? Infinity, Number(e.target.value.replace(/[^\d.]/g, "")) || 0))} />
        {suffix ? <span className="faint text-sm">{suffix}</span> : null}
      </div>
      <p className="faint mt-1 text-[0.7rem]">{hint}</p>
    </div>
  );
}

export function Impact() {
  const { state, speed, startScenario } = useLive();
  const [data, setData] = useState<any>(null);
  const [a, setA] = useState<Assumptions>({ traders: 5000, incidentPct: 2, quitPct: 35, feesInr: 4000 });
  useEffect(() => {
    const load = () => getJSON<any>("/kavach/console/impact").then(setData).catch(() => undefined);
    load();
    const timer = window.setInterval(load, 3000);
    return () => window.clearInterval(timer);
  }, []);
  const live = data?.live;
  const bt = data?.backtest;
  const reasons = Object.entries(live?.blocked_by_reason ?? {})
    .filter(([r]) => r !== "CLOSE_ALL_NEEDS_2FA")
    .sort((x: any, y: any) => y[1] - x[1])
    .slice(0, 5);

  const incidents = (a.traders * a.incidentPct) / 100;
  const avoidedPerIncident = bt ? bt.loss_without_inr - bt.loss_with_inr : null;
  const lossesAvoided = avoidedPerIncident === null ? null : incidents * avoidedPerIncident;
  const keptPerMonth = bt && bt.liquidated_without && !bt.liquidated_with ? (incidents * a.quitPct) / 100 : bt ? 0 : null;
  // year one: a new cohort is kept each month and pays fees from that month on (12 + 11 + … + 1 = 78 trader-months)
  const feesKept = keptPerMonth === null ? null : keptPerMonth * 78 * a.feesInr;

  return (
    <>
      <div className="grid gap-4 lg:grid-cols-3">
        {[
          { icon: "users", title: "Retention", text: "A bot that blows up an account usually ends a trader's time on the exchange. KAVACH turns a liquidation into a capped loss, so the trader stays." },
          { icon: "activity", title: "More orders, safely", text: "Normal flow passes in about a millisecond; only the out-of-lane order is refused, with a fix the trader can send. Bots and AI agents can be allowed more freely." },
          { icon: "shieldCheck", title: "Ships on what Delta has", text: "Delta's own APIs, one process, no paid model or external service. It can sit in Delta's API gateway or run beside a trader's bot." },
        ].map((c) => (
          <div key={c.title} className="feature">
            <div className="flex items-center gap-2.5">
              <span className="grid h-9 w-9 place-items-center rounded-xl bg-[var(--surface-3)] text-[var(--brand)]">
                <Icon name={c.icon} size={18} />
              </span>
              <h3 className="text-[1.02rem] font-bold">{c.title}</h3>
            </div>
            <p className="muted mt-2 text-[0.86rem] leading-relaxed">{c.text}</p>
          </div>
        ))}
      </div>

      <Card icon="gauge" title="Measured by this prototype, live" subtitle="Counts are since this server started. Refused exposure covers recent refusals, priced at Delta's current marks: it is order size, not money saved." bodyClassName="p-4">
        {!live ? (
          <p className="muted text-sm">Loading…</p>
        ) : (
          <>
            <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
              <Kpi icon="layers" label="Orders checked" value={live.checked.toLocaleString("en-IN")} foot={`${live.allowed.toLocaleString("en-IN")} allowed · ${live.held} held`} />
              <Kpi icon="ban" label="Refused by KAVACH" value={live.blocked.toLocaleString("en-IN")} foot={live.checked ? `${((live.blocked / live.checked) * 100).toFixed(1)}% of checked` : "none yet"} tone="critical" />
              <Kpi icon="wallet" label="Recent exposure refused" value={usd(live.blocked_notional_usd, { compact: true })} foot={rupees(live.blocked_notional_inr)} tone="warning" />
              <Kpi icon="timer" label="Cost per order" value={`${ms(state.metrics?.kavach_overhead_us?.p99)} ms`} foot="KAVACH p99 per decision" tone="good" />
            </div>
            {reasons.length ? (
              <div className="mt-3 flex flex-wrap gap-2 text-[0.82rem]">
                <span className="faint">Most refused for:</span>
                {reasons.map(([r, n]) => (
                  <Pill key={r} tone="critical">
                    {reasonLabel(r)} · {String(n)}
                  </Pill>
                ))}
              </div>
            ) : (
              <p className="faint mt-3 text-sm">
                Nothing refused yet. Previews in{" "}
                <a className="underline" href="#/app/check">
                  Check an order
                </a>{" "}
                are not counted; start the sample desk to record real refusals.
              </p>
            )}
          </>
        )}
      </Card>

      <Card
        icon="trendDown"
        title="Backtest: the 10 October 2025 crash"
        subtitle="Delta's real BTC prices, minute by minute: the same bot with and without KAVACH (option prices modelled)."
        right={
          <button className="btn btn-sm" disabled={state.s1.running} onClick={() => void startScenario("s1")}>
            <Icon name="play" size={13} /> {state.s1.running ? "Running…" : bt ? "Run again" : "Run the backtest"}
          </button>
        }
        bodyClassName="p-4"
      >
        {!bt ? (
          <Empty icon="trendDown" title={state.s1.running ? "The backtest is running" : "No backtest on this server yet"}>
            {state.s1.running ? `It replays the crash at ${speed}x; the numbers appear here when it ends (about two minutes).` : "Run it to get the numbers the projection below uses: the loss with and without KAVACH."}
          </Empty>
        ) : (
          <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
            <Kpi icon="alert" label="Without KAVACH" value={rupees(-bt.loss_without_inr)} foot={bt.liquidated_without ? "account liquidated" : "survived"} tone="critical" />
            <Kpi icon="shieldCheck" label="With KAVACH" value={rupees(-bt.loss_with_inr)} foot={bt.liquidated_with ? "liquidated" : "stopped at the owner's cap"} tone="good" />
            <Kpi icon="checkCircle" label="Loss avoided" value={rupees(bt.loss_avoided_inr)} foot={`on a ${rupees(bt.capital_inr)} account`} tone="good" />
            <Kpi icon="ban" label="Orders refused" value={inr(bt.orders_refused)} foot={`retry storm: ${bt.storm.b_denied} of ${bt.storm.b_sent} duplicates refused`} />
          </div>
        )}
        <button className="btn btn-sm mt-3" onClick={() => go("/app/simulations")}>
          Watch the replay <Icon name="arrowRight" size={13} />
        </button>
      </Card>

      <Card icon="trendUp" title="What it means for Delta" subtitle="Change the assumptions: the measured numbers above stay as measured." bodyClassName="p-4">
        <div className="grid gap-4 lg:grid-cols-[1fr_1.2fr]">
          <div className="grid grid-cols-2 gap-3">
            <Field label="Traders running bots" hint="assumption: API and bot traders on Delta India" value={a.traders} onChange={(v) => setA({ ...a, traders: v })} />
            <Field label="Bot incidents a month" hint="assumption: share of them hit by a runaway bot" value={a.incidentPct} onChange={(v) => setA({ ...a, incidentPct: v })} suffix="%" max={100} />
            <Field label="Leave after a blow-up" hint="assumption: share who stop trading after losing the account" value={a.quitPct} onChange={(v) => setA({ ...a, quitPct: v })} suffix="%" max={100} />
            <Field label="Fees a trader pays a month" hint="assumption: trading fees per active trader" value={a.feesInr} onChange={(v) => setA({ ...a, feesInr: v })} suffix="Rs" />
          </div>
          {!bt ? (
            <Empty icon="trendUp" title="Run the backtest first">The projection uses its measured loss with and without KAVACH.</Empty>
          ) : (
            <div className="grid gap-2.5">
              {[
                { label: "Incidents a month", value: incidents.toLocaleString("en-IN", { maximumFractionDigits: 0 }), how: `${inr(a.traders)} traders × ${a.incidentPct}%` },
                { label: "Trader losses avoided a month, if each incident were like the replay", value: lossesAvoided === null ? "–" : rupees(lossesAvoided), how: `incidents × ${rupees(avoidedPerIncident ?? 0)} avoided each (backtest)` },
                { label: "Traders kept a month", value: keptPerMonth === null ? "–" : keptPerMonth.toLocaleString("en-IN", { maximumFractionDigits: 0 }), how: bt.liquidated_without && !bt.liquidated_with ? `incidents × ${a.quitPct}% who would have left after the liquidation KAVACH prevented` : "the backtest's bot was not liquidated without KAVACH" },
                { label: "Fees from kept traders in year one", value: feesKept === null ? "–" : rupees(feesKept), how: `a new group kept each month, paying ${rupees(a.feesInr)} a month from then on, no later churn: kept a month × 78 trader-months × ${rupees(a.feesInr)}` },
              ].map((row) => (
                <div key={row.label} className="flex items-start justify-between gap-4 rounded-xl border border-[var(--line)] bg-[rgba(11,18,34,0.6)] px-3 py-2.5">
                  <div>
                    <div className="font-semibold">{row.label}</div>
                    <div className="faint text-[0.74rem]">{row.how}</div>
                  </div>
                  <div className="text-xl font-extrabold tabular-nums">{row.value}</div>
                </div>
              ))}
              <p className="faint text-[0.72rem]">A projection, not a forecast or measured revenue: it scales one replayed incident by your assumptions.</p>
            </div>
          )}
        </div>
      </Card>

      <Card icon="globe" title="How Delta could ship it" subtitle="No heavy infrastructure: one Python process and Delta's own APIs." bodyClassName="p-4">
        <div className="grid gap-3 md:grid-cols-3">
          {[
            { title: "Inside Delta's API gateway", text: "The same check runs before an order reaches the matching engine. No keys change hands; limits live with the account." },
            { title: "An AlgoHub setting", text: "\"Protect my bot\": the trader approves limits learned from their own orders, and resumes a paused key with 2FA in the Delta app." },
            { title: "Beside the trader's bot", text: "As today: the bot changes one URL and one header. Works for every Delta API client and for AI agents on MCP tools." },
          ].map((c) => (
            <div key={c.title} className="rounded-xl border border-[var(--line)] bg-[rgba(11,18,34,0.6)] p-3">
              <div className="font-bold">{c.title}</div>
              <p className="muted mt-1 text-[0.84rem] leading-relaxed">{c.text}</p>
            </div>
          ))}
        </div>
      </Card>
    </>
  );
}
