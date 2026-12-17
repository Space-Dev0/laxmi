# Laxmi Algorithmic Trading Bot

A live multi-strategy algorithmic trading system for NSE/NFO markets powered by the Mirae Asset mStock Open API (`tradingapi_a`) and Chartink screener scans.

## Active Strategies (Concurrent Execution Supported)

| Strategy | Trigger | Instrument & Rules |
| :---: | :--- | :--- |
| **Strategy 1** | Dual Chartink Scan (`NIFTY` 5m `EMA5` vs `EMA25`) | `CE` (`oi-10052048`) `09:45–11:00` when `EMA5 > EMA25`; `PE` (`adx-1234568202`) `09:45–10:30` when `EMA5` is `>= 0.05%` below `EMA25`. Evaluates `Top 3` leaders (`ATM` `<= ₹25k/lot`, max `2` open), gating fresh entries on rising 5m Stock `ADX(14)` (`slope3 > 0`), `ADX < 40.0`, and `ATR(14)% >= 0.25%` (`min_entry_atr_pct`), with C2 `2 / 3 / 4`-lot conviction scaling. Buys opposite `OTM-1` hedge at `-12.5%` drop, scales out via `multi_lot_trailing` (`+15%/1.10x`, `+35%/1.20x`, `+50%` + `60%` runner cap), exits cleanly on `DYNAMIC_PHASE` + `EXIT_ON_FIRST_ROTATION`, and enforces `90m < 2%` max-hold exit. |
| **Strategy 2** | Manual `buy call <SCRIP>` / `buy put <SCRIP>` | `2` lots `ATM` Call/Put with continuous Call ↔ Put rotation on underlying future 5m EMA crossover (`FIRST_MET`). |
| **Strategy 3** | Manual `long <SCRIP>` / `short <SCRIP>` | `1` lot `ITM-1` Put/Call hedge → `5s` gap → Buy/Sell Current Month Future; keeps initial hedge open and rotates only Future leg on 5m EMA crossover. |
| **Universal Safeguards** | Daily Loss & Capital Caps | Stops all new entries and S2/S3 rotations after **3 losing trades** on the same IST day (`max_losses_per_day: 3`), and exits all positions on `-20%` portfolio/position capital loss (`max_capital_loss_pct: 20.0`). |

## Repository Layout

- `main.py` — CLI entry point, broker OTP/cached session bootstrap, WebSocket ticker setup, and interactive multi-strategy console.
- `laxmi_strategy_engine.py` — Unified multi-strategy execution engine (`LaxmiStrategyManager`) managing Strategy 1/2/3 entries, C2 ADX/ATR sizing & guards, multi-lot trailing, hedging, rotation, and risk caps.
- `market_utils.py` — Wilder `ADX(14)` / `ATR(14)` calculations, 5m EMA crossover signals, NFO tick-size rounding, quote age/spread validation, and execution price helpers.
- `chartink_client.py` & `set_chartink_session.py` — Authenticated Chartink scanner client with cookie persistence and session setup helper.
- `instrument_utils.py` — Instrument master loader, freshness checks, and NFO expiry/strike resolution.
- `tradingapi_a/` — Mirae Asset mStock Open API REST (`mconnect.py`) and WebSocket (`mticker.py`) wrappers.
- `config.yaml` — Strategy parameters, defaults, screener URLs, and risk settings.
- `test_laxmi_strategies.py` — Unit test suite (`pytest`) covering strategy execution, guards, scaling, tick rounding, and risk rules.
- `laxmi_opencharts_bridge.py` & `opencharts/` — Integrated OpenCharts terminal UI (`VITE_ADAPTER=laxmi`), HTTP/SSE market-data & trading bridge, and Laxmi strategy control bar.

## Running Live / Multi-Strategy

```bash
# Deploy ALL enabled strategies (S1 + S2 + S3) LIVE + OpenCharts UI (http://127.0.0.1:8787):
uv run main.py

# Deploy specific strategies at once (e.g. Strategy 1 + 3):
uv run main.py --strategies 1,3

# Deploy with startup commands or Paper Simulation mode (or disable UI with --no-ui):
uv run main.py --cmd "long abb; buy call hal; scan"
uv run main.py --paper
```

## OpenCharts Terminal (Standalone or Live)

OpenCharts is pre-configured (`opencharts/.env.local` -> `VITE_ADAPTER=laxmi`, built to `opencharts/dist/`):

- **Integrated with Bot (`main.py`)**: Starts automatically at `http://127.0.0.1:8787` whenever `opencharts.enabled: true` in `config.yaml` (override port with `--ui-port` or disable with `--no-ui`).
- **Standalone Paper Mode (No OTP needed)**:
  ```powershell
  .venv\Scripts\python.exe laxmi_opencharts_bridge.py
  # Open http://127.0.0.1:8787 in Chrome/Edge
  ```
- **Frontend Hot-Reload Dev Server** (optional, proxies `/api` to `127.0.0.1:8787`; note PowerShell requires `cmd /c npm.cmd` if `.ps1` scripts are restricted):
  ```powershell
  cd opencharts
  cmd /c npm.cmd run dev
  # Open http://localhost:5173
  ```

## Console Commands

- `status` / `strategies` — View active strategy states, open positions, NIFTY 5m regime, and daily P&L.
- `enable <1|2|3|1,3|all>` / `disable <...>` — Toggle individual or multiple strategies live.
- `scan` / `long <SCRIP>` / `short <SCRIP>` / `buy call <SCRIP>` / `buy put <SCRIP>` — Manual scans and S2/S3 orders (supports `;`-separated batching).
- `pause` / `resume` / `paper on` / `paper off` / `exit [SCRIP|ALL]` / `quit` — Runtime control and square-off.

## Running Tests

```bash
.venv\Scripts\pytest.exe -v
```
