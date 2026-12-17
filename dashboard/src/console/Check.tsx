// "Check an order": the trader's journey on one screen. What the trader does (an order, and what-ifs on the
// situation), what KAVACH sees (live market, book depth, the key's position and limits, the drift model), the decision,
// why, and the action (send it, place the safer order, hedge). Every number is the server's, recomputed on each change.
import { useEffect, useMemo, useRef, useState } from "react";
import { postJSON, price, rupees } from "../api";
import { Icon } from "../components/icons";
import { Card, Empty, ModePill } from "../components/ui";
import { useLive, useModes, VENUES } from "../live";
import { REASONS, reasonLabel } from "../reasons";

type Order = {
  principal: string;
  product_symbol: string;
  side: "buy" | "sell";
  order_type: "limit_order" | "market_order";
  size: number;
  limit_price?: string;
  reduce_only?: boolean;
};
type WhatIf = { position: string; move: number; dayLoss: string };

const VERDICTS: Record<string, { title: string; tone: string; icon: string; text: string }> = {
  green: { title: "Green light", tone: "good", icon: "checkCircle", text: "Inside every limit, and the market looks normal." },
  caution: { title: "Allowed, with caution", tone: "warning", icon: "alert", text: "Inside every limit, but the market warns you." },
  blocked: { title: "Blocked by KAVACH", tone: "critical", icon: "ban", text: "This order would not reach Delta." },
  held: { title: "Held for the owner's 2FA", tone: "warning", icon: "lock", text: "It goes through only with the owner's code." },
};
const STATUS: Record<string, { icon: string; colour: string; label: string }> = {
  pass: { icon: "check", colour: "var(--good)", label: "pass" },
  fail: { icon: "x", colour: "var(--critical)", label: "fail" },
  waived: { icon: "check", colour: "var(--warning)", label: "waived: reduces risk" },
  off: { icon: "chevron", colour: "var(--text-tertiary)", label: "n/a" },
};

function onTick(value: number, tick: number | null | undefined): string {
  const t = tick && tick > 0 ? tick : 0.5;
  const decimals = Math.max(0, Math.ceil(-Math.log10(t)) + 1);
  return (Math.round(value / t) * t).toFixed(Math.min(decimals, 8)).replace(/\.?0+$/, "");
}

function Step({ n, title, children, right }: { n: number; title: string; children: React.ReactNode; right?: React.ReactNode }) {
  return (
    <section className="card">
      <header className="flex items-center justify-between gap-3 border-b border-[var(--line)] px-4 py-3">
        <h2 className="flex items-center gap-2.5 text-[1rem] font-bold">
          <span className="grid h-6 w-6 place-items-center rounded-md bg-[var(--brand)] text-[0.75rem] font-extrabold text-white">{n}</span>
          {title}
        </h2>
        {right}
      </header>
      <div className="p-4">{children}</div>
    </section>
  );
}

