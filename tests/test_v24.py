"""Offline forward contract, receipt, privacy and failure regressions."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
import sqlite3

import httpx
import pytest

from crypto_advisor.contracts import Kind, Market, timestamp, utc
from crypto_advisor.forward import ForwardJournal, ForwardPlan, _hash
from crypto_advisor.forward_market import PublicReader, _candles
from crypto_advisor.forward_demo import fixture_reader, forward_demo
from crypto_advisor.forward_account import capture_account, _project

START=datetime(2026,1,1,12,tzinfo=timezone.utc)
H=timedelta(hours=1)


def plan(market="SPOT",mode="fixture",hours=2):
    return ForwardPlan("BTC-USDT" if market=="SPOT" else "BTC-USDT-SWAP",market,
                       timestamp(START),timestamp(START+hours*H),"10","5",1 if market=="SWAP" else 0,mode)


def journal(tmp_path,p=None,hook=None):
    p=p or plan()
    clock=[START]
    calls=[]
    def handle(req):
        calls.append(req)
        assert req.method=="GET" and req.url.host=="www.okx.com"
        assert not any(k.lower().startswith("ok-access") for k in req.headers)
        return fixture_reader(clock,req) if hook is None else hook(clock,req)
    transport=httpx.MockTransport(handle)
    path=tmp_path/"forward.sqlite3"
    h=ForwardJournal(path,p,create=True,fixture_clock=lambda:clock[0],fixture_transport=transport)
    return h,clock,calls,transport


def complete(h,clock):
    h.run_hour()
    for slot in h.plan.bar_slots():
        clock[0]=utc(slot)+H
        h.collect_outcome(slot)
    return h.report()


def test_forward_demo_and_private_import_isolation():
    d=forward_demo()
    assert d["status"]=="complete_hypothetical" and d["origin"]=="fixture"
    assert not d["actual_model_comparison"] and not d["externally_attested"]
    assert d["external_model_calls"]==d["real_orders"]==0


@pytest.mark.parametrize("market,expected", [("SPOT",4),("SWAP",6)])
def test_exact_allowlist_and_fixture_origin(tmp_path,market,expected):
    h,clock,calls,_=journal(tmp_path,plan(market))
    r=h.run_hour()
    assert len(calls)==expected and r["origin"]=="fixture"
    assert set(r["stances"])=={"rules","single","team"}
    assert r["stances"]["single"]==r["stances"]["team"]=="abstain"
    for req in calls:
        assert req.url.path in ("/api/v5/market/candles","/api/v5/public/funding-rate",
                               "/api/v5/public/open-interest","/api/v5/market/ticker")
        assert req.url.params["instId"]==h.plan.instrument
    assert h.report()["capture_count"]==1


def test_spot_reopen_paired_bar_outcome_and_costs(tmp_path):
    h,clock,calls,transport=journal(tmp_path)
    r=complete(h,clock)
    assert r["status"]=="complete_hypothetical"
    assert set(r["performance"])=={"rules","benchmarks"}
    assert r["performance"]["benchmarks"]["buy_hold"]["fee_cost"]!="0"
    assert r["performance"]["benchmarks"]["buy_hold"]["slippage_cost"]!="0"
    assert r["performance"]["rules"]["hourly_return_count"]==1
    reopened=ForwardJournal(h.path,h.plan,fixture_clock=lambda:clock[0],fixture_transport=transport)
    assert reopened.report()==r
    with pytest.raises(ValueError):
        reopened.collect_outcome(h.plan.bar_slots()[0])


def test_swap_does_not_infer_funding_or_evaluate(tmp_path):
    h,clock,_,_=journal(tmp_path,plan("SWAP"))
    r=complete(h,clock)
    assert r["status"]=="funding_outcomes_not_implemented" and r["performance"] is None


def test_public_and_private_default_disabled(tmp_path,monkeypatch):
    path=tmp_path/"forward.sqlite3"
    with pytest.raises(ValueError):
        ForwardJournal(path,plan(mode="public"),create=True)
    with pytest.raises(ValueError):
        ForwardJournal(path,plan(mode="public"),create=True,allow_public=True,
                       fixture_clock=lambda:START,fixture_transport=httpx.MockTransport(lambda r:None))
    assert not path.exists()
    from advisor.config import Config
    monkeypatch.setattr(Config,"from_env",lambda:pytest.fail("secret access without opt-in"))
    with pytest.raises(ValueError):
        capture_account()


def test_fixture_rejects_real_transport(tmp_path):
    with httpx.HTTPTransport() as transport:
        with pytest.raises(ValueError):
            ForwardJournal(tmp_path/"f.sqlite3",plan(),create=True,fixture_clock=lambda:START,fixture_transport=transport)


@pytest.mark.parametrize("offset", [timedelta(minutes=5),timedelta(minutes=5,microseconds=1),H])
def test_capture_missed_never_backfills(tmp_path,offset):
    h,clock,calls,_=journal(tmp_path)
    clock[0]+=offset
    with pytest.raises(ValueError):
        h.run_hour()
    assert calls==[] and h.report()["capture_count"]==0


def test_duplicate_capture_preflight_and_rollback(tmp_path):
    h,clock,calls,t=journal(tmp_path)
    clock[0]+=timedelta(seconds=1)
    h.run_hour()
    n=len(calls)
    with pytest.raises(ValueError):
        h.run_hour()
    assert len(calls)==n
    clock[0]-=timedelta(microseconds=1)
    with pytest.raises(ValueError):
        h.report()
    with pytest.raises(ValueError):
        ForwardJournal(h.path,h.plan,fixture_clock=lambda:clock[0],fixture_transport=t)


def test_late_network_response_refuses_to_freeze(tmp_path):
    def hook(clock,req):
        clock[0]+=timedelta(minutes=2)
        return fixture_reader(clock,req)
    h,clock,_,_=journal(tmp_path,hook=hook)
    with pytest.raises(ValueError):
        h.run_hour()
    assert h.report()["capture_count"]==0


def test_outcome_only_after_close_and_exact_utc_slot(tmp_path):
    h,clock,calls,_=journal(tmp_path)
    h.run_hour()
    n=len(calls)
    clock[0]=START+2*H-timedelta(microseconds=1)
    with pytest.raises(ValueError):
        h.collect_outcome(START+H)
    with pytest.raises(ValueError):
        h.collect_outcome(START+H+timedelta(seconds=1))
    assert len(calls)==n
    clock[0]+=timedelta(microseconds=1)
    h.collect_outcome(START+H)
    assert h.report()["bar_count"]==1


@pytest.mark.parametrize("kind",["future","redirect","oversize","bad_json","gap","wrong_inst","encoding"])
def test_malformed_market_abstains(tmp_path,kind):
    def hook(clock,req):
        r=fixture_reader(clock,req)
        if req.url.path=="/api/v5/market/ticker":
            if kind=="redirect":
                return httpx.Response(302,headers={"Location":"https://example.com"})
            if kind=="oversize":
                return httpx.Response(200,content=b"x"*256001)
            if kind=="bad_json":
                return httpx.Response(200,content=b"not json")
            if kind=="encoding":
                return httpx.Response(200,headers={"Content-Encoding":"gzip"},content=b"secret")
            data=r.json()
            if kind=="future":
                data["data"][0]["ts"]=str(int(clock[0].timestamp()*1000)+1)
            elif kind=="wrong_inst":
                data["data"][0]["instId"]="ETH-USDT"
            return httpx.Response(200,json=data)
        if kind=="gap" and req.url.path=="/api/v5/market/candles":
            data=r.json()
            del data["data"][5]
            return httpx.Response(200,json=data)
        return r
    h,_,calls,_=journal(tmp_path,hook=hook)
    assert h.run_hour()["stances"]==dict.fromkeys(("rules","single","team"),"abstain")
    assert all(r.url.host=="www.okx.com" for r in calls)


@pytest.mark.parametrize("bad",["duplicate","future","ohlc","confirm","unaligned"])
def test_candle_validation(bad):
    data=fixture_reader([START],httpx.Request("GET","https://www.okx.com/api/v5/market/candles",
                        params={"bar":"1H","instId":"BTC-USDT"})).json()
    row=data["data"][0]
    if bad=="duplicate":
        data["data"][1]=row[:]
    if bad=="future":
        row[0]=str(int(START.timestamp()*1000))
    if bad=="ohlc":
        row[2]="1"
    if bad=="confirm":
        row[8]="yes"
    if bad=="unaligned":
        row[0]=str(int(row[0])+1)
    with pytest.raises(ValueError):
        _candles(data,Kind.CANDLE_1H,START)


def test_invalid_funding_schedule_abstains(tmp_path):
    def hook(clock,req):
        r=fixture_reader(clock,req)
        if req.url.path=="/api/v5/public/funding-rate":
            v=r.json()
            v["data"][0]["nextFundingTime"]=str(int((clock[0]+3*H).timestamp()*1000))
            return httpx.Response(200,json=v)
        return r
    h,_,_,_=journal(tmp_path,plan("SWAP"),hook)
    assert h.run_hour()["stances"]["rules"]=="abstain"


def test_journal_rehashed_freeze_tampering_rejected(tmp_path):
    h,_,_,_=journal(tmp_path)
    h.run_hour()
    with sqlite3.connect(h.path) as db:
        rows=db.execute("SELECT seq,kind,slot,at,payload,digest FROM events ORDER BY seq").fetchall()
        seq,kind,slot,at,payload,_=rows[1]
        d=json.loads(payload)
        d["stances"]["team"]="long"
        from crypto_advisor.contracts import canonical
        data=canonical(d)
        db.execute("UPDATE events SET payload=?,digest=? WHERE seq=?",
                   (data,_hash(seq,kind,slot,at,data,rows[0][-1]),seq))
    with pytest.raises(ValueError):
        h.report()


def test_no_overwrite_unknown_db_and_private_path(tmp_path):
    h,clock,_,transport=journal(tmp_path)
    with pytest.raises(FileExistsError):
        ForwardJournal(h.path,h.plan,create=True,fixture_clock=lambda:clock[0],fixture_transport=transport)
    other=tmp_path/"invalid.sqlite3"
    with sqlite3.connect(other) as db:
        db.execute("CREATE TABLE evil(a)")
    with pytest.raises(ValueError):
        ForwardJournal(other,h.plan,fixture_clock=lambda:clock[0],fixture_transport=transport)
    with pytest.raises(ValueError):
        ForwardJournal("relative.sqlite3",h.plan,create=True,fixture_clock=lambda:clock[0],fixture_transport=transport)


def test_missing_decision_never_estimated(tmp_path):
    h,clock,_,_=journal(tmp_path)
    for slot in h.plan.bar_slots():
        clock[0]=utc(slot)+H
        h.collect_outcome(slot)
    assert h.report()["status"]=="incomplete" and h.report()["performance"] is None


def private_fixture():
    ms=str(int(START.timestamp()*1000))
    return {"complete":True,"errors":{},"uid":"FAKE_PRIVATE_MARKER",
            "valuation":{"funding_value":"20","trading_value":"100","all_accounts_total":"150","timestamp_ms":ms},
            "spot":{"assets":[{"ccy":"BTC","eq":"0.01","eqUsd":"100","spotBal":"0.01","uid":"FAKE_PRIVATE_MARKER"}]},
            "funding":{"assets":[{"ccy":"USDT","bal":"20","availBal":"20","frozenBal":"0"}]},
            "derivatives":{"complete":True,"excluded_position_types":{},"positions":[{"ccy":"USDT","instId":"BTC-USDT-SWAP","instType":"SWAP","posSide":"long",
                                        "pos":"1","notionalUsd":"100","upl":"-2","markPx":"100",
                                        "note":"FAKE_PRIVATE_MARKER"},
                                       {"ccy":"BTC","instId":"BTC-USD-SWAP","instType":"SWAP","posSide":"short",
                                        "pos":"1","notionalUsd":"10","upl":"0.1","markPx":"100"}]}}


def test_private_projection_no_ids_no_naive_sum():
    r=_project(private_fixture(),timestamp(START),timestamp(START),simulated=False)
    assert r["complete"] and r["valuation_usd"]["requested_scope_total"]=="120"
    assert r["unrealized_pnl_by_currency"]=={"USDT":"-2","BTC":"0.1"}
    assert "FAKE_PRIVATE_MARKER" not in json.dumps(r)
    assert not r["nav_reconciled"] and not r["risk_increase_authorized"]


def test_account_absence_not_zero_and_private_permission_failure(monkeypatch):
    data=private_fixture()
    data["funding"]["assets"][0]["bal"]=""
    data["derivatives"]["positions"][0]["upl"]="NaN"
    r=_project(data,timestamp(START),timestamp(START),simulated=False)
    assert not r["complete"] and r["funding_balances"][0]["bal"] is None
    assert "USDT" not in r["unrealized_pnl_by_currency"]
    from advisor.config import Config
    from advisor.client import Client
    monkeypatch.setattr(Config,"from_env",lambda:Config("fake-key","fake-secret","fake-pass","www.okx.com"))
    class Fail:
        def __init__(self,*a): pass
        def __enter__(self): raise RuntimeError("FAKE_PRIVATE_MARKER")
        def __exit__(self,*a): pass
    monkeypatch.setattr("advisor.client.Client",Fail)
    with pytest.raises(ValueError) as e:
        capture_account(allow_private=True)
    assert "FAKE_PRIVATE_MARKER" not in str(e.value)


@pytest.mark.parametrize("permissions",["read_only","read_only,trade","read_only,withdraw"])
def test_private_actual_client_protocol_mocked(monkeypatch, permissions):
    from advisor.config import Config
    from advisor.client import Client, CONFIG, BALANCE, FUNDING, POSITIONS, VALUATION
    calls=[]
    ms=str(int(START.timestamp()*1000))
    raw=private_fixture()
    responses={CONFIG:[{"perm":permissions}], BALANCE:[{"uTime":ms,"details":raw["spot"]["assets"]}],
               FUNDING:raw["funding"]["assets"], POSITIONS:raw["derivatives"]["positions"],
               VALUATION:[{"totalBal":"150","ts":ms,"details":{"funding":"20","trading":"100"}}]}
    def handler(req):
        calls.append(req.url.path)
        assert req.url.host=="www.okx.com" and req.method=="GET"
        if req.url.path.endswith("/time"):
            assert "OK-ACCESS-KEY" not in req.headers
            return httpx.Response(500)
        assert req.headers["OK-ACCESS-KEY"]=="fake-key"
        assert req.url.path in responses
        return httpx.Response(200,json={"code":"0","data":responses[req.url.path]})
    config=Config("fake-key","fake-secret","fake-pass","www.okx.com")
    monkeypatch.setattr(Config,"from_env",lambda:config)
    monkeypatch.setattr("advisor.client.Client",lambda conf:Client(conf,httpx.MockTransport(handler)))
    if permissions=="read_only":
        result=capture_account(allow_private=True)
        assert result["complete"] and result["valuation_usd"]["requested_scope_total"]=="120"
        assert "fake-key" not in json.dumps(result) and "FAKE_PRIVATE_MARKER" not in json.dumps(result)
        assert calls==["/api/v5/public/time",CONFIG,VALUATION,BALANCE,FUNDING,POSITIONS]
    else:
        with pytest.raises(ValueError):
            capture_account(allow_private=True)
        assert calls==["/api/v5/public/time",CONFIG]


def test_public_mode_create_without_network_and_plan_scope(tmp_path,monkeypatch):
    import crypto_advisor.forward as f
    # Only the module's trusted wall clock is patched; public API rejects caller injection.
    class Clock:
        @staticmethod
        def now(tz):
            return START
    monkeypatch.setattr(f,"datetime",Clock)
    monkeypatch.setattr(PublicReader,"read",lambda *_:pytest.fail("unexpected network"))
    p=plan(mode="public")
    h=ForwardJournal(tmp_path/"public.sqlite3",p,create=True,allow_public=True)
    assert h.report()["origin"]=="public" and h.report()["capture_count"]==0
    with pytest.raises(ValueError):
        ForwardJournal(h.path,replace(p,fee_bps="20"),allow_public=True)


def test_cross_response_future_ticker_cannot_become_valid(tmp_path):
    # Funding arrives first with +1ms beyond own receipt. Later queries advance
    # final cutoff; the funding evidence must still be unavailable.
    def hook(clock,req):
        r=fixture_reader(clock,req)
        if req.url.path=="/api/v5/public/funding-rate":
            data=r.json()
            data["data"][0]["ts"]=str(int(clock[0].timestamp()*1000)+1)
            return httpx.Response(200,json=data)
        if req.url.path=="/api/v5/public/open-interest":
            clock[0]+=timedelta(seconds=1)
        return r
    h,_,_,_=journal(tmp_path,plan("SWAP"),hook)
    assert h.run_hour()["stances"]["rules"]=="abstain"
    with sqlite3.connect(h.path) as db:
        v=json.loads(db.execute("SELECT payload FROM events WHERE kind='capture'").fetchone()[0])
    assert next(e for e in v["evidence"] if e["kind"]=="funding")["status"]=="unavailable"


def test_same_slot_concurrent_capture_only_one_commit(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    h,clock,_,transport=journal(tmp_path)
    other=ForwardJournal(h.path,h.plan,fixture_clock=lambda:clock[0],fixture_transport=transport)
    def run(j):
        try:
            j.run_hour()
            return True
        except ValueError:
            return False
    with ThreadPoolExecutor(max_workers=2) as pool:
        results=list(pool.map(run,[h,other]))
    assert sorted(results)==[False,True] and h.report()["capture_count"]==1


@pytest.mark.parametrize("bad",["","NaN",None,"1e99"])
def test_same_currency_missing_pnl_never_partial_sum(bad):
    from advisor.account import pnl
    data=private_fixture()
    rows=data["derivatives"]["positions"]
    rows.append({**rows[0],"instId":"ETH-USDT-SWAP","upl":bad})
    data["derivatives"]=pnl(rows)
    data["complete"]=data["derivatives"]["complete"]
    result=_project(data,timestamp(START),timestamp(START),simulated=False)
    assert not result["complete"] and not result["pnl_scope_complete"]
    assert result["unrealized_pnl_by_currency"]=={"BTC":"0.1"}
    assert result["pnl_incomplete_currencies"]==["USDT"]
    assert "position_fields" in result["missing_sections"]


@pytest.mark.parametrize("field,bad",[("instId","invalid"),("posSide","unknown"),("pos",""),("markPx","NaN"),("notionalUsd",None)])
def test_same_currency_invalid_position_poisoned(field,bad):
    data=private_fixture()
    rows=data["derivatives"]["positions"]
    rows.append({**rows[0],"instId":"ETH-USDT-SWAP",field:bad})
    result=_project(data,timestamp(START),timestamp(START),simulated=False)
    assert result["unrealized_pnl_by_currency"]=={"BTC":"0.1"}
    assert result["pnl_incomplete_currencies"]==["USDT"]
    assert not result["complete"]


@pytest.mark.parametrize("kind",["OPTION","MARGIN"])
def test_upstream_excluded_positions_invalidate_all_pnl(kind):
    from advisor.account import pnl
    data=private_fixture()
    rows=data["derivatives"]["positions"]
    rows.append({"instType":kind,"pos":"1","ccy":"USDT","upl":"3"})
    data["derivatives"]=pnl(rows)
    data["complete"]=False
    result=_project(data,timestamp(START),timestamp(START),simulated=False)
    assert not result["complete"] and not result["pnl_scope_complete"]
    assert result["unrealized_pnl_by_currency"]=={}
    assert {"excluded_position_types","derivatives_incomplete"}<=set(result["missing_sections"])
    assert len(result["positions"])==2


@pytest.mark.parametrize("kind",["unknown_currency","unexplained_incomplete","missing_exclusions","derivatives_error","malformed_complete"])
def test_unknown_scope_never_publishes_partial_pnl(kind):
    data=private_fixture()
    d=data["derivatives"]
    if kind=="unknown_currency":
        d["positions"].append({**d["positions"][0],"ccy":None})
    elif kind=="unexplained_incomplete":
        d["complete"]=False
    elif kind=="missing_exclusions":
        del d["excluded_position_types"]
    elif kind=="malformed_complete":
        d["complete"]=1
        d["positions"][0]["upl"]=""
    else:
        data["errors"]["derivatives"]="PRIVATE_MARKER"
    result=_project(data,timestamp(START),timestamp(START),simulated=False)
    assert not result["complete"] and not result["pnl_scope_complete"]
    assert result["unrealized_pnl_by_currency"]=={} and result["missing_sections"]
    assert "PRIVATE_MARKER" not in json.dumps(result)


@pytest.mark.parametrize("section",["valuation","spot","funding","derivatives","errors"])
def test_explicit_null_section_returns_diagnostic(section):
    data=private_fixture()
    data[section]=None
    result=_project(data,timestamp(START),timestamp(START),simulated=False)
    assert not result["complete"]
    assert (section if section!="errors" else "snapshot_errors") in result["missing_sections"]
    if section in ("derivatives","errors"):
        assert not result["pnl_scope_complete"] and result["unrealized_pnl_by_currency"]=={}


def test_valid_same_currency_aggregation_and_overflow():
    data=private_fixture()
    rows=data["derivatives"]["positions"]
    rows.append({**rows[0],"instId":"ETH-USDT-SWAP","upl":"3"})
    result=_project(data,timestamp(START),timestamp(START),simulated=False)
    assert result["complete"] and result["pnl_scope_complete"]
    assert result["unrealized_pnl_by_currency"]=={"USDT":"1","BTC":"0.1"}
    rows[0]["upl"]=rows[-1]["upl"]="9e30"
    result=_project(data,timestamp(START),timestamp(START),simulated=False)
    assert result["unrealized_pnl_by_currency"]=={"BTC":"0.1"}
    assert not result["pnl_scope_complete"] and "pnl_overflow" in result["missing_sections"]


@pytest.mark.parametrize("base,delta,expected",[("1e-12","1e-26",1),("2e-12","-1e-26",-1),
                                                 ("1e-12","1e-35",0),("999999999999","1",1)])
def test_macd_extreme_valid_prices_are_complete(base,delta,expected):
    from decimal import Decimal,localcontext
    from crypto_advisor.contracts import Origin,Status,envelope,numeric
    from crypto_advisor.forward_market import _indicators
    from crypto_advisor.shadow import price
    with localcontext() as ctx:
        ctx.prec=80
        prices=[Decimal(base)]*63+[Decimal(base)+Decimal(delta)]
        bars={START-(64-i)*H:(price(v),price(v)) for i,v in enumerate(prices)}
    observed,values=_indicators(bars,Kind.CANDLE_1H)
    assert observed==START
    macd=Decimal(values["macd_histogram"])
    assert (macd>0)-(macd<0)==expected
    assert numeric(values["macd_histogram"]) is not None
    assert numeric(values["rsi"]) is not None
    e=envelope(Kind.CANDLE_1H,"BTC-USDT",Market.SPOT,Origin.FIXTURE,START,observed,values,
               {"heuristic_not_probability"})
    assert e.status==Status.OK


@pytest.mark.parametrize("encoding",["utf-8","cp1252"])
def test_forward_cli_encodings_and_no_private_import(encoding):
    import io
    from contextlib import redirect_stdout
    from crypto_advisor.cli import main
    buf=io.BytesIO()
    stream=io.TextIOWrapper(buf,encoding=encoding,errors="strict")
    with redirect_stdout(stream):
        assert main(["--forward-demo"])==0
    stream.flush()
    result=json.loads(buf.getvalue().decode(encoding))
    assert result["status"]=="complete_hypothetical" and result["origin"]=="fixture"
    assert result["external_model_calls"]==result["real_orders"]==0


@pytest.mark.parametrize("other",["--demo","--market","--shadow-demo","--research-demo"])
def test_forward_cli_mutually_exclusive(other):
    from crypto_advisor.cli import main
    with pytest.raises(SystemExit) as err:
        main(["--forward-demo",other])
    assert err.value.code==2


@pytest.mark.parametrize("error",[ValueError("PRIVATE_TEST_PATH"),OSError("PRIVATE_TEST_PATH")])
def test_forward_cli_redacts_failure(monkeypatch,capsys,error):
    from crypto_advisor.cli import main
    def fail():
        raise error
    monkeypatch.setattr("crypto_advisor.forward_demo.forward_demo",fail)
    assert main(["--forward-demo"])==2
    output=capsys.readouterr()
    assert "PRIVATE_TEST_PATH" not in output.out+output.err
    assert "Traceback" not in output.out+output.err


def test_forward_cli_broken_pipe(monkeypatch,capsys):
    from crypto_advisor.cli import main
    import sys
    class Closed:
        encoding="utf-8"
        def write(self, _):
            raise BrokenPipeError()
        def flush(self):
            pass
    with monkeypatch.context() as patch:
        patch.setattr(sys,"stdout",Closed())
        assert main(["--forward-demo"])==2
    assert "Traceback" not in capsys.readouterr().err


def test_forward_cli_fresh_process_no_private_import():
    import subprocess,sys
    code="""from crypto_advisor.cli import main
