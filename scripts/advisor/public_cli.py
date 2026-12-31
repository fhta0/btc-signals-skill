"""Shared public-only CLI contract for the legacy and packaged entry points."""
import json
import os
import re
import sys

from .demo import demo_report
from .errors import OKXError


def add_public_arguments(parser, mode):
    mode.add_argument("--demo", action="store_true", help="Offline synthetic example; no network or credentials")
    mode.add_argument("--market", action="store_true", help="Public market signals only, no account access")
    parser.add_argument("--symbol", default="BTC-USDT")
    parser.add_argument("--market-type", choices=["SPOT", "SWAP"], default="SPOT")


def write_json(result):
    payload = json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False)
    # Preserve UTF-8 output; escape only when the target stream cannot encode it.
    encoding = getattr(sys.stdout, "encoding", None)
    if encoding:
        try:
            payload.encode(encoding, errors="strict")
        except UnicodeEncodeError:
            payload = json.dumps(result, ensure_ascii=True, indent=2, allow_nan=False)
    try:
        print(payload, flush=True)
    except OSError:
        # Avoid a second failed buffered flush during interpreter shutdown.
        # Only redirect the real process stdout, never an injected test/caller stream.
        if sys.stdout is sys.__stdout__:
            try:
                fd = os.open(os.devnull, os.O_WRONLY)
                try:
                    os.dup2(fd, sys.stdout.fileno())
                finally:
                    os.close(fd)
            except (OSError, ValueError):
                pass
        raise


def report_error():
    print("Advisor stopped: check local configuration, Read-only permissions, network, or output location. No secrets printed.",
          file=sys.stderr)
    return 2


def dispatch_public(args, parser):
    try:
        if args.demo:
            write_json(demo_report())
            return 0
        if not re.fullmatch(r"[A-Z0-9]+-USDT", args.symbol):
            parser.error("Use a BASE-USDT instrument; not a URL.")
        from .market import analyze
        result = analyze(args.symbol, args.market_type)
        write_json(result)
        return 0 if result["complete"] else 2
    except (ValueError, OSError, OKXError):
        return report_error()
