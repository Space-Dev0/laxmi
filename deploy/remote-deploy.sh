#!/usr/bin/env bash
set -euo pipefail

APP_DIR="/opt/laxmi"
ENV_FILE="/etc/laxmi/laxmi.env"
FORCE_RESTART="${FORCE_RESTART:-0}"
BRANCH="${DEPLOY_BRANCH:-main}"

if [[ -f "$ENV_FILE" ]]; then
  set -a
  # shellcheck disable=SC1090
  source "$ENV_FILE"
  set +a
fi

cd "$APP_DIR"

PREV_SHA="$(git rev-parse HEAD)"
echo "[deploy] Current commit: $PREV_SHA"

git fetch origin "$BRANCH"
NEW_SHA="$(git rev-parse "origin/$BRANCH")"
echo "[deploy] Target commit:  $NEW_SHA"

if [[ "$PREV_SHA" == "$NEW_SHA" && "$FORCE_RESTART" != "1" ]]; then
  echo "[deploy] Already at $NEW_SHA; ensuring service is active."
  if ! systemctl is-active --quiet laxmi; then
    sudo systemctl restart laxmi
  fi
  exit 0
fi

# Guard restart during NSE live market hours (Mon-Fri 09:15-15:30 IST) if live positions are open
SHOULD_GUARD=0
if [[ "$FORCE_RESTART" != "1" ]] && systemctl is-active --quiet laxmi; then
  IST_DAY=$(TZ=Asia/Kolkata date +%u)   # 1=Mon .. 7=Sun
  IST_HM=$(TZ=Asia/Kolkata date +%H%M) # 0915..1530
  if (( IST_DAY <= 5 )) && (( 10#$IST_HM >= 915 )) && (( 10#$IST_HM <= 1530 )); then
    HEALTH_JSON=$(curl -fsS -H "Authorization: Bearer ${LAXMI_API_TOKEN:-}" "http://127.0.0.1:${LAXMI_OPENCHARTS_PORT:-8787}/api/opencharts/health" || echo "{}")
    GUARD_CHECK=$(python3 -c "
import json, sys
d = json.loads(sys.argv[1] or '{}')
mode = str(d.get('mode', '')).upper()
open_cnt = int(d.get('open_count') or 0)
print('GUARD' if (mode == 'LIVE' and open_cnt > 0) else 'OK')
" "$HEALTH_JSON")
    if [[ "$GUARD_CHECK" == "GUARD" ]]; then
      SHOULD_GUARD=1
    fi
  fi
fi

# Pull code (preserves untracked config.local.yaml and .cache/)
git reset --hard "$NEW_SHA"

# Sync Python environment
/home/ubuntu/.local/bin/uv sync --frozen

# Build OpenCharts static UI if changed or missing
if [[ ! -d opencharts/dist ]] || git diff --name-only "$PREV_SHA" "$NEW_SHA" | grep -q '^opencharts/'; then
  echo "[deploy] Rebuilding OpenCharts frontend..."
  printf 'VITE_ADAPTER=laxmi\n' > opencharts/.env.local
  (cd opencharts && npm ci --no-audit --no-fund && NODE_OPTIONS="--max-old-space-size=1536" npm run build)
fi

# Syntax & import smoke test before touching running daemon
/home/ubuntu/.local/bin/uv run python -c "import main, laxmi_strategy_engine, laxmi_opencharts_bridge, market_utils, instrument_utils"

if [[ "$SHOULD_GUARD" == "1" ]]; then
  echo "[deploy] GUARDED: Live positions are open during IST market hours (09:15-15:30)."
  echo "[deploy] Code & dependencies staged at $NEW_SHA. Re-run with FORCE_RESTART=1 or include [force-restart] in commit message to restart immediately."
  exit 0
fi

echo "[deploy] Restarting laxmi.service..."
sudo systemctl daemon-reload
sudo systemctl restart laxmi

# Verify health endpoint with rollback safety
OK=0
for i in $(seq 1 15); do
  if curl -fsS "http://127.0.0.1:${LAXMI_OPENCHARTS_PORT:-8787}/api/healthz" >/dev/null 2>&1; then
    OK=1
    break
  fi
  sleep 1
done

if [[ "$OK" != "1" ]]; then
  echo "[deploy] ERROR: Health check failed after restart! Rolling back to $PREV_SHA..."
  git reset --hard "$PREV_SHA"
  /home/ubuntu/.local/bin/uv sync --frozen
  sudo systemctl restart laxmi
  exit 1
fi

curl -fsS -H "Authorization: Bearer ${LAXMI_API_TOKEN:-}" "http://127.0.0.1:${LAXMI_OPENCHARTS_PORT:-8787}/api/opencharts/health" | head -c 500
echo ""
echo "[deploy] Successfully deployed $NEW_SHA!"
