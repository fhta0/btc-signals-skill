"""SQLite history and private notification queue tested with synthetic fixtures."""
import json
import io
from contextlib import closing, redirect_stdout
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

    def test_duplicate_valuation_downgraded_and_chain_recovers(self):
        with self.create() as h:
            h.record(report(0,1000))
            cached=report(0.05,1000)
            cached["account"]["valuation"]["timestamp_ms"]=str(int(START.timestamp()*1000))
            self.assertTrue(h.record(cached))
            self.assertFalse(h.record(cached))
            self.assertFalse(h.series()[-1]["valid"])
            h.record(report(1,950))
            h.attest(stamp(START+timedelta(hours=1)),0)
            self.assertEqual(h.series()[-1]["nav"],"0.95")

    def test_invalid_attestation_does_not_poison_chain(self):
        with self.create() as h:
            h.record(report(0,1000));h.record(report(1,900))
            when=stamp(START+timedelta(hours=1))
            for flow in (900,901,"NaN"):
                with self.assertRaises(ValueError):h.attest(when,flow,at_end=True)
            self.assertTrue(h.attest(when,0))
            self.assertFalse(h.attest(when,0))
            with self.assertRaises(ValueError):h.attest(when,10,at_end=True)
            with self.assertRaises(ValueError):h.record(report(0.5,1000))
            self.assertEqual(h.series()[-1]["nav"],"0.9")

    def test_unknown_overrides_inner_gate(self):
        with self.create() as h:
            h.record(report(0,1000))
            self.assertEqual(h.risk(START)["risk"]["drawdown_gate"],"unknown_no_new_risk")
            self.assertIsNone(h.risk(START)["risk"]["cashflow_adjusted_drawdown_fraction"])
            h.record(report(1,1000));h.attest(stamp(START+timedelta(hours=1)),0)
            self.assertEqual(h.risk(START+timedelta(hours=4))["risk"]["drawdown_gate"],"unknown_no_new_risk")
            self.assertIsNone(h.risk(START+timedelta(hours=4))["risk"]["cashflow_adjusted_drawdown_fraction"])

    def test_daily_invalid_tail_and_recovery_alert(self):
        with self.create() as h:
            h.record(report(-1,1000));h.record(report(0,800))
            h.attest(stamp(START),0)
            self.assertTrue(queue_risk(h,START))
            h.record(report(1,1000));h.attest(stamp(START+timedelta(hours=1)),0)
            self.assertTrue(queue_risk(h,START+timedelta(hours=1)))
            h.record(report(2,0,valid=False))
            self.assertTrue(queue_risk(h,START+timedelta(hours=2)))
            self.assertFalse(queue_risk(h,START+timedelta(hours=2)))
            queue_daily(h,"2025-01-01","UTC",START+timedelta(days=2))
            body=drafts(h)[-1]["body"]
            self.assertIn("最近有效权益估值(USD)：1000",body)
            self.assertIn("有效快照次数：2",body)
            self.assertIn("观察次数：3",body)

    def test_import_excluded_exposure_fails_closed(self):
        with self.create() as h:
            h.record(report(0,1000))
            for hour,excluded in enumerate(({"OPTION":1},{"unexpected":1},["MARGIN"],None),1):
                raw=report(hour,1000)
                raw["account"]["derivatives"]["excluded_position_types"]=excluded
                h.record(raw)
                row=h.series()[-1]
                self.assertFalse(row["valid"])
                self.assertFalse(row["account"]["derivatives"]["complete"])
                self.assertEqual(h.risk(START+timedelta(hours=hour))["level"],"unknown")
            self.assertEqual(h.series()[1]["account"]["derivatives"]["excluded_position_types"],{"OPTION":1})

    def test_risk_breach_recovery_second_breach(self):
        with self.create() as h:
            h.record(report(0,1000))
            for hour,equity in ((1,800),(2,1000),(3,800)):
                h.record(report(hour,equity))
                when=START+timedelta(hours=hour)
                h.attest(stamp(when),0)
                self.assertTrue(queue_risk(h,when))
                self.assertFalse(queue_risk(h,when))
            rows=drafts(h)
            self.assertEqual(len(rows),3)
            self.assertEqual(len({r["event_key"] for r in rows}),3)
            for r,level in zip(rows,("breach","within_band","breach")):
                self.assertIn("风险等级："+level,r["body"])

    def test_daily_shanghai_boundary_and_values(self):
        with self.create() as h:
            # Shanghai Jan 1 is Dec 31 16:00 UTC through Jan 1 16:00 UTC.
            for hour,equity in ((-9,1000),(-8,1100),(15,900),(16,2000)):
                h.record(report(hour,equity))
                if hour!=-9:h.attest(stamp(START+timedelta(hours=hour)),0)
            self.assertTrue(queue_daily(h,"2025-01-01","Asia/Shanghai",START+timedelta(days=2)))
            body=drafts(h)[-1]["body"]
            self.assertIn("观察次数：2",body)
            self.assertIn("最近有效权益估值(USD)：900",body)
            self.assertIn("观测点之间经核实现金流调整收益比例：-0.1",body)
            self.assertIn("自可验证历史起点最大观测回撤：0.181818",body)

    def test_failed_database_initialization_cleans_new_file(self):
        with patch("advisor.history.SCHEMA","INVALID SQL"):
            with self.assertRaises(sqlite3.Error):self.create()
        self.assertFalse(self.path.exists())
        with self.create() as h:
            self.assertEqual(h.series(),[])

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
        result=json.loads(output.read_text(encoding="utf-8"))
        self.assertEqual(result["records"][0]["kind"],"risk")

    def test_cli_attest_daily_export_and_no_overwrite(self):
        with self.create() as h:
            h.record(report(0,1000));h.record(report(1,950))
        prefix=["--db",str(self.path),"--scope","fixture"]
        dest=self.root/"history.json"
        with redirect_stdout(io.StringIO()):
            self.assertEqual(main(prefix+["attest","--observed-at",stamp(START+timedelta(hours=1)),"--verified-net-flow-usd","0"]),0)
            self.assertEqual(main(prefix+["queue","--daily-date","2025-01-01"]),0)
            self.assertEqual(main(prefix+["export","--kind","history","--output",str(dest)]),0)
            self.assertEqual(main(prefix+["export","--kind","history","--output",str(dest)]),2)
        self.assertEqual(json.loads(dest.read_text(encoding="utf-8"))["records"][-1]["nav"],"0.95")
        with patch.dict(os.environ,{"CI":"true"},clear=True):
            self.assertEqual(main(prefix+["queue","--risk"]),2)

    def test_unrelated_database_not_modified(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("CREATE TABLE unrelated (id INTEGER)")
        with self.assertRaises(sqlite3.OperationalError):History(self.path,"fixture","simulated",self.repo)
        with closing(sqlite3.connect(self.path)) as db, db:
            self.assertEqual(db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall(),[("unrelated",)])


if __name__=="__main__":
    unittest.main()
