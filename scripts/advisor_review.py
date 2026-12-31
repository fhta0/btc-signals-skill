#!/usr/bin/env python3
"""Read-only portfolio and public market research CLI; never executes orders."""
import argparse
import json
import os
from pathlib import Path

from advisor.demo import demo_snapshot
from advisor.public_cli import add_public_arguments, dispatch_public, report_error
from advisor.client import Client, OKXError
from advisor.config import Config
from advisor.risk import review
from advisor.snapshot import collect

REPO = Path(__file__).resolve().parent.parent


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
    add_public_arguments(p, mode)
    mode.add_argument("--account", action="store_true", help="Explicit trusted local read-only private account snapshot")
    p.add_argument("--output", type=Path, help="New private JSON file outside repository (required for --account)")
    p.add_argument("--nav", help="Verified current external-cashflow-adjusted NAV (not raw equity)")
    p.add_argument("--peak", help="Verified peak of the same NAV series")
    args = p.parse_args(argv)
    try:
        if args.demo or args.market:
            return dispatch_public(args, p)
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
        return report_error()


if __name__ == "__main__":
    raise SystemExit(main())
