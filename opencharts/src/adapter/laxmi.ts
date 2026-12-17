import type {
  Account,
  Candle,
  ClosedPosition,
  Order,
  PlaceOrderInput,
  Position,
  Symbol,
} from "../services/schemas.ts";
import type {
  CandleRequest,
  ConnectionState,
  MarketEvent,
  OpenChartsAdapter,
  OrderModification,
  Page,
  PositionModification,
  Quote,
  TradingEvent,
  Unsubscribe,
} from "./types.ts";

export type LaxmiOrderStrategyMode = "S2_OPTION" | "S3_HEDGE";

export interface LaxmiHealth {
  mode: "LIVE" | "PAPER";
  strategies: Record<string, boolean>;
  paused: boolean;
  shutdown: boolean;
  daily_losses_count: number;
  max_losses_per_day: number;
  daily_loss_cap_reached: boolean;
  open_count: number;
  daily_realized_pnl: number;
  unrealized_pnl: number;
  net_day_pnl: number;
  s1_last_scan_candidates?: string[];
  s1_last_scan_time?: string | null;
  s1_nifty_regime?: {
    opt_type?: string;
    ema_fast?: number;
    ema_slow?: number;
    adx14?: number | null;
    atr14_pct?: number | null;
    updated_at?: string;
  };
}

let activeStrategyMode: LaxmiOrderStrategyMode = "S2_OPTION";

export function getLaxmiOrderStrategyMode(): LaxmiOrderStrategyMode {
  return activeStrategyMode;
}

export function setLaxmiOrderStrategyMode(mode: LaxmiOrderStrategyMode): void {
  activeStrategyMode = mode;
}

async function fetchJson<T>(url: string, init?: RequestInit): Promise<T> {
  const resp = await fetch(url, {
    ...init,
    headers: {
      "Content-Type": "application/json",
      ...(init?.headers ?? {}),
    },
  });
  const text = await resp.text();
  let parsed: unknown = null;
  if (text) {
    try {
      parsed = JSON.parse(text);
    } catch {
      parsed = null;
    }
  }
  if (!resp.ok) {
    const errObj = parsed as { error?: string; message?: string } | null;
    throw new Error(errObj?.error ?? errObj?.message ?? `HTTP ${resp.status}`);
  }
  return parsed as T;
}

export async function fetchLaxmiHealth(): Promise<LaxmiHealth> {
  return fetchJson<LaxmiHealth>("/api/opencharts/health");
}

export async function triggerLaxmiStrategyAction(
  body: Record<string, unknown>,
): Promise<{ ok: boolean; message: string; health: LaxmiHealth }> {
  return fetchJson<{ ok: boolean; message: string; health: LaxmiHealth }>(
    "/api/opencharts/strategy-action",
    {
      method: "POST",
      body: JSON.stringify(body),
    },
  );
}

/**
 * OpenCharts adapter wired directly to Laxmi's Python HTTP/SSE bridge (/api/opencharts/*).
 * Serves live NSE/NFO + NIFTY candles, WebSocket/fallback quotes, live/paper S1/S2/S3
 * positions, and routes terminal orders into LaxmiStrategyManager.
 */
