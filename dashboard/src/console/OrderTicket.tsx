// The order ticket: the owner sends an order as one of the keys, through the same gate a bot goes through, and sees
// at once what KAVACH decided and why. Presets make the classic mistakes on purpose.
import { useEffect, useMemo, useState } from "react";
import { postJSON, price } from "../api";
import { Icon } from "../components/icons";
import { useLive, VENUES } from "../live";
import { REASONS } from "../reasons";

function onTick(value: number, tick: number | null | undefined): string {
  const t = tick && tick > 0 ? tick : 0.5;
  const decimals = Math.max(0, Math.ceil(-Math.log10(t)) + 1);
  return (Math.round(value / t) * t).toFixed(Math.min(decimals, 8)).replace(/\.?0+$/, "");
}

type Result = { status: number; response: any } | null;

export function OrderTicket() {
  const { ticket, closeTicket, keys, state, notify, refresh } = useLive();
  const apiKeys = useMemo(() => keys.filter((k) => k.kind === "ApiKey"), [keys]);
  const quotes = state.market?.quotes ?? [];
  const [principal, setPrincipal] = useState("fleet");
  const [symbol, setSymbol] = useState("BTCUSD");
  const [side, setSide] = useState<"buy" | "sell">("buy");
  const [orderType, setOrderType] = useState<"limit_order" | "market_order">("limit_order");
  const [size, setSize] = useState("1");
  const [limit, setLimit] = useState("");
  const [postOnly, setPostOnly] = useState(false);
  const [reduceOnly, setReduceOnly] = useState(false);
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState<Result>(null);
  const quote = quotes.find((q) => q.symbol === symbol);

  useEffect(() => {
    if (!ticket) return;
    setPrincipal(ticket.principal ?? (apiKeys.some((k) => k.id === "fleet") ? "fleet" : (apiKeys[0]?.id ?? "fleet")));
    setSymbol(ticket.symbol ?? "BTCUSD");
    setSide(ticket.side ?? "buy");
    setOrderType(ticket.orderType ?? "limit_order");
    setSize(String(ticket.size ?? 1));
    setReduceOnly(Boolean(ticket.reduceOnly));
    setPostOnly(false);
    setLimit(ticket.price ?? "");
    setResult(null);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [ticket]);

  useEffect(() => {
    if (ticket && !limit && quote) setLimit(onTick(side === "buy" ? (quote.bid ?? quote.mark) : (quote.ask ?? quote.mark), quote.tick));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [quote?.symbol, ticket]);

  if (!ticket) return null;
  const venue = VENUES[state.venue ?? ""];
  // The presets make a mistake that adds risk: an order that shrinks the key's position or net delta passes every
  // lane limit by design (an exit is never blocked), so a "typo" on that side would rightly go through.
  const fatSize = 10 * (apiKeys.find((k) => k.id === principal)?.lane?.max_size ?? 10);
  const addingSide = (): "buy" | "sell" => {
    const s = state.keyState[principal] ?? {};
    const position = Number(s.positions?.[symbol]?.size ?? 0);
    const net = Number(s.net_delta_milli ?? 0);
    return position < 0 || (position === 0 && net < 0) ? "sell" : "buy";
  };
  const at = (factor: number) => quote && setLimit(onTick(quote.mark * factor, quote.tick));
  const submit = async () => {
    setBusy(true);
    const body: any = { principal, product_symbol: symbol, side, size: Number(size), order_type: orderType, post_only: postOnly, reduce_only: reduceOnly };
    if (orderType === "limit_order") body.limit_price = limit;
    const r = await postJSON("/kavach/console/order", body);
    setBusy(false);
    if (r.status !== 200) {
      setResult({ status: r.status, response: r.data });
      return;
    }
    setResult(r.data);
    refresh();
    if (r.data.status === 200) notify(`Order accepted by ${venue?.label ?? "the venue"}`);
  };
  const outcome = result ? result.status : null;
  const reasons: string[] = result?.response?.error?.reasons ?? result?.response?.reasons ?? [];
  return (
    <>
      <div className="scrim" onClick={closeTicket} />
      <aside className="drawer" role="dialog" aria-label="New order">
        <header className="flex items-center justify-between border-b border-[var(--line)] px-5 py-4">
          <div>
            <div className="eyebrow">Order ticket</div>
            <h3 className="text-lg font-bold">New order through KAVACH</h3>
          </div>
          <button className="btn btn-sm" onClick={closeTicket} aria-label="Close">
            <Icon name="x" size={15} />
          </button>
        </header>
        <div className="flex flex-col gap-4 overflow-y-auto px-5 py-4">
          <div className="result text-[0.82rem]" data-tone={state.venue === "delta-testnet" ? "warning" : undefined}>
            <b>{venue?.label ?? "Venue"}:</b>{" "}
            {state.venue === "delta-testnet"
              ? "an allowed order becomes a real order on Delta India testnet (test funds). Keep it tiny."
              : state.venue === "paper"
                ? "an allowed order fills on the paper account at Delta India's live bid and ask."
                : venue?.detail}
          </div>
          <div className="grid grid-cols-2 gap-3">
            <div>
              <label className="label" htmlFor="t-key">
                Send as key
              </label>
              <select id="t-key" className="field" value={principal} onChange={(e) => setPrincipal(e.target.value)}>
                {apiKeys.map((k) => (
                  <option key={k.id} value={k.id}>
                    {k.label}
                  </option>
                ))}
              </select>
            </div>
            <div>
              <label className="label" htmlFor="t-symbol">
                Market
              </label>
              <select
                id="t-symbol"
                className="field"
                value={symbol}
                onChange={(e) => {
                  setSymbol(e.target.value);
                  setLimit("");
                }}
              >
                {(quotes.length ? quotes.map((q) => q.symbol) : ["BTCUSD", "ETHUSD"]).map((s) => (
                  <option key={s} value={s}>
                    {s}
                  </option>
                ))}
              </select>
            </div>
          </div>
          {quote ? (
            <div className="flex items-center justify-between rounded-xl border border-[var(--line)] bg-[rgba(11,18,34,0.6)] px-3 py-2 text-[0.82rem]">
              <span>
                Mark <b className="tabular-nums">{price(quote.mark)}</b>
              </span>
              <span>
                Bid <b className="up tabular-nums">{price(quote.bid)}</b>
              </span>
              <span>
                Ask <b className="down tabular-nums">{price(quote.ask)}</b>
              </span>
            </div>
          ) : null}
          <div className="side-toggle" role="group" aria-label="Side">
            <button data-side="buy" aria-pressed={side === "buy"} onClick={() => setSide("buy")}>
              Buy / Long
            </button>
            <button data-side="sell" aria-pressed={side === "sell"} onClick={() => setSide("sell")}>
              Sell / Short
            </button>
          </div>
          <div className="grid grid-cols-2 gap-3">
            <div>
              <label className="label">Type</label>
              <div className="seg w-full">
                <button className="flex-1" aria-pressed={orderType === "limit_order"} onClick={() => setOrderType("limit_order")}>
                  Limit
                </button>
                <button className="flex-1" aria-pressed={orderType === "market_order"} onClick={() => setOrderType("market_order")}>
                  Market
                </button>
              </div>
            </div>
            <div>
              <label className="label" htmlFor="t-size">
                Size (contracts)
              </label>
              <input id="t-size" className="field" inputMode="numeric" value={size} onChange={(e) => setSize(e.target.value.replace(/\D/g, ""))} />
            </div>
          </div>
          {orderType === "limit_order" ? (
            <div>
              <label className="label" htmlFor="t-price">
                Limit price
              </label>
              <input id="t-price" className="field" inputMode="decimal" value={limit} onChange={(e) => setLimit(e.target.value)} />
              <div className="mt-2 flex flex-wrap gap-1.5">
                <button className="btn btn-sm" onClick={() => at(1)}>
                  At mark
                </button>
                <button className="btn btn-sm" onClick={() => at(side === "buy" ? 0.99 : 1.01)}>
                  1% passive
                </button>
                <button className="btn btn-sm" onClick={() => at(side === "buy" ? 0.7 : 1.3)}>
                  30% away (rests)
                </button>
              </div>
            </div>
          ) : null}
          <div className="flex flex-wrap gap-4 text-[0.86rem]">
            {orderType === "limit_order" ? (
              <label className="inline-flex items-center gap-2">
                <input type="checkbox" checked={postOnly} onChange={(e) => setPostOnly(e.target.checked)} /> Post-only
              </label>
            ) : null}
            <label className="inline-flex items-center gap-2">
              <input type="checkbox" checked={reduceOnly} onChange={(e) => setReduceOnly(e.target.checked)} /> Reduce-only
            </label>
          </div>
          <div>
            <div className="eyebrow mb-1.5">Try a mistake on purpose</div>
            <div className="flex flex-wrap gap-1.5">
              <button
                className="btn btn-sm"
                onClick={() => {
                  const adding = addingSide();
                  setSide(adding);
                  setSize(String(fatSize));
                  setOrderType("limit_order");
                  if (quote) at(adding === "buy" ? 0.7 : 1.3);
                }}
              >
                Fat finger: {fatSize.toLocaleString("en-IN")}
              </button>
              <button
                className="btn btn-sm"
                onClick={() => {
                  const adding = addingSide();
                  setSide(adding);
                  setSize("1");
                  setOrderType("limit_order");
                  if (quote) at(adding === "buy" ? 1.03 : 0.97);
                }}
              >
                Price typo: 3% through
              </button>
              <button className="btn btn-sm" onClick={() => setSymbol(quotes.find((q) => !["BTCUSD", "ETHUSD"].includes(q.symbol))?.symbol ?? "SOLUSD")}>
                Wrong market
              </button>
            </div>
          </div>
          <button className="btn btn-primary justify-center py-2.5" disabled={busy || !size || (orderType === "limit_order" && !limit)} onClick={() => void submit()}>
            <Icon name="shieldCheck" size={16} /> {side === "buy" ? "Buy" : "Sell"} {size || 0} {symbol} through KAVACH
          </button>
          {result ? (
            outcome === 200 ? (
              <div className="result" data-tone="good">
                <div className="font-bold">Allowed and sent</div>
                <p className="muted mt-1 text-sm">
                  {venue?.label ?? "The venue"} accepted order <span className="mono">{result.response?.result?.id}</span> ({result.response?.result?.state}).
                </p>
              </div>
            ) : outcome === 403 ? (
              <div className="result" data-tone="critical">
                <div className="font-bold">Blocked by KAVACH before it reached the exchange</div>
                <ul className="mt-2 flex flex-col gap-1.5">
                  {reasons.map((r) => (
                    <li key={r} className="text-[0.84rem]">
                      <b>{REASONS[r]?.label ?? r}</b> <span className="code-chip ml-1">{r}</span>
                      <div className="muted text-[0.8rem]">{REASONS[r]?.why}</div>
                    </li>
                  ))}
                </ul>
              </div>
            ) : outcome === 202 ? (
              <div className="result" data-tone="warning">
                <div className="font-bold">Held for the owner's 2FA</div>
                <p className="muted mt-1 text-sm">Approve it in Alerts &amp; approvals.</p>
              </div>
            ) : (
              <div className="result" data-tone="warning">
                <div className="font-bold">Not sent (HTTP {outcome})</div>
                <p className="muted mt-1 text-sm">
                  {result.response?.error?.message ?? result.response?.error?.code ?? result.response?.response?.error?.code ?? "The venue refused the order."}
                </p>
              </div>
            )
          ) : null}
        </div>
      </aside>
    </>
  );
}