import sys
assert main(['--forward-demo']) == 0
assert not any(x in sys.modules for x in ['advisor.client','advisor.market','crypto_advisor.forward_account'])
"""
    proc=subprocess.run([sys.executable,"-c",code],capture_output=True,check=True)
    assert json.loads(proc.stdout)["origin"]=="fixture"


@pytest.mark.parametrize("error",[OSError("synthetic"),KeyboardInterrupt()])
def test_create_failure_closes_handle_and_removes_file(tmp_path,monkeypatch,error):
    # Fail after the successful CREATE TABLE while the sqlite handle is open.
    # Verify it is actually closed, not just unlocked (Windows unlink requires it).
    import sqlite3
    observed=[]
    def fail(db,*args):
        observed.append(db)
        raise error
    monkeypatch.setattr(ForwardJournal,"_insert",staticmethod(fail))
    path=tmp_path/"interrupted.sqlite3"
    with pytest.raises(type(error)):
        ForwardJournal(path,plan(),create=True,fixture_clock=lambda:START,
                       fixture_transport=httpx.MockTransport(lambda r:pytest.fail("network")))
    assert len(observed)==1 and not path.exists()
    with pytest.raises(sqlite3.ProgrammingError):
        observed[0].execute("SELECT 1")


def test_create_one_microsecond_late_no_file(tmp_path):
    path=tmp_path/"late.sqlite3"
    with pytest.raises(ValueError,match="Plan must be frozen"):
        ForwardJournal(path,plan(),create=True,fixture_clock=lambda:START+timedelta(microseconds=1),
                       fixture_transport=httpx.MockTransport(lambda r:pytest.fail("network")))
    assert not path.exists()


@pytest.mark.parametrize("fault",["oversize","deadline"])
def test_chunked_stream_aborts_before_remaining_chunks(tmp_path,monkeypatch,fault):
    import types
    import crypto_advisor.forward_market as fm
    count=[]
    ticks=[0.]
    class Stream(httpx.SyncByteStream):
        def __iter__(self):
            for i in range(50):
                count.append(i)
                if fault=="deadline" and i==1:
                    ticks[0]=12.
                yield b"x"*8192
        def close(self):
            count.append("closed")
    monkeypatch.setattr(fm,"time",types.SimpleNamespace(monotonic=lambda:ticks[0]))
    def hook(clock,req):
        if req.url.path=="/api/v5/market/ticker":
            response=httpx.Response(200,stream=Stream())
            assert "Content-Length" not in response.headers
            return response
        return fixture_reader(clock,req)
    h,_,_,_=journal(tmp_path,hook=hook)
    assert h.run_hour()["stances"]==dict.fromkeys(("rules","single","team"),"abstain")
    assert count[-1]=="closed"
    assert len(count)==(33 if fault=="oversize" else 3)


def _rechain(h,mutate):
    from contextlib import closing
    from crypto_advisor.contracts import canonical
    with closing(sqlite3.connect(h.path)) as db,db:
        rows=db.execute("SELECT kind,slot,at,payload FROM events ORDER BY seq").fetchall()
        events=[(k,s,a,json.loads(d)) for k,s,a,d in rows]
        events=mutate(events)
        db.execute("DELETE FROM events")
        prev="0"*64
        for seq,(kind,slot,at,value) in enumerate(events,1):
            row=(seq,kind,slot,at,canonical(value))
            digest=_hash(*row,prev)
            db.execute("INSERT INTO events VALUES (?,?,?,?,?,?)",(*row,digest))
            prev=digest


def test_rehashed_bool_plan_rejected(tmp_path):
    h,_,_,_=journal(tmp_path,plan("SWAP"))
    def mutate(events):
        events[0][3]["plan"]["funding_hours"]=True
        return events
    _rechain(h,mutate)
    with pytest.raises(ValueError,match="Plan mismatch"):
        h.report()


@pytest.mark.parametrize("tamper",["early_receipt","outcome_first","outcome_first_backdated"])
def test_rehashed_causality_tamper_rejected(tmp_path,tamper):
    h,clock,_,_=journal(tmp_path)
    h.run_hour()
    clock[0]=START+2*H
    h.collect_outcome(START+H)
    def mutate(events):
        pl,cap,bar=events
        if tamper=="early_receipt":
            bar[3]["started_utc"]=timestamp(utc(bar[1])+H-timedelta(microseconds=1))
            return events
        if tamper=="outcome_first_backdated":
            # Making the re-ordered sequence monotone requires falsifying the
            # outcome's receipt before its close, also independently invalid.
            before=timestamp(START)
            bar=(bar[0],bar[1],before,{**bar[3],"started_utc":before,"received_utc":before})
        return [pl,bar,cap]
    _rechain(h,mutate)
    with pytest.raises(ValueError):
        h.report()


def test_old_forward_prerelease_version_rejected(tmp_path):
    h,_,_,_=journal(tmp_path)
    def mutate(events):
        k,_,at,d=events[0]
        d["version"]="2.4.0"
        return [(k,"2.4.0",at,d)]
    _rechain(h,mutate)
    with pytest.raises(ValueError,match="Plan mismatch"):
        h.report()
