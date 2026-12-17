import { useQueryClient } from "@tanstack/react-query";
import { useCallback, useEffect, useState } from "react";
import {
  fetchLaxmiHealth,
  getLaxmiOrderStrategyMode,
  setLaxmiOrderStrategyMode,
  triggerLaxmiStrategyAction,
  type LaxmiHealth,
  type LaxmiOrderStrategyMode,
} from "../adapter/laxmi.ts";
import { useTerminal } from "../terminal/use-terminal.ts";

function stripRootSymbol(sym: string): string {
  const m = /^([A-Z0-9&-]+?)\d{2}[A-Z]{3}(?:FUT|\d+(?:\.\d+)?(?:CE|PE))$/.exec(sym.toUpperCase());
  return m?.[1] ?? sym.toUpperCase();
}

export function LaxmiStrategyBar() {
  const { selectedSymbol, setSelectedSymbol, symbols, setTimeframe } = useTerminal();
  const queryClient = useQueryClient();
  const [health, setHealth] = useState<LaxmiHealth | null>(null);
  const [busy, setBusy] = useState(false);
  const [statusMsg, setStatusMsg] = useState<string>("");
  const [ticketMode, setTicketMode] = useState<LaxmiOrderStrategyMode>(() =>
    getLaxmiOrderStrategyMode(),
  );

  useEffect(() => {
    if (symbols.length > 0 && !symbols.some((s) => s.name === selectedSymbol)) {
      const pick = symbols.find((s) => s.name === "NIFTY") ?? symbols[0];
      if (pick) {
        setSelectedSymbol(pick.name);
        setTimeframe("5m");
      }
    }
  }, [symbols, selectedSymbol, setSelectedSymbol, setTimeframe]);

  const refreshAll = useCallback(async () => {
    try {
      const h = await fetchLaxmiHealth();
      setHealth(h);
    } catch {
      // Backend temporarily unavailable; keep last health snapshot.
    }
    await queryClient.invalidateQueries();
  }, [queryClient]);

  useEffect(() => {
    let active = true;
    const load = async () => {
      try {
        const h = await fetchLaxmiHealth();
        if (active) setHealth(h);
      } catch {
        // Ignore poll failure
      }
    };
    void load();
    const id = setInterval(() => void load(), 4000);
    return () => {
      active = false;
      clearInterval(id);
    };
  }, []);

  const runAction = useCallback(
    async (body: Record<string, unknown>) => {
      setBusy(true);
      try {
        const res = await triggerLaxmiStrategyAction(body);
        setHealth(res.health);
        setStatusMsg(res.message);
        await queryClient.invalidateQueries();
      } catch (err) {
        setStatusMsg(err instanceof Error ? err.message : String(err));
      } finally {
        setBusy(false);
      }
    },
    [queryClient],
  );

  const rootSym = stripRootSymbol(selectedSymbol || "NIFTY");
  const isIndex = rootSym === "NIFTY" || rootSym === "BANKNIFTY";
  const reg = health?.s1_nifty_regime;
  const regType = reg?.opt_type || "—";
  const regColor =
    regType === "CE"
      ? "text-emerald-400 border-emerald-500/40 bg-emerald-500/10"
      : regType === "PE"
        ? "text-rose-400 border-rose-500/40 bg-rose-500/10"
        : "text-amber-300 border-amber-500/40 bg-amber-500/10";

  const pnl = health?.net_day_pnl ?? 0;
  const pnlColor = pnl >= 0 ? "text-emerald-400" : "text-rose-400";

  return (
    <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border bg-card px-3 py-1.5 text-xs text-foreground">
      <div className="flex flex-wrap items-center gap-2">
        <span className="font-semibold tracking-wide text-primary">LAXMI TERMINAL</span>

        <button
          type="button"
          disabled={busy}
          onClick={() =>
            void runAction({ action: "paper", enabled: health?.mode !== "PAPER" })
          }
          className={`rounded border px-2 py-0.5 font-medium ${
            health?.mode === "LIVE"
              ? "border-rose-500/60 bg-rose-500/15 text-rose-300"
              : "border-sky-500/50 bg-sky-500/15 text-sky-300"
          }`}
          title="Toggle Paper vs Live execution mode"
        >
          {health?.mode ?? "PAPER"}
        </button>

        <span className={`rounded border px-2 py-0.5 font-medium ${regColor}`}>
          NIFTY 5m: {regType}
          {reg?.ema_fast != null && reg?.ema_slow != null
            ? ` (${reg.ema_fast} / ${reg.ema_slow}${reg.adx14 ? ` | ADX ${reg.adx14}` : ""})`
            : ""}
        </span>

        <span className={`font-mono font-semibold ${pnlColor}`}>
          Day P&amp;L: ₹{pnl >= 0 ? `+${pnl.toFixed(2)}` : pnl.toFixed(2)}
        </span>

        <span className="text-muted-foreground">
          Losses: {health?.daily_losses_count ?? 0}/
          {health?.max_losses_per_day && health.max_losses_per_day > 0
            ? health.max_losses_per_day
            : "∞"}
          {health?.daily_loss_cap_reached ? " [HALTED]" : ""}
        </span>

        {(["S1", "S2", "S3"] as const).map((sid) => {
          const on = Boolean(health?.strategies?.[sid]);
          return (
            <button
              key={sid}
              type="button"
              disabled={busy}
              onClick={() =>
                void runAction({
                  action: on ? "disable" : "enable",
                  target: sid.slice(1),
                })
              }
              className={`rounded border px-1.5 py-0.5 text-[11px] font-medium ${
                on
                  ? "border-emerald-500/50 bg-emerald-500/15 text-emerald-300"
                  : "border-border bg-muted/40 text-muted-foreground"
              }`}
            >
              {sid}:{on ? "ON" : "OFF"}
            </button>
          );
        })}

        {health?.s1_last_scan_candidates && health.s1_last_scan_candidates.length > 0 && (
          <div className="hidden items-center gap-1 xl:flex">
            <span className="text-muted-foreground">S1 Top:</span>
            {health.s1_last_scan_candidates.slice(0, 4).map((sym) => (
              <button
                key={sym}
                type="button"
                onClick={() => setSelectedSymbol(sym)}
                className="rounded border border-border px-1.5 py-0.5 text-[11px] hover:bg-muted"
              >
                {sym}
              </button>
            ))}
          </div>
        )}
      </div>

      <div className="flex flex-wrap items-center gap-1.5">
        <button
          type="button"
          onClick={() => {
            const next: LaxmiOrderStrategyMode =
              ticketMode === "S2_OPTION" ? "S3_HEDGE" : "S2_OPTION";
            setLaxmiOrderStrategyMode(next);
            setTicketMode(next);
          }}
          className="rounded border border-border bg-muted/40 px-2 py-0.5 text-[11px] hover:bg-muted"
          title="Select which Laxmi strategy handles Buy/Sell orders from the Order Ticket"
        >
          Ticket: {ticketMode === "S2_OPTION" ? "S2 ATM Option" : "S3 Hedge+Fut"}
        </button>

        <button
          type="button"
          disabled={busy || isIndex}
          onClick={() =>
            void runAction({ action: "quick_trade", command: "buy_call", symbol: rootSym })
          }
          className="rounded bg-emerald-600/80 px-2 py-0.5 font-medium text-white hover:bg-emerald-600 disabled:opacity-40"
        >
          S2 Buy CE ({rootSym})
        </button>
        <button
          type="button"
          disabled={busy || isIndex}
          onClick={() =>
            void runAction({ action: "quick_trade", command: "buy_put", symbol: rootSym })
          }
          className="rounded bg-rose-600/80 px-2 py-0.5 font-medium text-white hover:bg-rose-600 disabled:opacity-40"
        >
          S2 Buy PE ({rootSym})
        </button>
        <button
          type="button"
          disabled={busy || isIndex}
          onClick={() =>
            void runAction({ action: "quick_trade", command: "long", symbol: rootSym })
          }
          className="rounded border border-emerald-500/50 px-2 py-0.5 text-emerald-300 hover:bg-emerald-500/15 disabled:opacity-40"
        >
          S3 Long
        </button>
        <button
          type="button"
          disabled={busy || isIndex}
          onClick={() =>
            void runAction({ action: "quick_trade", command: "short", symbol: rootSym })
          }
          className="rounded border border-rose-500/50 px-2 py-0.5 text-rose-300 hover:bg-rose-500/15 disabled:opacity-40"
        >
          S3 Short
        </button>
        <button
          type="button"
          disabled={busy}
          onClick={() => void runAction({ action: "scan" })}
          className="rounded border border-primary/50 bg-primary/15 px-2 py-0.5 font-medium text-primary hover:bg-primary/25 disabled:opacity-40"
        >
          Scan S1
        </button>
        <button
          type="button"
          disabled={busy}
          onClick={() =>
            void runAction({ action: health?.paused ? "resume" : "pause" })
          }
          className="rounded border border-border px-2 py-0.5 hover:bg-muted disabled:opacity-40"
        >
          {health?.paused ? "Resume" : "Pause"}
        </button>
        <button
          type="button"
          disabled={busy}
          onClick={() => void runAction({ action: "exit_all" })}
          className="rounded border border-rose-500/50 bg-rose-500/15 px-2 py-0.5 text-rose-300 hover:bg-rose-500/25 disabled:opacity-40"
        >
          Exit All
        </button>
        <button
          type="button"
          disabled={busy}
          onClick={() => void refreshAll()}
          className="rounded border border-border px-2 py-0.5 text-muted-foreground hover:bg-muted"
        >
          Sync
        </button>
      </div>

      {statusMsg && (
        <div className="w-full truncate text-[11px] text-amber-300">
          &gt;&gt; {statusMsg}
        </div>
      )}
    </div>
  );
}
