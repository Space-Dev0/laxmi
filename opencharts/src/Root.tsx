import { lazy, Suspense, useEffect, useState } from "react";
import { createDemoAdapter } from "./adapter/demo.ts";
import { createLaxmiAdapter } from "./adapter/laxmi.ts";
import { OpenChartsProvider } from "./adapter/provider.tsx";
import type { OpenChartsAdapter } from "./adapter/types.ts";
import { chooseAdapter } from "./adapterChoice.ts";
import { LaxmiStrategyBar } from "./components/LaxmiStrategyBar.tsx";
import { TradingPage } from "./pages/TradingPage.tsx";
import { TerminalProvider } from "./terminal/context.tsx";
import { Terminal } from "./terminal/Terminal.tsx";

const choice = chooseAdapter(import.meta.env);

const HyperliquidApp = lazy(() => import("./hyperliquid/ui/HyperliquidApp.tsx"));

function Loading() {
  return (
    <div className="flex h-full w-full items-center justify-center text-xs text-muted-foreground">
      Loading…
    </div>
  );
}

/** The live examples, each loaded only when chosen. */
const LIVE_EXAMPLES: Partial<Record<typeof choice, () => Promise<OpenChartsAdapter>>> = {
  binance: () =>
    import("../examples/binance-adapter/binance-adapter.ts").then((m) => m.createBinancePaperAdapter()),
  okx: () => import("../examples/okx-adapter/okx-adapter.ts").then((m) => m.createOkxPaperAdapter()),
};

function LaxmiTerminalRoot() {
  const [adapter] = useState<OpenChartsAdapter>(() => createLaxmiAdapter());
  return (
    <OpenChartsProvider adapter={adapter}>
      <TerminalProvider>
        <div className="flex h-full w-full flex-col overflow-hidden">
          <LaxmiStrategyBar />
          <div className="min-h-0 flex-1">
            <TradingPage />
          </div>
        </div>
      </TerminalProvider>
    </OpenChartsProvider>
  );
}

function LiveExampleOrDemo() {
  const loadExample = LIVE_EXAMPLES[choice];
  const [adapter, setAdapter] = useState<OpenChartsAdapter | null>(() =>
    loadExample ? null : createDemoAdapter(),
  );

  useEffect(() => {
    if (!loadExample) return;
    loadExample()
      .then(setAdapter)
      .catch((err: unknown) => {
        console.error(`[opencharts] failed to load the ${choice} adapter; using the demo`, err);
        setAdapter(createDemoAdapter());
      });
  }, [loadExample]);

  if (!adapter) return null;
  return (
    <OpenChartsProvider adapter={adapter}>
      <Terminal />
    </OpenChartsProvider>
  );
}

export function Root() {
  if (choice === "laxmi") {
    return <LaxmiTerminalRoot />;
  }
  if (choice === "hyperliquid") {
    return (
      <Suspense fallback={<Loading />}>
        <HyperliquidApp />
      </Suspense>
    );
  }
  return <LiveExampleOrDemo />;
}
