#!/usr/bin/env bash
# Run on the deployment host, using the same network and image as the current API.
set -euo pipefail
cd "$(dirname "$0")/.."
legacy_file="${STOCK_MARKET_TOKEN_HOST_FILE:-${XDG_CONFIG_HOME:-$HOME/.config}/stock-market/tushare-token}"
legacy_args=()
if [[ -f "$legacy_file" && -s "$legacy_file" ]]; then
  case "$(stat -Lc '%a' -- "$legacy_file")" in
    400|600)
      legacy_args=(--volume "$(realpath -- "$legacy_file"):/run/secrets/shared_tushare_token:ro"
                   --env STOCK_TUSHARE_TOKEN_FILE=/run/secrets/shared_tushare_token)
      ;;
    *) echo 'Ignoring legacy shared market credential file: expected mode 400 or 600.' >&2 ;;
  esac
fi
exec docker compose -p stock_prod --project-directory "$PWD" --env-file deploy/server.env \
  -f docker-compose.prod.yml -f deploy/shared-market.compose.yml \
  run --rm --no-deps -T "${legacy_args[@]}" shared-market-publisher "$@"