export function createLaxmiAdapter(basePrefix = "/api/opencharts"): OpenChartsAdapter {
  let connState: ConnectionState = "disconnected";
  let eventSource: EventSource | null = null;
  let watchedSymbols = ["NIFTY", "JSWSTEEL", "TITAN", "RELIANCE"];
  const connListeners = new Set<(state: ConnectionState) => void>();
  const marketListeners = new Set<(event: MarketEvent) => void>();
  const tradingListeners = new Set<(event: TradingEvent) => void>();
  let lastAccountId = "00000000-0000-4000-8000-000000000002";

  const emitConn = (next: ConnectionState) => {
    connState = next;
    for (const h of connListeners) h(next);
  };

  const openStream = () => {
    if (typeof EventSource === "undefined") {
      emitConn("connected");
      return;
    }
    if (eventSource) {
      eventSource.close();
      eventSource = null;
    }
    emitConn("connecting");
    const url = `${basePrefix}/stream?symbols=${encodeURIComponent(watchedSymbols.join(","))}`;
    const es = new EventSource(url);
    eventSource = es;

    es.onopen = () => emitConn("connected");
    es.onerror = () => {
      if (connState === "connected") emitConn("reconnecting");
    };
    es.onmessage = (msg) => {
      try {
        const data = JSON.parse(msg.data) as
          | { type: "tick"; symbol: string; bid: number; ask: number; timestamp?: number }
          | { type: "snapshot"; positions: Position[]; account: Account };
        if (data.type === "tick") {
          for (const h of marketListeners) h(data);
        } else if (data.type === "snapshot") {
          lastAccountId = data.account.id;
          for (const p of data.positions) {
            for (const h of tradingListeners) {
              h({
                type: "position.updated",
                accountId: data.account.id,
                positionId: p.id,
                entity: p,
                unrealizedPnl: p.unrealizedPnl,
                quantity: p.quantity,
                averagePrice: p.entryPrice,
              });
            }
          }
          for (const h of tradingListeners) {
            h({
              type: "account.updated",
              accountId: data.account.id,
              equity: data.account.equity,
              balance: data.account.balance,
              freeMargin: data.account.freeMargin,
              marginUsed: data.account.margin,
            });
          }
        }
      } catch {
        // ignore malformed keepalive messages
      }
    };
  };

  const emitTradingRefresh = async () => {
    try {
      const [accounts, positions] = await Promise.all([
        fetchJson<Account[]>(`${basePrefix}/accounts`),
        fetchJson<Position[]>(`${basePrefix}/positions`),
      ]);
      const acc = accounts[0];
      if (!acc) return;
      lastAccountId = acc.id;
      for (const h of tradingListeners) {
        h({
          type: "account.updated",
          accountId: acc.id,
          equity: acc.equity,
          balance: acc.balance,
          freeMargin: acc.freeMargin,
          marginUsed: acc.margin,
        });
      }
      for (const p of positions) {
        for (const h of tradingListeners) {
          h({
            type: "position.updated",
            accountId: acc.id,
            positionId: p.id,
            entity: p,
            unrealizedPnl: p.unrealizedPnl,
          });
        }
      }
    } catch {
      // ignore transient refresh failure
    }
  };

  return {
    name: "laxmi",
    marketData: {
      async getSymbols(): Promise<Symbol[]> {
        return fetchJson<Symbol[]>(`${basePrefix}/symbols`);
      },

      async getCandles(request: CandleRequest): Promise<Candle[]> {
        const params = new URLSearchParams({
          symbol: request.symbol,
          timeframe: request.timeframe,
        });
        if (request.limit != null) params.set("limit", String(request.limit));
        if (request.fromMs != null) params.set("fromMs", String(Math.floor(request.fromMs)));
        if (request.toMs != null) params.set("toMs", String(Math.floor(request.toMs)));
        return fetchJson<Candle[]>(`${basePrefix}/candles?${params.toString()}`);
      },

      async getQuote(symbol: string): Promise<Quote | null> {
        return fetchJson<Quote | null>(
          `${basePrefix}/quote?symbol=${encodeURIComponent(symbol)}`,
        );
      },

      subscribe(handler: (event: MarketEvent) => void): Unsubscribe {
        marketListeners.add(handler);
        return () => {
          marketListeners.delete(handler);
        };
      },

      connect(): void {
        openStream();
      },

      disconnect(): void {
        if (eventSource) {
          eventSource.close();
          eventSource = null;
        }
        emitConn("disconnected");
      },

      onConnectionChange(handler: (state: ConnectionState) => void): Unsubscribe {
        connListeners.add(handler);
        return () => {
          connListeners.delete(handler);
        };
      },

      getConnectionState(): ConnectionState {
        return connState;
      },

      setSymbolInterest(symbols: string[]): void {
        const next = symbols.map((s) => s.trim().toUpperCase()).filter(Boolean).slice(0, 8);
        if (next.length > 0 && next.join(",") !== watchedSymbols.join(",")) {
          watchedSymbols = next;
          if (eventSource) openStream();
        }
      },
    },

    trading: {
      async getAccounts(): Promise<Account[]> {
        const accounts = await fetchJson<Account[]>(`${basePrefix}/accounts`);
        if (accounts[0]) lastAccountId = accounts[0].id;
        return accounts;
      },

      async getPositions(): Promise<Position[]> {
        return fetchJson<Position[]>(`${basePrefix}/positions`);
      },

      async getOrders(): Promise<Order[]> {
        return fetchJson<Order[]>(`${basePrefix}/orders`);
      },

      async getClosedPositions(_accountId: string, page = 1): Promise<Page<ClosedPosition>> {
        return fetchJson<Page<ClosedPosition>>(`${basePrefix}/closed?page=${page}`);
      },

      async placeOrder(input: PlaceOrderInput): Promise<Order> {
        const res = await fetchJson<{ order: Order }>(`${basePrefix}/orders`, {
          method: "POST",
          body: JSON.stringify({
            ...input,
            strategyMode: activeStrategyMode,
          }),
        });
        void emitTradingRefresh();
        return res.order;
      },

      async modifyOrder(_orderId: string, _mod: OrderModification): Promise<Order> {
        throw new Error("Laxmi executes IOC/instant orders; modify an active position by closing/re-entering.");
      },

      async cancelOrder(): Promise<void> {
        throw new Error("Laxmi uses IOC orders with no resting limit order book.");
      },

      async cancelAllOrders(): Promise<void> {
        // No resting pending orders in IOC mode.
      },

      async closePosition(positionId: string): Promise<void> {
        await fetchJson(`${basePrefix}/positions/${encodeURIComponent(positionId)}`, {
          method: "DELETE",
        });
        for (const h of tradingListeners) {
          h({ type: "position.closed", accountId: lastAccountId, positionId });
        }
        void emitTradingRefresh();
      },

      async closeAllPositions(): Promise<void> {
        await fetchJson(`${basePrefix}/positions`, { method: "DELETE" });
        void emitTradingRefresh();
      },

      async modifyPosition(_positionId: string, _mod: PositionModification): Promise<Position> {
        throw new Error("SL/TP in Laxmi is managed automatically by multi-lot trailing and 5m EMA crossovers.");
      },

      subscribe(handler: (event: TradingEvent) => void): Unsubscribe {
        tradingListeners.add(handler);
        return () => {
          tradingListeners.delete(handler);
        };
      },
    },
  };
}
