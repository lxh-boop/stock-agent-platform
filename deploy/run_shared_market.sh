#!/usr/bin/env bash
# Run on the deployment host, using the same network and image as the current API.
set -euo pipefail
cd "$(dirname "$0")/.."
export STOCK_MARKET_TOKEN_HOST_FILE="${STOCK_MARKET_TOKEN_HOST_FILE:-${XDG_CONFIG_HOME:-$HOME/.config}/stock-market/tushare-token}"
if [[ ! -f "$STOCK_MARKET_TOKEN_HOST_FILE" || ! -s "$STOCK_MARKET_TOKEN_HOST_FILE" ]]; then
  if [[ $# == 1 && "$1" == --check ]]; then
    # Inspect the other prerequisites before a provider credential is installed.
    STOCK_MARKET_TOKEN_HOST_FILE=/dev/null
  else
    echo 'Shared market provider credential is missing or empty.' >&2
    exit 2
  fi
elif [[ "$(stat -c '%a' "$STOCK_MARKET_TOKEN_HOST_FILE")" != 600 && "$(stat -c '%a' "$STOCK_MARKET_TOKEN_HOST_FILE")" != 400 ]]; then
  echo 'The administrator credential file must have mode 600 or 400.' >&2
  exit 2
fi
exec docker compose -p stock_prod --project-directory "$PWD" --env-file deploy/server.env \
  -f docker-compose.prod.yml -f deploy/shared-market.compose.yml \
  run --rm --no-deps -T shared-market-publisher "$@"
