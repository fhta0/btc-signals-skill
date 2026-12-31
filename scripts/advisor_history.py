#!/usr/bin/env python3
"""Local private history and notification-draft CLI. No actual email delivery."""
import argparse
import json
import sqlite3
import sys
from pathlib import Path

from advisor.history import History, private_path, guard_local, normalize
from advisor.notifications import drafts, queue_daily, queue_risk
from advisor_review import check_private_output, private_write, REPO


def main(argv=None):
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--db",required=True,type=Path,help="Private SQLite file outside checkout")
    p.add_argument("--scope",required=True,help="Non-identifying alias for a single account scope")
    sub=p.add_subparsers(dest="command",required=True)
    record=sub.add_parser("record",help="Import local private snapshot")
    record.add_argument("--snapshot",required=True,type=Path)
    attest=sub.add_parser("attest",help="Record verified external net cash flows since previous observation")
    attest.add_argument("--observed-at",required=True)
    attest.add_argument("--verified-net-flow-usd",required=True)
    attest.add_argument("--at-end-boundary",action="store_true",help="Explicitly attest nonzero flow occurred at measured end boundary")
    queue=sub.add_parser("queue",help="Prepare private email drafts, never send")
    queue.add_argument("--risk",action="store_true")
    queue.add_argument("--daily-date")
    queue.add_argument("--timezone",default="Asia/Shanghai")
    export=sub.add_parser("export",help="Export private history or email drafts into a new file outside repository")
    export.add_argument("--kind",choices=["history","outbox"],default="outbox")
    export.add_argument("--output",required=True,type=Path)
    args=p.parse_args(argv)
    try:
        guard_local()
        if args.command=="record":
            path=private_path(args.snapshot,REPO,must_exist=True)
            with path.open(encoding="utf-8") as f:
                report=json.load(f)
            # Validate before creating a database; record revalidates under its own contract.
            normalize(report)
            with History(args.db,args.scope,report.get("account_environment"),repo=REPO) as h:
                h.record(report)
        else:
            with History(args.db,args.scope,repo=REPO) as h:
                if args.command=="attest":
                    h.attest(args.observed_at,args.verified_net_flow_usd,args.at_end_boundary)
                elif args.command=="queue":
                    if not (args.risk or args.daily_date):
                        raise ValueError("Choose risk or completed-day summary")
                    if args.risk:
                        queue_risk(h)
                    if args.daily_date:
                        queue_daily(h,args.daily_date,args.timezone)
                elif args.command=="export":
                    path=check_private_output(args.output)
                    payload={"environment":h.environment,"kind":args.kind,
                             "records":h.series() if args.kind=="history" else drafts(h)}
                    private_write(path,payload)
        print("Private history operation completed. No account values or email contents printed.")
        return 0
    except (ValueError,TypeError,KeyError,AttributeError,OSError,sqlite3.Error):
        print("Private history operation stopped: check local paths, report schema, scope, timestamps and verified flows.",file=sys.stderr)
        return 2


if __name__=="__main__":
    raise SystemExit(main())
