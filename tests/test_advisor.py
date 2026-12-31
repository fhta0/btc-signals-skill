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


def mock_client(permissions="read_only", fail=None):
    data = {
        CONFIG:[{"perm":permissions}],
        BALANCE:[{"details":[{"ccy":"BTC","spotBal":"0.1"}]}],
        FUNDING:[{"ccy":"USDT","bal":"10"}],
        POSITIONS:[{"instType":"SWAP","instId":"BTC-USDT-SWAP","pos":"1","ccy":"USDT","upl":"-1","notionalUsd":"300"}],
        VALUATION:[{"totalBal":"1100","details":{"funding":"100","trading":"900","earn":"100"}}],
    }
    def reply(request):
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
