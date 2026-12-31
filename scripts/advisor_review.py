#!/usr/bin/env python3
"""Read-only portfolio and public market research CLI; never executes orders."""
import argparse
import json
import os
from pathlib import Path
import re
import sys

from advisor import account
from advisor.client import Client, OKXError
from advisor.config import Config
from advisor.risk import review
from advisor.snapshot import collect

REPO = Path(__file__).resolve().parent.parent


def demo_snapshot():
    return {
        "complete": True, "errors": {}, "simulated_example": True,
        "valuation": account.summary([{"totalBal":"10500","details":{"funding":"2000","trading":"8000","earn":"500"}}]),
        "spot": account.spot([{"details":[{"ccy":"BTC","spotBal":"0.1","eqUsd":"5500"}]}]),
        "funding": account.funding([{"ccy":"USDT","bal":"2000","availBal":"2000"}]),
        "derivatives": account.pnl([{"instType":"SWAP","instId":"BTC-USDT-SWAP","pos":"1","ccy":"USDT","upl":"-75","notionalUsd":"1500"}]),
    }


def check_private_output(output, repo=REPO):
    if os.environ.get("GITHUB_ACTIONS", "").lower() == "true" or os.environ.get("CI", "").lower() in {"true", "1"}:
        raise ValueError("Private account operation is disabled in CI. Use a trusted local session.")
    if output is None:
        raise ValueError("Private account mode requires --output to a new file outside the repository.")
    p = output.expanduser().resolve()
    if p.is_relative_to(repo.resolve()) or not p.parent.is_dir() or p.exists():
        raise ValueError("Output must be a new file in an existing private directory outside the repository.")
    return p


def private_write(path, payload):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as out:
        json.dump(payload, out, ensure_ascii=False, indent=2, allow_nan=False)
        out.write("\n")


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--demo", action="store_true", help="Offline synthetic example; no network or credentials")
    mode.add_argument("--account", action="store_true", help="Explicit trusted local read-only private account snapshot")
    mode.add_argument("--market", action="store_true", help="Public market signals only, no account access")
    p.add_argument("--symbol", default="BTC-USDT")
    p.add_argument("--market-type", choices=["SPOT","SWAP"], default="SPOT")
    p.add_argument("--output", type=Path, help="New private JSON file outside repository (required for --account)")
    p.add_argument("--nav", help="Verified current external-cashflow-adjusted NAV (not raw equity)")
    p.add_argument("--peak", help="Verified peak of the same NAV series")
    args = p.parse_args(argv)
    try:
        if args.demo:
            snap = demo_snapshot()
            result = {"mode":"synthetic_example", "account":snap,
                      "risk":review(snap, "0.92", "1"), "note":"Illustration only, no investment recommendation."}
            print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
            return 0
        if args.market:
            if not re.fullmatch(r"[A-Z0-9]+-USDT", args.symbol):
                p.error("Use a BASE-USDT instrument; not a URL.")
            from advisor.market import analyze
            result = analyze(args.symbol, args.market_type)
            print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
            return 0 if result["complete"] else 2
        path = check_private_output(args.output)
        # No .env loading, no API auth values in CLI or report.
        config = Config.from_env()
        with Client(config) as client:
            snap = collect(client)
        result = {"mode":"private_account", "account_environment":"simulated" if config.demo else "real",
                  "account":snap, "risk":review(snap, args.nav, args.peak),
                  "note":"Research only; no order sizing, market forecast, or automatic trading."}
        private_write(path, result)
        print("Private report written to requested local file; no account values printed.")
        return 0 if snap["complete"] else 2
    except (ValueError, OKXError, OSError):
        print("Advisor stopped: check local configuration, Read-only permissions, network, or output location. No secrets printed.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
