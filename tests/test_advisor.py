"""Offline tests for V2.0 read-only account, market and risk layers."""
import base64
import hmac
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import httpx
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from advisor import account
from advisor.client import Client, OKXError, CONFIG, BALANCE, FUNDING, POSITIONS, VALUATION
from advisor.config import Config
from advisor.market import analyze
from advisor.risk import review
from advisor.snapshot import collect
from advisor_review import check_private_output, demo_snapshot, main, private_write
from datasource.okx_source import OKXSource


def mock_client(permissions="read_only", fail=None, calls=None):
    data = {
        CONFIG:[{"perm":permissions}],
        BALANCE:[{"details":[{"ccy":"BTC","spotBal":"0.1"}]}],
        FUNDING:[{"ccy":"USDT","bal":"10"}],
        POSITIONS:[{"instType":"SWAP","instId":"BTC-USDT-SWAP","pos":"1","ccy":"USDT","upl":"-1","notionalUsd":"300"}],
        VALUATION:[{"totalBal":"1100","details":{"funding":"100","trading":"900","earn":"100"}}],
    }
    def reply(request):
        if calls is not None: calls.append(request.url.path)
        assert request.method == "GET"
        assert request.url.host == "www.okx.com"
        if request.url.path.endswith("/time"):
            assert "OK-ACCESS-KEY" not in request.headers
            return httpx.Response(500)
        assert request.headers["OK-ACCESS-KEY"] == "test-only"
        pre = request.headers["OK-ACCESS-TIMESTAMP"]+"GET"+request.url.raw_path.decode()
        expected = base64.b64encode(hmac.digest(b"fixture", pre.encode(), "sha256")).decode()
        assert request.headers["OK-ACCESS-SIGN"] == expected
        if request.url.path == fail:
            return httpx.Response(500)
        return httpx.Response(200,json={"code":"0","data":data[request.url.path]})
    return Client(Config("test-only","fixture","fixture-pass","www.okx.com"),httpx.MockTransport(reply))


