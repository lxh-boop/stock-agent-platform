#!/usr/bin/env python3
"""Read-only deployment smoke checks, without tokens, trades or model calls."""
from __future__ import annotations
import argparse
import json
import sys
from urllib.request import urlopen


def check(base: str) -> dict:
    results = {}
    for name, suffix in (("frontend", "/healthz"), ("live", "/api/v1/health"), ("ready", "/api/v1/readiness")):
        try:
            with urlopen(base.rstrip("/") + suffix, timeout=10) as resp:
                if name == "frontend":
                    ok = resp.status == 200
                else:
                    payload = json.load(resp)
                    ok = resp.status == 200 and payload.get("success") is True
                    if name == "ready":
                        ok = ok and (payload.get("data") or {}).get("status") == "ready"
            results[name] = bool(ok)
        except Exception:
            results[name] = False
    return results


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:3000")
    args = parser.parse_args()
    results = check(args.base_url)
    print(json.dumps(results))
    return 0 if all(results.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
