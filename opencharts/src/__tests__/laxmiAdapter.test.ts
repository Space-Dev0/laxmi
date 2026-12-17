import { describe, expect, it, vi } from "vitest";
import { chooseAdapter } from "../adapterChoice.ts";
import { runAdapterConformance } from "../adapter/conformance.ts";
import { createLaxmiAdapter } from "../adapter/laxmi.ts";

const MOCK_SYMBOLS = [
  {
    id: "NIFTY",
    name: "NIFTY",
    displayName: "NIFTY 50 Index",
    category: "INDICES",
    contractSize: 75,
    tickSize: 0.05,
    tickValue: 0.05,
    marginPercent: 20,
    maxLeverage: 5,
    commission: 0,
    swapLong: 0,
    swapShort: 0,
    tradingHoursStart: "09:15",
    tradingHoursEnd: "15:30",
    isActive: true,
  },
];

const MOCK_CANDLES = Array.from({ length: 60 }, (_, idx) => {
  const base = 1765800000 + idx * 300;
  return {
    time: base,
    open: 25800 + idx,
    high: 25815 + idx,
    low: 25790 + idx,
    close: 25805 + idx,
    volume: 1000 + idx,
  };
});

function installMockFetch() {
  return vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
    const url = typeof input === "string" ? input : input.toString();
    const okJson = (payload: unknown) =>
      new Response(JSON.stringify(payload), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    if (url.includes("/symbols")) return okJson(MOCK_SYMBOLS);
    if (url.includes("/candles")) {
      const parsed = new URL(url, "http://localhost");
      const fromMs = parsed.searchParams.get("fromMs");
      const toMs = parsed.searchParams.get("toMs");
      const limit = Number(parsed.searchParams.get("limit") || "300");
      let rows = MOCK_CANDLES;
      if (fromMs) rows = rows.filter((c) => c.time * 1000 >= Number(fromMs));
      if (toMs) rows = rows.filter((c) => c.time * 1000 < Number(toMs));
      return okJson(rows.slice(-limit));
    }
    if (url.includes("/quote")) {
      return okJson({ symbol: "NIFTY", bid: 25850, ask: 25850.05, timestamp: 1765810000000 });
    }
    if (url.includes("/accounts")) {
      return okJson([
        {
          id: "00000000-0000-4000-8000-000000000002",
          userId: "laxmi-trader",
          templateId: "laxmi-s1-s2-s3",
          label: "Laxmi Bot (PAPER)",
          status: "ACTIVE",
          balance: 150000,
          equity: 150000,
          margin: 0,
          freeMargin: 150000,
          phase: "PAPER",
          startDate: "2026-12-16T09:15:00+05:30",
          createdAt: "2026-12-16T09:15:00+05:30",
          updatedAt: "2026-12-16T09:15:00+05:30",
          isHftMode: false,
        },
      ]);
    }
    if (url.includes("/positions")) return okJson([]);
    if (url.includes("/orders")) return okJson([]);
    if (url.includes("/closed")) {
      return okJson({ data: [], total: 0, page: 1, pageSize: 50, totalPages: 1 });
    }
    return okJson({});
  });
}

describe("laxmi adapter selection", () => {
  it("selects laxmi when VITE_ADAPTER=laxmi", () => {
    expect(chooseAdapter({ VITE_ADAPTER: "laxmi" })).toBe("laxmi");
  });
});

installMockFetch();
runAdapterConformance("laxmi (mocked bridge)", () => createLaxmiAdapter(), {
  symbol: "NIFTY",
  timeframe: "5m",
  tickTimeoutMs: 50,
});