class AdvisorTests(unittest.TestCase):
    def test_snapshot_no_double_count(self):
        with mock_client() as c:
            snap=collect(c)
        self.assertTrue(snap["complete"])
        self.assertEqual(snap["valuation"]["requested_scope_total"], "1000")
        self.assertEqual(snap["valuation"]["all_accounts_total"], "1100")
        self.assertEqual(snap["derivatives"]["pnl_by_margin_currency"], {"USDT":"-1"})
        self.assertEqual(review(snap,"0.9","1")["gross_contract_notional_over_scope_equity"], "0.3")

    def test_wrong_permissions(self):
        for perm in ("read_only,trade", "read_only,withdraw", ""):
            with mock_client(perm) as c:
                with self.assertRaises(OKXError):
                    collect(c)

    def test_write_allowlist(self):
        with mock_client() as c:
            for endpoint in ("/api/v5/trade/order","/api/v5/trade/cancel-order",
                             "/api/v5/asset/transfer","/api/v5/asset/withdrawal"):
                with self.assertRaises(OKXError):
                    c._get(endpoint)

    def test_partial_snapshot_no_risk(self):
        with mock_client(fail=POSITIONS) as c:
            snap=collect(c)
        self.assertFalse(snap["complete"])
        self.assertEqual(review(snap,"0.95","1")["drawdown_gate"],"unknown_no_new_risk")

    def test_risk_thresholds(self):
        snap=demo_snapshot()
        for nav,expected in [("0.95","within_drawdown_band_other_checks_required"),
                             ("0.90","warning_no_risk_increase"),("0.85","critical_no_new_risk"),
                             ("0.80","breach_no_new_risk"),(None,"unknown_no_new_risk")]:
            self.assertEqual(review(snap,nav,"1")["drawdown_gate"],expected)

    def test_mixed_pnl(self):
        rows=[{"instType":"SWAP","pos":"1","ccy":"USDT","upl":"6"},
              {"instType":"FUTURES","pos":"1","ccy":"BTC","upl":"0.1"}]
        self.assertEqual(account.pnl(rows)["pnl_by_margin_currency"],{"BTC":"0.1","USDT":"6"})

    def test_capture_permission_checked_once_and_rechecked(self):
        calls=[]
        with mock_client(calls=calls) as c:
            collect(c);collect(c)
            self.assertEqual(calls.count(CONFIG),2)
            self.assertEqual(calls.count("/api/v5/public/time"),2)
            c.balances()
            self.assertEqual(calls.count(CONFIG),3)

    def test_config_validation_and_redaction(self):
        for host in ("evil.invalid","www.okx.com/evil"):
            with self.assertRaises(ValueError):Config("key","secret","pass",host)
        with self.assertRaises(ValueError):Config("key\r\nX: test","secret","pass","www.okx.com")
        config=Config("fixture-key","fixture-secret","fixture-pass","www.okx.com")
        self.assertNotIn("fixture",repr(config))
        with patch.dict(os.environ,{},clear=True):
            with self.assertRaises(ValueError):Config.from_env()
        with patch.dict(os.environ,{"OKX_API_KEY":"k","OKX_API_SECRET":"s","OKX_API_PASSPHRASE":"p","OKX_API_HOST":"www.okx.com","OKX_DEMO":"bad"},clear=True):
            with self.assertRaises(ValueError):Config.from_env()

    def test_time_sync_demo_header_and_sanitized_errors(self):
        calls=[]
        def handler(req):
            calls.append(req.url.path)
            if req.url.path.endswith("/time"):
                self.assertNotIn("OK-ACCESS-KEY",req.headers)
                return httpx.Response(200,json={"code":"0","data":[{"ts":"1700000000000"}]})
            self.assertEqual(req.headers["x-simulated-trading"],"1")
            self.assertTrue(req.headers["OK-ACCESS-TIMESTAMP"].startswith("2023-11-14"))
            if req.url.path==CONFIG:
                return httpx.Response(200,json={"code":"0","data":[{"perm":"read_only"}]})
            if req.url.path==BALANCE:
                return httpx.Response(302,headers={"Location":"https://evil.invalid"})
            return httpx.Response(200,json={"code":"50011","msg":"fixture-secret","data":[]})
        with Client(Config("k","s","p","www.okx.com",True),httpx.MockTransport(handler)) as c:
            with self.assertRaises(OKXError):c._get(BALANCE,{"ccy":"BTC"})
            with self.assertRaises(OKXError):c.balances()
            with self.assertRaises(OKXError) as err:c.funding()
            self.assertNotIn("fixture-secret",str(err.exception))
            self.assertIn("50011",str(err.exception))
        self.assertEqual(calls.count("/api/v5/public/time"),1)

    def test_unsupported_and_missing_exposure_fail_closed(self):
        for row in ({"instType":"OPTION","pos":"1"},{"instType":"MARGIN","pos":""},
                    {"instType":"SWAP","pos":"1","ccy":"USDT","upl":"0"},
                    {"instType":"SWAP","pos":"","ccy":"USDT","upl":"0","notionalUsd":"10"}):
            snap=demo_snapshot();snap["derivatives"]=account.pnl([row])
            self.assertFalse(snap["derivatives"]["complete"])
            self.assertEqual(review(snap,"1","1")["drawdown_gate"],"unknown_no_new_risk")
        self.assertTrue(account.pnl([{"instType":"OPTION","pos":"0"}])["complete"])
        with self.assertRaises(OKXError):account.spot([{"details":{}}])

    def test_bad_nav_inputs(self):
        for nav,peak in (("2","1"),("1","0"),("NaN","1"),("1","Inf")):
            self.assertEqual(review(demo_snapshot(),nav,peak)["drawdown_gate"],"unknown_no_new_risk")

    def test_market_bad_candles(self):
        for count,old,flat in ((30,False,False),(100,True,False),(100,False,True)):
            def fetch(symbol,interval,period):
                freq={"15m":"15min","1h":"1h","4h":"4h"}[interval]
                end=pd.Timestamp.now(tz="UTC").floor(freq)-pd.Timedelta(freq)
                if old:end-=pd.Timedelta(days=1)
                idx=pd.date_range(end=end,periods=count,freq=freq)
                close=[100 if flat else 100+i for i in range(count)]
                return pd.DataFrame({"Open":close,"High":close,"Low":close,"Close":close,"Volume":[1]*count},index=idx)
            with patch("advisor.market.OKXSource.fetch",side_effect=fetch):
                self.assertFalse(analyze("BTC-USDT","SPOT")["complete"])

    def test_account_cli_no_sensitive_stdout(self):
        with tempfile.TemporaryDirectory() as tmp:
            output=Path(tmp)/"mock-report.json"
            conf=Config("test-only","fixture","fixture-pass","www.okx.com")
            with patch.dict(os.environ,{},clear=True),patch("advisor_review.Config.from_env",return_value=conf),patch("advisor_review.Client",side_effect=lambda _:mock_client()),redirect_stdout(io.StringIO()) as out:
                self.assertEqual(main(["--account","--output",str(output)]),0)
            self.assertNotIn("1000",out.getvalue())
            self.assertNotIn("fixture",output.read_text(encoding="utf-8"))
        with self.assertRaises(SystemExit):
            main(["--market","--symbol","https://invalid"])

    def test_demo_no_network(self):
        with patch("advisor_review.Client",side_effect=AssertionError("network")), redirect_stdout(io.StringIO()) as out:
            self.assertEqual(main(["--demo"]),0)
        result=json.loads(out.getvalue())
        self.assertEqual(result["mode"],"synthetic_example")

    def test_private_data_output_protection(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp); repo=root/"repo"; repo.mkdir()
            with patch.dict(os.environ,{"GITHUB_ACTIONS":"true"},clear=True):
                with self.assertRaises(ValueError):
                    check_private_output(root/"report.json",repo)
            with patch.dict(os.environ,{},clear=True):
                with self.assertRaises(ValueError):
                    check_private_output(repo/"report.json",repo)
                output=check_private_output(root/"report.json",repo)
                private_write(output,{"synthetic":True})
                with self.assertRaises(FileExistsError):
                    private_write(output,{"synthetic":False})

    def test_confirmed_only(self):
        now=pd.Timestamp.now(tz="UTC").floor("1h")
        def candle(t,confirm,price):
            return [str(int(t.timestamp()*1000)),price,price,price,price,"1","1","1",confirm]
        rows=[candle(now,"0","300"),candle(now-pd.Timedelta(hours=1),"1","100"),
              candle(now-pd.Timedelta(days=2),"1","90")]
        with patch("datasource.okx_source._http_get_json",return_value={"code":"0","data":rows}):
            data=OKXSource(confirmed_only=True).fetch("BTC-USDT","1h","1d")
            self.assertEqual(data["Close"].tolist(),[100])
            original=OKXSource().fetch("BTC-USDT","1h","1d")
            self.assertEqual(original["Close"].tolist(),[100,300])

    def test_confirmed_candles_with_extra_column(self):
        now=pd.Timestamp.now(tz="UTC").floor("1h")
        ts=str(int((now-pd.Timedelta(hours=1)).timestamp()*1000))
        rows=[[ts,"100","100","100","100","1","1","1","1","extra"]]
        with patch("datasource.okx_source._http_get_json",return_value={"code":"0","data":rows}):
            data=OKXSource(confirmed_only=True).fetch("BTC-USDT","1h","1d")
        self.assertEqual(data["Close"].tolist(),[100])

    def test_multi_frame_adapter(self):
        def fetch(symbol,interval,period):
            freq={"15m":"15min","1h":"1h","4h":"4h"}[interval]
            idx=pd.date_range(end=pd.Timestamp.now(tz="UTC").floor(freq)-pd.Timedelta(freq),periods=100,freq=freq)
            close=[100+i*.1+(-1)**i for i in range(100)]
            return pd.DataFrame({"Open":close,"High":close,"Low":close,"Close":close,"Volume":[1]*100},index=idx)
        with patch("advisor.market.OKXSource.fetch",side_effect=fetch):
            result=analyze("BTC-USDT","SWAP")
        self.assertTrue(result["complete"])
        self.assertEqual(result["instrument"],"BTC-USDT-SWAP")
        self.assertEqual(set(result["frames"]),{"15m","1h","4h"})
        self.assertTrue(all(row["candle_confirmed"] for row in result["frames"].values()))


if __name__=="__main__":
    unittest.main()
