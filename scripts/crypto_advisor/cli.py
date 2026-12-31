"""Packaged public/fixture research entry point; private CLI remains source-only."""
import argparse
import json
import re

from advisor.demo import demo_snapshot
from advisor.risk import review


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--demo", action="store_true", help="Offline synthetic example")
    mode.add_argument("--market", action="store_true", help="Public market signals")
    p.add_argument("--symbol", default="BTC-USDT")
    p.add_argument("--market-type", choices=["SPOT", "SWAP"], default="SPOT")
    args = p.parse_args(argv)
    if args.demo:
        snap = demo_snapshot()
        result = {"mode": "synthetic_example", "account": snap,
                  "risk": review(snap, "0.92", "1"), "note": "Illustration only, no investment recommendation."}
        print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
        return 0
    if not re.fullmatch(r"[A-Z0-9]+-USDT", args.symbol):
        p.error("Use a BASE-USDT instrument; not a URL.")
    from advisor.market import analyze
    result = analyze(args.symbol, args.market_type)
    print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
    return 0 if result["complete"] else 2
