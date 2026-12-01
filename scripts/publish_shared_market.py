"""Dedicated deployment operator command; never routed through account tasks or HTTP."""

from __future__ import annotations

import argparse
from contextlib import redirect_stdout, redirect_stderr
import json
import os


def main(argv=None):
    parser = argparse.ArgumentParser(description="Publish the latest shared market trading day.")
    parser.add_argument(
        "--check", action="store_true", help="Read-only local prerequisites; no provider calls."
    )
    parser.add_argument("--trade-date", help="Optional expected latest ready trading date (YYYY-MM-DD).")
    args = parser.parse_args(argv)
    from application.shared_market_publication import PublicationError, publish

    try:
        # Some vendor errors include the request URL or credentials. Only the sanitized
        # report from our boundary can be emitted by this administrative/scheduled job.
        with open(os.devnull, "w") as sink, redirect_stdout(sink), redirect_stderr(sink):
            result = publish(trade_date=args.trade_date, check=args.check)
    except Exception as exc:
        if isinstance(exc, PublicationError):
            safe = str(exc)
        else:
            from ranking_runtime.tushare_features import _request_error_category

            category = _request_error_category(exc)
            safe = type(exc).__name__ if category == "request_failed" else f"{type(exc).__name__}:{category}"
        print(json.dumps({"status": "failed", "reason": safe}, ensure_ascii=False))
        return 1
    print(json.dumps(result, ensure_ascii=False))
    if args.check and not all(
        result[key] for key in ("token_configured", "shared_root_writable", "model_ready")
    ):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