export function Check() {
  const { keys, state, notify, refresh, status } = useLive();
  const modes = useModes();
  const quotes = state.market?.quotes ?? [];
  const venue = VENUES[state.venue ?? ""];
  const [order, setOrder] = useState<Order>({ principal: "fleet", product_symbol: "BTCUSD", side: "buy", order_type: "limit_order", size: 1 });
  const [whatIf, setWhatIf] = useState<WhatIf>({ position: "", move: 0, dayLoss: "" });
  const [options, setOptions] = useState<any>(null);
  const [mode, setMode] = useState<"perps" | "options">("perps");
  const [expiry, setExpiry] = useState("");
  const [result, setResult] = useState<any>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [sent, setSent] = useState<any>(null);
  const [resultFor, setResultFor] = useState("");
  const seq = useRef(0);
  const quote = quotes.find((q) => q.symbol === order.product_symbol);

  // a first price at the mark, once the market is known
  useEffect(() => {
    if (!order.limit_price && quote) setOrder((o) => ({ ...o, limit_price: onTick(quote.mark, quote.tick) }));
  }, [quote?.symbol]); // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    if (mode !== "options" || options) return;
    fetch("/kavach/market/options?underlying=BTC")
      .then((r) => r.json())
      .then((chain) => {
        setOptions(chain);
        setExpiry(chain.expiries?.[0] ?? "");
      })
      .catch(() => setOptions({ expiries: [], contracts: [] }));
  }, [mode, options]);

  const body = useMemo(() => {
    const w: Record<string, unknown> = {};
    if (whatIf.position.trim() !== "" && !Number.isNaN(Number(whatIf.position))) w.positions = { [order.product_symbol]: Math.trunc(Number(whatIf.position)) };
    if (whatIf.move) w.move_pct = whatIf.move;
    if (whatIf.dayLoss.trim() !== "") w.day_loss_inr = Math.abs(Number(whatIf.dayLoss) || 0);
    const o: Record<string, unknown> = { ...order };
    if (order.order_type === "market_order") delete o.limit_price;
    return { ...o, what_if: Object.keys(w).length ? w : undefined };
  }, [order, whatIf]);

  // re-check on every change (debounced); only the latest answer is shown
  useEffect(() => {
    if (!order.size || (order.order_type === "limit_order" && !order.limit_price)) return;
    const mine = ++seq.current;
    const timer = window.setTimeout(async () => {
      setBusy(true);
      const r = await postJSON("/kavach/console/check", body);
      if (mine !== seq.current) return;
      setBusy(false);
      if (r.status === 200) {
        setResult(r.data);
        setResultFor(JSON.stringify(body));
        setError(null);
      } else setError(r.data?.error?.message ?? r.data?.error?.code ?? `HTTP ${r.status}`);
    }, 320);
    return () => window.clearTimeout(timer);
  }, [body]); // eslint-disable-line react-hooks/exhaustive-deps

  const set = (patch: Partial<Order>) => {
    setSent(null);
    setOrder((o) => ({ ...o, ...patch }));
  };
  const at = (factor: number) => quote && set({ limit_price: onTick(quote.mark * factor, quote.tick), order_type: "limit_order" });
  const keyState = state.keyState[order.principal] ?? {};
  const livePosition = Number(keyState.positions?.[order.product_symbol]?.size ?? 0);
  const adding = (): "buy" | "sell" => (livePosition < 0 ? "sell" : "buy");
  const selectedKey = keys.find((k) => k.id === order.principal);
  const isKey = selectedKey?.kind !== "Strategy";

  const send = async (o: Record<string, unknown>, label: string) => {
    const r = await postJSON("/kavach/console/order", { ...o, principal: order.principal });
    const status = r.data?.status ?? r.status;
    const response = r.data?.response ?? r.data;
    setSent({ label, status, response });
    notify(status === 200 ? `${label}: accepted by ${venue?.label ?? "the venue"} (order ${response?.result?.id})` : `${label}: ${status === 403 ? "blocked by KAVACH" : `HTTP ${status}`}`);
    refresh();
  };

  const presets: { label: string; icon: string; run: () => void }[] = [
    { label: "Normal order", icon: "check", run: () => { setWhatIf({ position: "", move: 0, dayLoss: "" }); set({ size: 1, side: "buy", order_type: "limit_order" }); at(0.999); } },
    { label: "Fat finger", icon: "alert", run: () => { set({ size: 10 * (selectedKey?.lane?.max_size ?? 10), side: adding() }); at(adding() === "buy" ? 0.98 : 1.02); } },
    { label: "Price typo", icon: "trendUp", run: () => { set({ size: 1, side: adding() }); at(adding() === "buy" ? 1.03 : 0.97); } },
    { label: "Near the cap", icon: "gauge", run: () => { setWhatIf((w) => ({ ...w, position: "995" })); set({ size: 10, side: "buy" }); at(0.999); } },
    { label: "Crash: BTC −10%", icon: "trendDown", run: () => { setWhatIf({ position: "500", move: -10, dayLoss: "" }); set({ size: 1, side: "buy" }); at(0.9); } },
  ];

  const verdict = result ? VERDICTS[result.verdict] : null;
  // a verdict counts only for the exact inputs it was computed on; anything else is out of date and cannot be acted on
  const stale = !!result && (busy || !!error || JSON.stringify(body) !== resultFor);
  const blocked = stale || !!result?.what_if;
  const top = result?.watch?.top;
  const contracts = (options?.contracts ?? []).filter((c: any) => c.expiry === expiry);

  return (
    <>
      <div className="result flex flex-wrap items-center gap-3 text-[0.86rem]">
        <Icon name="shieldCheck" size={18} className="text-[var(--brand)]" />
        <span>
          Try any order, as any key: KAVACH answers in about a millisecond with the gate's real decision, on {state.market?.source ?? "this server's prices"}. Nothing is sent until you press <b>Send</b>.
        </span>
        <span className="ml-auto flex flex-wrap gap-1.5">
          {presets.map((p) => (
            <button key={p.label} className="btn btn-sm" onClick={p.run}>
              <Icon name={p.icon} size={13} /> {p.label}
            </button>
          ))}
        </span>
      </div>

      <div className="grid grid-cols-12 gap-4">
        <div className="col-span-12 flex flex-col gap-4 xl:col-span-5">
          <Step n={1} title="What the trader does" right={selectedKey ? <ModePill mode={modes[selectedKey.id] ?? "NORMAL"} /> : null}>
            <div className="grid grid-cols-2 gap-3">
              <div>
                <label className="label">Key (bot or strategy)</label>
                <select className="field" value={order.principal} onChange={(e) => set({ principal: e.target.value })}>
                  {keys.map((k) => (
                    <option key={k.id} value={k.id}>
                      {k.label}
                    </option>
                  ))}
                </select>
              </div>
              <div>
                <label className="label">Market</label>
                <div className="seg w-full">
                  <button className="flex-1" aria-pressed={mode === "perps"} onClick={() => { setMode("perps"); set({ product_symbol: "BTCUSD", limit_price: "" }); }}>
                    Perpetuals
                  </button>
                  <button className="flex-1" aria-pressed={mode === "options"} onClick={() => setMode("options")}>
                    BTC options
                  </button>
                </div>
              </div>
            </div>
            {mode === "perps" ? (
              <div className="mt-3">
                <select className="field" value={order.product_symbol} onChange={(e) => set({ product_symbol: e.target.value, limit_price: "" })}>
                  {(quotes.length ? quotes.map((q) => q.symbol) : ["BTCUSD", "ETHUSD"]).map((s) => (
                    <option key={s} value={s}>
                      {s}
                    </option>
                  ))}
                </select>
              </div>
            ) : (
              <div className="mt-3 grid grid-cols-[9rem_1fr] gap-2">
                <select className="field" value={expiry} onChange={(e) => setExpiry(e.target.value)}>
                  {(options?.expiries ?? []).map((x: string) => (
                    <option key={x} value={x}>
                      {x}
                    </option>
                  ))}
                </select>
                <select className="field" value={order.product_symbol} onChange={(e) => { const c = contracts.find((x: any) => x.symbol === e.target.value); set({ product_symbol: e.target.value, limit_price: c ? String(c.mark.toFixed(1)) : "" }); }}>
                  <option value="">Pick a contract…</option>
                  {contracts.map((c: any) => (
                    <option key={c.symbol} value={c.symbol}>
                      {c.kind} {c.strike.toLocaleString("en-US")} · mark {price(c.mark)} · IV {c.mark_iv ? `${(c.mark_iv * 100).toFixed(0)}%` : "–"}
                    </option>
                  ))}
                </select>
                {options && !contracts.length ? <p className="faint col-span-2 text-xs">No live option chain on this server (paper or testnet mode needed).</p> : null}
              </div>
            )}
            <div className="side-toggle mt-3" role="group" aria-label="Side">
              <button data-side="buy" aria-pressed={order.side === "buy"} onClick={() => set({ side: "buy" })}>
                Buy / Long
              </button>
              <button data-side="sell" aria-pressed={order.side === "sell"} onClick={() => set({ side: "sell" })}>
                Sell / Short
              </button>
            </div>
            <div className="mt-3 grid grid-cols-2 gap-3">
              <div>
                <label className="label">Size (contracts)</label>
                <input className="field" inputMode="numeric" value={order.size || ""} onChange={(e) => set({ size: Number(e.target.value.replace(/\D/g, "")) })} />
              </div>
              <div>
                <label className="label">Type</label>
                <div className="seg w-full">
                  <button className="flex-1" aria-pressed={order.order_type === "limit_order"} onClick={() => set({ order_type: "limit_order" })}>
                    Limit
                  </button>
                  <button className="flex-1" aria-pressed={order.order_type === "market_order"} onClick={() => set({ order_type: "market_order" })}>
                    Market
                  </button>
                </div>
              </div>
            </div>
            {order.order_type === "limit_order" ? (
              <div className="mt-3">
                <label className="label">Limit price</label>
                <input className="field" inputMode="decimal" value={order.limit_price ?? ""} onChange={(e) => set({ limit_price: e.target.value })} />
                {quote ? (
                  <div className="mt-2 flex flex-wrap gap-1.5">
                    <button className="btn btn-sm" onClick={() => at(1)}>At mark</button>
                    <button className="btn btn-sm" onClick={() => at(order.side === "buy" ? 0.995 : 1.005)}>0.5% passive</button>
                    <button className="btn btn-sm" onClick={() => at(order.side === "buy" ? 1.03 : 0.97)}>3% through</button>
                  </div>
                ) : null}
              </div>
            ) : null}
            <label className="mt-3 inline-flex items-center gap-2 text-sm">
              <input type="checkbox" checked={Boolean(order.reduce_only)} onChange={(e) => set({ reduce_only: e.target.checked })} /> Reduce-only (an exit)
            </label>
          </Step>

          <Step n={2} title="Change the situation (what-if)" right={<span className="faint text-xs">never changes the real state</span>}>
            <div className="grid grid-cols-2 gap-3">
              <div>
                <label className="label">Position in {order.product_symbol || "this market"}</label>
                <input className="field" inputMode="numeric" placeholder={`live: ${livePosition} contracts`} value={whatIf.position} onChange={(e) => setWhatIf((w) => ({ ...w, position: e.target.value.replace(/[^\d-]/g, "") }))} />
              </div>
              <div>
                <label className="label">Loss so far today (Rs)</label>
                <input className="field" inputMode="numeric" placeholder={`live: ${rupees(Math.max(0, -(keyState.day_pnl_inr ?? 0)))}`} value={whatIf.dayLoss} onChange={(e) => setWhatIf((w) => ({ ...w, dayLoss: e.target.value.replace(/\D/g, "") }))} />
              </div>
            </div>
            <div className="mt-3">
              <label className="label">
                Market moves {whatIf.move > 0 ? "+" : ""}
                {whatIf.move}% now
              </label>
              <input type="range" min={-25} max={25} step={1} value={whatIf.move} onChange={(e) => setWhatIf((w) => ({ ...w, move: Number(e.target.value) }))} className="w-full accent-[var(--brand)]" />
              <div className="faint flex justify-between text-[0.7rem]">
                <span>−25%</span>
                <span>0</span>
                <span>+25%</span>
              </div>
            </div>
            {whatIf.position || whatIf.move || whatIf.dayLoss ? (
              <button className="btn btn-sm mt-2" onClick={() => setWhatIf({ position: "", move: 0, dayLoss: "" })}>
                <Icon name="reset" size={13} /> Back to the live state
              </button>
            ) : null}
          </Step>
        </div>

        <div className="col-span-12 flex flex-col gap-4 xl:col-span-7">
          {error ? <div className="result" data-tone="warning">{error}</div> : null}
          {!result ? (
            <Card icon="shieldCheck" title="Waiting for the first check">
              <Empty icon="shieldCheck" title="Set an order on the left">The decision appears here as you type.</Empty>
            </Card>
          ) : (
            <>
              <Step n={3} title="What KAVACH sees" right={busy ? <span className="faint text-xs">checking…</span> : <span className="faint text-xs">gate {((result.latency_us ?? 0) / 1000).toFixed(2)} ms</span>}>
                <div className="grid gap-3 md:grid-cols-3">
                  <div className="rounded-xl border border-[var(--line)] bg-[rgba(11,18,34,0.6)] p-3 text-[0.82rem]">
                    <div className="eyebrow mb-1">Live market</div>
                    {result.market ? (
                      <>
                        <div className="text-lg font-extrabold tabular-nums">{price(result.market.mark)}</div>
                        <div className="faint">
                          bid {price(result.market.bid)} · ask {price(result.market.ask)}
                        </div>
                        <div className="faint">
                          spread {result.market.spread_bps ?? "–"} bps · 1-min move {result.market.range_1m_bps ?? "–"} bps
                        </div>
                        {result.market.mark_iv ? (
                          <div className="faint">
                            IV {(result.market.mark_iv * 100).toFixed(1)}%{result.market.smile_gap_vol_points !== null && result.market.smile_gap_vol_points !== undefined ? ` · ${result.market.smile_gap_vol_points > 0 ? "+" : ""}${result.market.smile_gap_vol_points} pts vs the smile` : ""}
                          </div>
                        ) : null}
                      </>
                    ) : (
                      <div className="faint">no live market on this server</div>
                    )}
                  </div>
                  <div className="rounded-xl border border-[var(--line)] bg-[rgba(11,18,34,0.6)] p-3 text-[0.82rem]">
                    <div className="eyebrow mb-1">Order book for this size</div>
                    {result.impact ? (
                      <>
                        <div className="text-lg font-extrabold tabular-nums">{result.impact.filled_now.toLocaleString("en-IN")} fill now</div>
                        <div className="faint">avg {price(result.impact.average_price)} · {result.impact.slippage_bps ?? "–"} bps vs mid</div>
                        <div className="faint">
                          {result.impact.levels} levels{result.impact.rests_or_unfilled ? ` · ${result.impact.rests_or_unfilled.toLocaleString("en-IN")} ${order.order_type === "limit_order" ? "rest on the book" : "would not fill"}` : ""}
                        </div>
                      </>
                    ) : (
                      <div className="faint">no order book on this server</div>
                    )}
                  </div>
                  <div className="rounded-xl border border-[var(--line)] bg-[rgba(11,18,34,0.6)] p-3 text-[0.82rem]">
                    <div className="eyebrow mb-1">The key right now{result.what_if ? " (what-if)" : ""}</div>
                    <div className="text-lg font-extrabold tabular-nums">{result.position.net_delta_btc.toFixed(3)} BTC</div>
                    <div className="faint">net delta, cap {result.position.net_delta_cap_btc} BTC</div>
                    <div className={result.position.day_pnl_inr < 0 ? "down" : "faint"}>
                      day P&amp;L {rupees(result.position.day_pnl_inr, true)} · cap {rupees(result.position.day_loss_cap_inr)}
                    </div>
                    {result.watch?.p_value !== undefined && result.watch?.p_value !== null ? (
                      <>
                        <div className="faint">
                          drift model{status?.drift?.model ? ` (${status.drift.model})` : ""}: p = {Number(result.watch.p_value).toFixed(3)} vs threshold {Number(result.watch.threshold ?? result.watch.alpha).toPrecision(2)}{" "}
                          {(result.watch.alarm ?? result.watch.p_value < result.watch.alpha) ? "(unusual)" : "(normal)"}
                        </div>
                        {top ? (
                          <div className="faint">
                            most unusual: {result.watch.top_feature} {top.value} (forecast {top.p10} – {top.p90})
                          </div>
                        ) : null}
                      </>
                    ) : result.watch?.calibrating ? (
                      <div className="faint">drift model: still calibrating on this key's first readings</div>
                    ) : null}
                  </div>
                </div>
              </Step>

              <Step n={4} title="The decision, and why" right={<span className="faint text-xs">{result.what_if ? "What-if only" : "Preview only"} · not counted in Activity</span>}>
                {stale ? (
                  <div className="result mb-3 text-[0.84rem]" data-tone="warning">
                    {error ? "The last check failed: this decision is out of date." : "Out of date: the inputs changed, rechecking…"}
                  </div>
                ) : null}
                {verdict ? (
                  <div className={`result mb-3 flex items-start gap-3 ${stale ? "opacity-50" : ""}`} data-tone={verdict.tone}>
                    <Icon name={verdict.icon} size={22} />
                    <div>
                      <div className="text-lg font-extrabold">{verdict.title}</div>
                      <div className="muted text-sm">
                        {result.reasons.length ? result.reasons.map(reasonLabel).join(" · ") : verdict.text}
                        {result.risk_reducing ? " · this order reduces risk, so lane limits are waived" : ""}
                      </div>
                    </div>
                  </div>
                ) : null}
                <div className="grid gap-1.5">
                  {result.controls.map((c: any) => {
                    const s = STATUS[c.status] ?? STATUS.pass;
                    return (
                      <div key={c.key} className={`flex items-start gap-2.5 rounded-lg px-2.5 py-1.5 text-[0.84rem] ${c.status === "fail" ? "bg-[rgba(220,60,61,0.1)]" : ""}`}>
                        <span className="mt-0.5 grid h-5 w-5 flex-none place-items-center rounded-full" style={{ background: `${s.colour}22`, color: s.colour }}>
                          <Icon name={s.icon} size={12} />
                        </span>
                        <div className="min-w-0 flex-1">
                          <span className="font-semibold">{c.name}</span> <span className="muted">· {c.detail}</span>
                          {c.reasons?.length ? <span className="code-chip ml-1.5" title={REASONS[c.reasons[0]]?.why}>{c.reasons.join(", ")}</span> : null}
                        </div>
                        <span className="faint flex-none text-[0.72rem]">{s.label}</span>
                      </div>
                    );
                  })}
                </div>
                {result.warnings.length ? (
                  <div className="mt-3 grid gap-1.5">
                    {result.warnings.map((w: any) => (
                      <div key={w.code} className="flex items-start gap-2 rounded-lg bg-[rgba(251,179,21,0.1)] px-2.5 py-1.5 text-[0.84rem]">
                        <Icon name="alert" size={15} className="mt-0.5 flex-none text-[var(--warning)]" />
                        <span>
                          <b>Market warning:</b> {w.text}.
                        </span>
                      </div>
                    ))}
                  </div>
                ) : null}
              </Step>

              <Step n={5} title="The action" right={<span className="faint text-xs">{venue ? `sends to ${venue.label}` : ""}</span>}>
                <div className="grid gap-3 md:grid-cols-3">
                  <div className="rounded-xl border border-[var(--line)] bg-[rgba(11,18,34,0.6)] p-3">
                    <div className="eyebrow mb-1">This order</div>
                    <p className="muted mb-2 text-[0.82rem]">{result.decision === "allow" ? "It passes: send it through KAVACH." : result.decision === "hold" ? "It waits for the owner's 2FA in Alerts & approvals." : "Refused: a bot sending it gets HTTP 403 with these reasons."}</p>
                    <button className="btn btn-primary btn-sm w-full justify-center" disabled={!isKey || blocked || result.decision === "deny"} onClick={() => void send(body, "Your order")}>
                      <Icon name="arrowRight" size={13} /> Send
                    </button>
                  </div>
                  <div className="rounded-xl border border-[var(--line)] bg-[rgba(11,18,34,0.6)] p-3">
                    <div className="eyebrow mb-1">Safer order</div>
                    {result.alternative ? (
                      <>
                        <ul className="mb-2 text-[0.8rem]">
                          {result.alternative.changes.map((c: string) => (
                            <li key={c}>• {c}</li>
                          ))}
                        </ul>
                        <div className="flex gap-1.5">
                          <button className="btn btn-primary btn-sm flex-1 justify-center" disabled={!isKey || blocked} onClick={() => void send(result.alternative.order, "Safer order")}>
                            Place it
                          </button>
                          <button className="btn btn-sm" title="Load it into the form" onClick={() => set({ ...result.alternative.order, limit_price: result.alternative.order.limit_price ?? order.limit_price })}>
                            Edit
                          </button>
                        </div>
                      </>
                    ) : (
                      <p className="faint text-[0.8rem]">{result.decision === "allow" ? "Not needed." : "No change of size or price can fix this one."}</p>
                    )}
                  </div>
                  <div className="rounded-xl border border-[var(--line)] bg-[rgba(11,18,34,0.6)] p-3">
                    <div className="eyebrow mb-1">Hedge</div>
                    {result.hedge ? (
                      <>
                        <p className="mb-2 text-[0.8rem]">
                          {result.hedge.order.side === "sell" ? "Sell" : "Buy"} {result.hedge.order.size} {result.hedge.order.product_symbol}: net delta {result.hedge.net_delta_before_btc} → {result.hedge.net_delta_after_btc} BTC
                        </p>
                        <button className="btn btn-primary btn-sm w-full justify-center" disabled={!isKey || blocked} onClick={() => void send(result.hedge.order, "Hedge")}>
                          Hedge now
                        </button>
                      </>
                    ) : (
                      <p className="faint text-[0.8rem]">Suggested when the key's net delta reaches 80% of its cap.</p>
                    )}
                  </div>
                </div>
                {!isKey ? <p className="faint mt-2 text-xs">Marketplace strategies are checked here; their orders come from Delta's copy engine.</p> : null}
                {sent ? (
                  <div className="result mt-3" data-tone={sent.status === 200 ? "good" : sent.status === 403 ? "critical" : "warning"}>
                    <b>{sent.label}:</b>{" "}
                    {sent.status === 200
                      ? `accepted by ${venue?.label ?? "the venue"}, order ${sent.response?.result?.id} (${sent.response?.result?.state}).`
                      : sent.status === 403
                        ? `blocked by KAVACH (${(sent.response?.error?.reasons ?? []).map(reasonLabel).join(", ")}).`
                        : `HTTP ${sent.status}: ${sent.response?.error?.message ?? sent.response?.error?.code ?? "not sent"}.`}
                  </div>
                ) : null}
                {result.what_if ? (
                  <p className="faint mt-2 text-[0.72rem]">The decision above is for your what-if, so nothing can be sent from it. Press "Back to the live state" to check and send against the key's real position.</p>
                ) : null}
              </Step>
            </>
          )}
        </div>
      </div>
    </>
  );
}
