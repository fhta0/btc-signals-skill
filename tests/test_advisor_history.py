"""SQLite history and private notification queue tested with synthetic fixtures."""
import json
import io
from contextlib import redirect_stdout
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime,timedelta,timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
from advisor.history import History,stamp
from advisor.notifications import queue_risk,queue_daily,drafts
from advisor_history import main


START=datetime(2025,1,1,0,0,tzinfo=timezone.utc)


def report(hour,equity,valid=True,env="simulated"):
    observed=START+timedelta(hours=hour)
    return {"mode":"private_account","account_environment":env,"account":{
        "collected_utc":stamp(observed),"complete":valid,"errors":{} if valid else {"valuation":"test"},
        "valuation":{"currency":"USD","timestamp_ms":str(int(observed.timestamp()*1000)),
                     "requested_scope_total":str(equity)},
        "spot":{"assets":[{"ccy":"BTC","spotBal":"0.01","unapproved_field":"discard-me"}]},
        "funding":{"assets":[]},"derivatives":{"complete":True,"positions":[]}}}


class HistoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        self.repo=self.root/"repo";self.repo.mkdir()
        self.path=self.root/"private.db"
        env=patch.dict(os.environ,{},clear=True)
        env.start();self.addCleanup(env.stop)

    def create(self):
        return History(self.path,"fixture","simulated",self.repo)

    def test_duplicate_and_conflict(self):
        with self.create() as h:
            self.assertTrue(h.record(report(0,1000)))
            self.assertFalse(h.record(report(0,1000)))
            with self.assertRaises(ValueError):h.record(report(0,2000))
            row=h.series()[0]
            self.assertNotIn("unapproved_field",row["account"]["spot"]["assets"][0])
            self.assertEqual(row["nav"],"1")

    def test_cashflow_and_drawdown(self):
        with self.create() as h:
            h.record(report(0,1000));h.record(report(1,1500));h.record(report(2,1200))
            self.assertIsNone(h.series()[-1]["nav"])
            with self.assertRaises(ValueError):h.attest(stamp(START+timedelta(hours=1)),500)
            h.attest(stamp(START+timedelta(hours=1)),500,at_end=True)
            h.attest(stamp(START+timedelta(hours=2)),0)
            rows=h.series()
            self.assertEqual(rows[1]["nav"],"1")
            self.assertEqual(rows[-1]["nav"],"0.8")
            self.assertEqual(rows[-1]["max_drawdown_observed"],"0.2")
            self.assertEqual(h.risk(START+timedelta(hours=2))["level"],"breach")

    def test_failed_observation_can_recover_verified_gap(self):
        with self.create() as h:
            h.record(report(0,1000));h.record(report(1,1000,valid=False));h.record(report(3,950))
            self.assertIsNone(h.series()[-1]["nav"])
            h.attest(stamp(START+timedelta(hours=3)),0)
            final=h.series()[-1]
            self.assertEqual(final["nav"],"0.95")
            self.assertTrue(final["gap_gt_2h"])

    def test_stale_and_unverified_risk(self):
        with self.create() as h:
            h.record(report(0,1000));h.record(report(1,1100))
            self.assertEqual(h.risk(START+timedelta(hours=1))["level"],"unknown")
            self.assertEqual(h.risk(START+timedelta(hours=4))["reason"],"stale_or_future_snapshot")

    def test_outbox_dedup_and_daily(self):
        with self.create() as h:
            h.record(report(0,1000));h.record(report(1,800))
            h.attest(stamp(START+timedelta(hours=1)),0)
            now=START+timedelta(hours=1)
            self.assertTrue(queue_risk(h,now))
            self.assertFalse(queue_risk(h,now))
            daynow=START+timedelta(days=2)
            self.assertTrue(queue_daily(h,"2025-01-01","Asia/Shanghai",daynow))
            self.assertFalse(queue_daily(h,"2025-01-01","Asia/Shanghai",daynow))
            out=drafts(h)
            self.assertEqual([r["kind"] for r in out],["risk","daily"])
            with self.assertRaises(ValueError):queue_daily(h,"2025-01-03","Asia/Shanghai",daynow)

    def test_environment_and_scope_guard(self):
        with self.create() as h:
            with self.assertRaises(ValueError): h.record(report(0,1000,env="real"))
        with self.assertRaises(ValueError):History(self.path,"different","simulated",self.repo)
        with patch.dict(os.environ,{"GITHUB_ACTIONS":"true"},clear=True):
            with self.assertRaises(ValueError):History(self.path,"fixture",repo=self.repo)
        with self.assertRaises(ValueError):History(self.repo/"private.db","fixture","simulated",self.repo)

    def test_cli_end_to_end_without_printing_private_data(self):
        source=self.root/"report.json"
        output=self.root/"outbox.json"
        source.write_text(json.dumps(report(0,123456789)),encoding="utf-8")
        prefix=["--db",str(self.path),"--scope","fixture"]
        with redirect_stdout(io.StringIO()) as stdout:
            self.assertEqual(main(prefix+["record","--snapshot",str(source)]),0)
            self.assertEqual(main(prefix+["queue","--risk"]),0)
            self.assertEqual(main(prefix+["export","--kind","outbox","--output",str(output)]),0)
        self.assertNotIn("123456789",stdout.getvalue())
        result=json.loads(output.read_text())
        self.assertEqual(result["records"][0]["kind"],"risk")

    def test_unrelated_database_not_modified(self):
        with sqlite3.connect(self.path) as db:
            db.execute("CREATE TABLE unrelated (id INTEGER)")
        with self.assertRaises(sqlite3.OperationalError):History(self.path,"fixture","simulated",self.repo)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall(),[("unrelated",)])


if __name__=="__main__":
    unittest.main()
