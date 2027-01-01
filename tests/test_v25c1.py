"""Offline OKX wire contract, conservative flow proofs and private history."""
from contextlib import closing
from copy import deepcopy
import hashlib
import hmac
import json
from pathlib import Path
import sqlite3
import sys

import httpx
import pytest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
from advisor.config import Config
from crypto_advisor import account_readonly as a
from crypto_advisor import account_ledger as l
from crypto_advisor import scheduler as q
from crypto_advisor.contracts import canonical

START=1800000000//3600*3600
M=1000
H=3600
KEY=b"x"*32
CONF=Config("SYNTHETIC_KEY","SYNTHETIC_SECRET","SYNTHETIC_PASSPHRASE","www.okx.com")


def bill(source, ident, ts, typ, delta, balance, ccy="USD", **kwargs):
    r={"billId":str(ident),"ts":str(ts),"type":typ,"balChg":str(delta),"bal":str(balance),
       "ccy":ccy,"notes":"SENSITIVE_RAW_SENTINEL","clientId":"SENSITIVE_RAW_SENTINEL"}
    if source=="trading":
        r.update({"subType":"1","from":"","to":""})
    r.update(kwargs)
    return r


class Fixture:
    now=START*M
    uid="123456789012345678"
    perm="read_only"
    funding=100
    trading=900
    external=0
    def __init__(self):
        self.requests=[]
        self.funding_bills=[]
        self.trading_bills=[]
        self.positions=[{"instType":"SWAP","instId":"BTC-USDT-SWAP","posSide":"long","ccy":"USDT",
                         "pos":"1","notionalUsd":"200","upl":"-12.5","markPx":"100","posId":"SENSITIVE_RAW_SENTINEL"}]
        self.overrides={}
    def handle(self,request):
        from advisor.client import signature
        self.requests.append(request)
        assert request.method=="GET" and request.url.host=="www.okx.com"
        assert request.headers["OK-ACCESS-SIGN"]==signature(CONF.secret_key,request.headers["OK-ACCESS-TIMESTAMP"],request.url.raw_path.decode())
        path=request.url.path
        params=dict(request.url.params)
        if path in self.overrides:
            value=self.overrides[path]
            return value(request) if callable(value) else httpx.Response(200,json=value)
        if path==a.CONFIG:
            rows=[{"perm":self.perm,"uid":self.uid,"mainUid":"SENSITIVE_RAW_SENTINEL"}]
        elif path==a.VALUATION:
            assert params=={"ccy":"USD"}
            rows=[{"ts":str(self.now),"totalBal":str(self.funding+self.trading+self.external),
                   "details":{"funding":str(self.funding),"trading":str(self.trading),"earn":str(self.external),"classic":"0"}}]
        elif path==a.BALANCE:
            rows=[{"uTime":str(self.now),"totalEq":str(self.trading),
                   "details":[{"ccy":"USD","eqUsd":str(self.trading),"eq":str(self.trading),
                               "cashBal":str(self.trading),"spotBal":"", "uid":"SENSITIVE_RAW_SENTINEL"}]}]
        elif path==a.FUNDING:
            rows=[{"ccy":"USD","bal":str(self.funding),"availBal":str(self.funding),"frozenBal":"0"}] if self.funding else []
        elif path==a.POSITIONS:
            rows=self.positions
        elif path==a.FUNDING_BILLS:
            rows=[r for r in self.funding_bills if int(r["ts"])<int(params["after"])][:a.LIMIT]
        elif path==a.TRADING_BILLS:
            rows=[r for r in self.trading_bills if int(params["begin"])<=int(r["ts"])<=int(params["end"]) and
                  ("after" not in params or int(r["billId"])<int(params["after"]))][:a.LIMIT]
        else:
            pytest.fail("Unexpected path")
        return httpx.Response(200,json={"code":"0","data":rows})
    def adapter(self):
        return a.OKXReadOnly(config=CONF,transport=httpx.MockTransport(self.handle),clock=lambda:self.now)


@pytest.fixture
def state(tmp_path):
    directory=tmp_path/"private"
    directory.mkdir(mode=0o700)
    cfg=directory/q.CONFIG_NAME
    cfg.write_text("{}",encoding="utf-8")
    cfg.chmod(0o600)
    f=Fixture()
    return f,l.AccountLedger(directory,create=True,clock=lambda:f.now//M)


def test_default_gate_no_env_or_network(monkeypatch):
    from advisor.config import Config
    monkeypatch.delenv("OKX_ADVISOR_V25C_READONLY",raising=False)
    def fail(*args,**kwargs):
        pytest.fail("Credential read or network construction")
    monkeypatch.setattr(Config,"from_env",fail)
    monkeypatch.setattr(httpx,"HTTPTransport",fail)
    for kwargs in ({},{"allow_private":True},{"allow_private":1},{"config":CONF}):
        with pytest.raises(ValueError):
            a.OKXReadOnly(**kwargs)


@pytest.mark.parametrize("perm",["read_only,trade","withdraw","",None])
def test_permissions_before_private_queries(perm):
    f=Fixture()
    f.perm=perm
    with f.adapter() as adapter, pytest.raises(ValueError):
        adapter.capture(key=KEY)
    assert [r.url.path for r in f.requests]==[a.CONFIG]


def test_exact_method_scope_and_projection(state):
    f,store=state
    f.external=500
    with f.adapter() as adapter:
        # All requests must use fixed GET allowlist and authorization first.
        for endpoint in ("/api/v5/trade/order","/api/v5/asset/transfer","/api/v5/asset/withdrawal"):
            with pytest.raises(ValueError):
                adapter._get(endpoint)
        with pytest.raises(ValueError):
            adapter._get(a.POSITIONS)
        first=store.capture_hour(adapter)
        assert first["equity_usd"]=="1000" and first["nav"]=="1"
        assert first["gross_contract_notional_usd"]=="200"
        assert first["unrealized_pnl_by_currency"]=={"USDT":"-12.5"}
        assert store.capture_hour(adapter)==first
    assert len(f.requests)==5
    raw=store.path.read_bytes()
    for secret in (b"SYNTHETIC_KEY",b"SENSITIVE_RAW_SENTINEL",f.uid.encode()):
        assert secret not in raw
    assert "scope_tag" not in canonical(store.history())
    assert store.history()["records"][0]["snapshot"]["spot"][0]["spotBal"] is None


def test_deposit_withdraw_and_market_loss(state):
    f,store=state
    with f.adapter() as adapter:
        store.capture_hour(adapter)
        f.now+=H*M
        f.funding+=200
        f.funding_bills=[bill("funding",1,f.now,"1",200,300)]
        r=store.capture_hour(adapter)
        assert r["candidate_external_flow_usd"]=="200" and r["flow_verified"] and r["nav"]=="1"
        f.now+=H*M
        f.funding-=100
        f.trading-=120
        f.funding_bills.insert(0,bill("funding",2,f.now,"2",-100,200))
        # Trading P&L fixture reflected in a supported fill balance event.
        f.trading_bills=[bill("trading",11,f.now,"2",-120,780)]
        r=store.capture_hour(adapter)
        assert r["nav"]=="0.9" and r["drawdown_gate"]=="warning_no_risk_increase"
        assert r["candidate_external_flow_usd"]=="-100"
    reopened=l.AccountLedger(store.directory,clock=lambda:f.now//M)
    assert reopened.history()["total_records"]==3


@pytest.mark.parametrize("kind",["internal","unmatched","intrahour","usdt","unknown","missing_delta","subaccount"])
def test_flow_fail_closed(kind,state):
    f,store=state
    with f.adapter() as adapter:
        store.capture_hour(adapter)
        f.now+=H*M
        if kind in ("internal","unmatched"):
            f.funding-=10
            f.trading+=10
            f.funding_bills=[bill("funding",1,f.now,"131",-10,90)]
            if kind=="internal":
                f.trading_bills=[bill("trading",10,f.now,"1",10,910,subType="11",**{"from":"6","to":"18"})]
        else:
            f.funding+=10
            if kind!="missing_delta":
                f.funding_bills=[bill("funding",1,f.now-1000 if kind=="intrahour" else f.now,
                    "99" if kind=="unknown" else "21" if kind=="subaccount" else "1",10,110,
                    ccy="USDT" if kind=="usdt" else "USD")]
        r=store.capture_hour(adapter)
        if kind=="internal":
            assert r["nav"]=="1" and r["candidate_external_flow_usd"]=="0"
        else:
            assert r["nav"] is None and not r["flow_verified"]
            f.now+=H*M
            assert store.capture_hour(adapter)["nav_reason"]=="broken_history"


def test_pagination_distinct_cursors(monkeypatch):
    monkeypatch.setattr(a,"LIMIT",3)
    f=Fixture()
    lo=f.now-H*M
    for i in range(5):
        ts=f.now-i*1000
        f.funding_bills.append(bill("funding",100+i,ts,"1",1,10-i))
        f.trading_bills.append(bill("trading",200-i,ts,"2",1,10-i))
    with f.adapter() as adapter:
        c=adapter.capture(key=KEY,previous_ms=lo)
    assert c["pagination_complete"] and len(c["bills"])==10
    funding_queries=[dict(x.url.params) for x in f.requests if x.url.path==a.FUNDING_BILLS]
    trading_queries=[dict(x.url.params) for x in f.requests if x.url.path==a.TRADING_BILLS]
    assert funding_queries[1]["after"]==str(f.now-2000+1)
    assert trading_queries[1]["after"]=="198"
    assert all("begin" not in x for x in funding_queries)


@pytest.mark.parametrize("case",["tie","duplicate","order","cap","api_error","repeat","bad_timestamp"])
def test_pagination_incomplete_not_zero(monkeypatch,case,state):
    monkeypatch.setattr(a,"LIMIT",2)
    f,store=state
    with f.adapter() as adapter:
        store.capture_hour(adapter)
        f.now+=H*M
        f.funding_bills=[bill("funding",3,f.now,"1",1,103),bill("funding",2,f.now-1000,"1",1,102),
                         bill("funding",1,f.now-2000,"1",1,101)]
        if case=="tie":
            for r in f.funding_bills:r["ts"]=str(f.now)
        elif case=="duplicate":
            f.funding_bills[1]["billId"]="3"
        elif case=="order":
            f.funding_bills.reverse()
        elif case=="cap":
            monkeypatch.setattr(a,"MAX_PAGES",1)
        elif case=="api_error":
            f.overrides[a.FUNDING_BILLS]={"code":"50000","msg":"SENSITIVE_RAW_SENTINEL"}
        elif case=="repeat":
            f.overrides[a.FUNDING_BILLS]={"code":"0","data":f.funding_bills[:2]}
        else:
            f.funding_bills[0]["ts"]=str(f.now+1000)
            f.overrides[a.FUNDING_BILLS]={"code":"0","data":f.funding_bills[:1]}
        r=store.capture_hour(adapter)
        assert r["pagination_complete"] is False and r["candidate_external_flow_usd"] is None
        assert r["nav"] is None and not r["flow_verified"]


def test_scope_mismatch_and_readonly_archive(state):
    f,store=state
    with f.adapter() as adapter:
        store.capture_hour(adapter)
        before=store.path.read_bytes()
        f.now+=H*M
        f.uid="987654321"
        with pytest.raises(ValueError):
            store.capture_hour(adapter)
    # Failed commit rolls back clock and entries.
    assert store.path.read_bytes()==before
    assert store.history()["total_records"]==1
    if sys.platform!="win32":
        store.path.chmod(0o400)
        store.directory.chmod(0o500)
    try:
        reopened=l.AccountLedger(store.directory,clock=lambda:1)
        assert reopened.history()["total_records"]==1
        assert store.path.read_bytes()==before
    finally:
        if sys.platform!="win32":
            store.directory.chmod(0o700)
            store.path.chmod(0o600)


def test_rehashed_semantic_tamper_rejected(state):
    f,store=state
    with f.adapter() as adapter:
        store.capture_hour(adapter)
    with closing(sqlite3.connect(store.path)) as db:
        slot,raw,_=db.execute("SELECT * FROM account_history").fetchone()
        obj=json.loads(raw)
        obj["report"]["nav"]="999"
        raw=canonical(obj)
        digest=l._digest([l._ZERO,slot,raw])
        db.execute("UPDATE account_history SET payload=?,digest=?",(raw,digest))
        db.execute("UPDATE account_meta SET tail=?",(digest,))
        db.commit()
    with pytest.raises(ValueError):
        store.history()


def test_live_provenance_not_attested_even_with_mock_data():
    f=Fixture()
    with f.adapter() as adapter:
        data=adapter.capture(key=KEY)
    data["origin"]="okx"
    chain,report=l._derive(data,START,None,None)
    assert report["nav"] is None and report["nav_reason"]=="live_coverage_unattested"
    assert not report["risk_increase_authorized"]


@pytest.mark.parametrize("bad",["equity","stale","future","funding","position"])
def test_snapshot_reject_or_unknown(bad,state):
    f,store=state
    if bad=="equity":
        f.overrides[a.VALUATION]={"code":"0","data":[{"ts":str(f.now),"details":{"funding":"100","trading":"901"},"totalBal":"1001"}]}
    elif bad in ("stale","future"):
        f.overrides[a.VALUATION]={"code":"0","data":[{"ts":str(f.now+(-10000 if bad=="stale" else 10000)),"details":{"funding":"100","trading":"900"},"totalBal":"1000"}]}
    elif bad=="funding":
        f.overrides[a.FUNDING]={"code":"0","data":[{"ccy":"USD","bal":"100","availBal":"99","frozenBal":"0"}]}
    else:
        f.positions[0]["instType"]="OPTION"
    with f.adapter() as adapter:
        if bad=="equity":
            r=store.capture_hour(adapter)
            assert r["equity_usd"] is None and r["nav_reason"]=="equity_mismatch"
        else:
            with pytest.raises(ValueError):
                store.capture_hour(adapter)
            assert store.history()["total_records"]==0


@pytest.mark.parametrize("response",[httpx.Response(302,headers={"Location":"https://evil.invalid"}),
                                    httpx.Response(200,content=b'{"code":"0","code":"0","data":[]}'),
                                    httpx.Response(200,content=b"x"*(a.MAX_BODY+1))])
def test_transport_rejects_redirect_duplicate_and_bounds(response):
    f=Fixture()
    f.overrides[a.CONFIG]=lambda req:response
    with f.adapter() as adapter,pytest.raises(ValueError) as err:
        adapter.capture(key=KEY)
    assert str(err.value)==a._ERROR


def test_no_legacy_queue_actions(state):
    _,store=state
    for method in ("tick","claim","complete","run_once","status"):
        with pytest.raises(ValueError):
            getattr(store,method)()


def test_gap_and_nonpositive_do_not_reanchor(state):
    f,store=state
    with f.adapter() as adapter:
        store.capture_hour(adapter)
        f.now+=2*H*M
        assert store.capture_hour(adapter)["nav_reason"]=="missing_hour"
        f.now+=H*M
        assert store.capture_hour(adapter)["nav_reason"]=="broken_history"


def test_nonpositive_equity_first_hour(state):
    f,store=state
    f.funding=0
    f.trading=-10
    with f.adapter() as adapter:
        r=store.capture_hour(adapter)
        assert r["equity_usd"]=="-10" and r["nav_reason"]=="nonpositive_equity"
        assert r["gross_contract_notional_over_equity"] is None
        f.now+=H*M
        f.trading=100
        assert store.capture_hour(adapter)["nav_reason"]=="broken_history"


def test_window_and_rollback_no_request(state):
    f,store=state
    with f.adapter() as adapter:
        store.capture_hour(adapter)
        before=len(f.requests)
        f.now+=q.WINDOW*M
        with pytest.raises(ValueError):
            store.capture_hour(adapter)
        f.now=START*M-1000
        with pytest.raises(ValueError):
            store.capture_hour(adapter)
        assert len(f.requests)==before


def test_capacity_declines_before_account_request(state,monkeypatch):
    f,store=state
    with f.adapter() as adapter:
        store.capture_hour(adapter)
        f.now+=H*M
        before=len(f.requests)
        monkeypatch.setattr(l,"_LIMIT",1)
        with pytest.raises(ValueError):
            store.capture_hour(adapter)
        assert len(f.requests)==before


def test_atomic_failure_keeps_previous_state(state,monkeypatch):
    f,store=state
    with f.adapter() as adapter:
        store.capture_hour(adapter)
        before=store.path.read_bytes()
        f.now+=H*M
        actual=l._digest
        def fail(value):
            if value[1]==START+H:
                raise ValueError("synthetic")
            return actual(value)
        with monkeypatch.context() as m:
            m.setattr(l,"_digest",fail)
            with pytest.raises(ValueError):
                store.capture_hour(adapter)
        assert store.path.read_bytes()==before


def test_live_gate_both_factors_no_transport(monkeypatch):
    monkeypatch.setenv("OKX_ADVISOR_V25C_READONLY","1")
    def fail(*a,**kw):
        pytest.fail("Unexpected credential or network initialization")
    monkeypatch.setattr(Config,"from_env",fail)
    monkeypatch.setattr(httpx,"HTTPTransport",fail)
    with pytest.raises(ValueError):
        a.OKXReadOnly()
    with pytest.raises(ValueError):
        a.OKXReadOnly(allow_private=True,transport=httpx.MockTransport(Fixture().handle),config=CONF)


def test_concurrent_tail_change_no_overwrite(state,monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    f,store=state
    barrier=Barrier(2)
    actual=a.OKXReadOnly.capture
    def capture(self,**kw):
        result=actual(self,**kw)
        barrier.wait(timeout=10)
        return result
    monkeypatch.setattr(a.OKXReadOnly,"capture",capture)
    def work(_):
        instance=l.AccountLedger(store.directory,clock=lambda:f.now//M)
        with f.adapter() as adapter:
            try:
                return instance.capture_hour(adapter)["nav"]
            except ValueError:
                return "stale"
    with ThreadPoolExecutor(max_workers=2) as pool:
        result=list(pool.map(work,range(2)))
    assert sorted(result)==["1","stale"]
    assert store.history()["total_records"]==1


def test_funding_overlap_partial_tie_rejects(monkeypatch):
    monkeypatch.setattr(a,"LIMIT",3)
    f=Fixture()
    lo=f.now-H*M
    # First page truncates the boundary group. Second page shows all three
    # records at the boundary, therefore original page was incomplete.
    f.funding_bills=[bill("funding",10,f.now,"1",1,4)]
    for i in range(3):
        f.funding_bills.append(bill("funding",9-i,f.now-1000,"1",1,3-i))
    with f.adapter() as adapter:
        result=adapter.capture(key=KEY,previous_ms=lo)
    assert not result["pagination_complete"] and result["bills"]==[]


def test_duplicate_position_rejected(state):
    f,store=state
    f.positions.append(deepcopy(f.positions[0]))
    with f.adapter() as adapter,pytest.raises(ValueError):
        store.capture_hour(adapter)


def test_valuation_skew_invalidates_equity():
    f=Fixture()
    with f.adapter() as adapter:
        p=adapter.capture(key=KEY)["snapshot"]
    p["trading_ms"]-=5001
    assert a.equity(p) is None


def test_reentrant_capture_refused():
    f=Fixture()
    with f.adapter() as adapter:
        assert adapter._capture_lock.acquire()
        try:
            with pytest.raises(ValueError):
                adapter.capture(key=KEY)
        finally:
            adapter._capture_lock.release()
    assert not f.requests


@pytest.mark.parametrize("updated", ["", "stale", "future_small"])
def test_idle_or_clock_skew_snapshot_survives(state, updated):
    f,store=state
    ts={"":"", "stale":str(f.now-3*H*M), "future_small":str(f.now+2000)}[updated]
    f.overrides[a.BALANCE]={"code":"0","data":[{"uTime":ts,"totalEq":"900",
        "details":[{"ccy":"USD","cashBal":"900","eq":"900","eqUsd":"900"}]}]}
    with f.adapter() as adapter:
        report=store.capture_hour(adapter)
    assert report["equity_usd"] is None and report["nav_reason"]=="equity_mismatch"
    assert not report["risk_increase_authorized"]
    saved=store.history()["records"][0]["snapshot"]
    assert saved["trading_ms"]==(int(ts) if ts else None)


@pytest.mark.parametrize("offset",[-500,-5000,2000])
def test_valuation_cache_and_small_future_skew_saved_without_proof(state,offset):
    f,store=state
    f.overrides[a.VALUATION]={"code":"0","data":[{"ts":str(f.now+offset),
        "totalBal":"1000","details":{"funding":"100","trading":"900"}}]}
    with f.adapter() as adapter:
        report=store.capture_hour(adapter)
    assert report["nav_reason"]=="valuation_boundary_unverified"
    assert report["equity_usd"] is None and not report["pagination_complete"]
    assert store.history()["records"][0]["snapshot"]["valuation_ms"]==f.now+offset


def test_timestamp_limits_and_replay_agree():
    f=Fixture()
    with f.adapter() as adapter:
        capture=adapter.capture(key=KEY)
    for field,offset in (("trading_ms",2001),("valuation_ms",2001),("valuation_ms",-5001)):
        mutated=deepcopy(capture)
        mutated["snapshot"][field]=f.now+offset
        with pytest.raises(ValueError):
            l._derive(mutated,START,None,None)
    mutated=deepcopy(capture)
    mutated["sampled_ms"]=f.now+1
    with pytest.raises(ValueError):
        l._derive(mutated,START,None,None)


def test_current_hour_stale_trade_second_snapshot(state):
    f,store=state
    with f.adapter() as adapter:
        store.capture_hour(adapter)
        f.now+=H*M
        f.overrides[a.BALANCE]={"code":"0","data":[{"uTime":str(f.now-H*M),"totalEq":"900",
            "details":[{"ccy":"USD","cashBal":"900","eq":"900","eqUsd":"900"}]}]}
        report=store.capture_hour(adapter)
    assert report["pagination_complete"] and report["nav"] is None
    assert store.history()["total_records"]==2


def test_demo_refused_before_transport(monkeypatch):
    from dataclasses import replace
    monkeypatch.setenv("OKX_ADVISOR_V25C_READONLY","1")
    for k,v in (("OKX_API_KEY","DUMMY"),("OKX_API_SECRET","DUMMY"),("OKX_API_PASSPHRASE","DUMMY"),
                ("OKX_API_HOST","www.okx.com"),("OKX_DEMO","1")):
        monkeypatch.setenv(k,v)
    monkeypatch.setattr(httpx,"HTTPTransport",lambda **kw:pytest.fail("network construction"))
    with pytest.raises(ValueError,match=a._ERROR):
        a.OKXReadOnly(allow_private=True)
    f=Fixture()
    with pytest.raises(ValueError,match=a._ERROR):
        a.OKXReadOnly(config=replace(CONF,demo=True),transport=httpx.MockTransport(f.handle))
    assert not f.requests


@pytest.mark.parametrize("empty",[True,False])
def test_watermark_rollback_before_network_or_dedup(state,empty):
    f,store=state
    with f.adapter() as adapter:
        if not empty:
            store.capture_hour(adapter)
        # Simulate clock advancing at write-lock acquisition then rolling back;
        # for empty store this is the initialization watermark.
        with closing(sqlite3.connect(store.path)) as db:
            db.execute("UPDATE meta SET last_clock=? WHERE id=1",(START+2,))
            db.commit()
        f.now=(START+1)*M
        before=len(f.requests)
        raw=store.path.read_bytes()
        with pytest.raises(ValueError):
            store.capture_hour(adapter)
        assert len(f.requests)==before and store.path.read_bytes()==raw
        assert store.history()["total_records"]==(0 if empty else 1)


def test_funding_full_page_same_timestamp_no_progress(monkeypatch):
    monkeypatch.setattr(a,"LIMIT",2)
    f=Fixture()
    f.funding_bills=[bill("funding",3,f.now,"1",1,103),bill("funding",2,f.now,"1",1,102),
                     bill("funding",1,f.now-1000,"1",1,101)]
    with f.adapter() as adapter:
        result=adapter.capture(key=KEY,previous_ms=f.now-H*M)
    assert not result["pagination_complete"] and not result["bills"]
    assert sum(r.url.path==a.FUNDING_BILLS for r in f.requests)==2


@pytest.mark.parametrize("invalid_cursor",[False,True])
def test_trading_same_millisecond_numeric_cursor_and_replay(state,monkeypatch,invalid_cursor):
    monkeypatch.setattr(a,"LIMIT",1)
    f,store=state
    with f.adapter() as adapter:
        store.capture_hour(adapter)
        f.now+=H*M
        f.trading=903
        f.trading_bills=[bill("trading",1000,f.now,"2",2,903),bill("trading",999,f.now,"2",1,901)]
        if invalid_cursor:
            f.overrides[a.TRADING_BILLS]={"code":"0","data":f.trading_bills[:1]}
        report=store.capture_hour(adapter)
    assert report["pagination_complete"] is not invalid_cursor
    if invalid_cursor:
        assert report["nav"] is None
    else:
        assert report["nav"]=="1.003" and report["flow_verified"]
        with store._read() as (_,(salt,_,rows,_,_)):
            bills=rows[-1]["capture"]["bills"]
        assert [r["seq"] for r in bills]==[1,2]
        assert [r["balance"] for r in bills]==["901","903"]
        assert [r["id"] for r in bills]==[a.tag(salt,"trading:999"),a.tag(salt,"trading:1000")]
        bad=deepcopy(bills)
        bad[1]["seq"]=1
        with pytest.raises(ValueError):
            a.validate_bills(bad,f.now-H*M,f.now)


def test_unknown_transfer_scope_retains_pagination(state):
    f,store=state
    with f.adapter() as adapter:
        store.capture_hour(adapter)
        f.now+=H*M
        f.trading+=10
        f.trading_bills=[bill("trading",1,f.now,"1",10,910,subType="11",**{"from":"99","to":"18"})]
        report=store.capture_hour(adapter)
    assert report["pagination_complete"] and report["cashflow_reason"]=="unknown_transfer_scope"
    assert report["nav"] is None


def test_transfer_timestamp_offset_remains_unmatched(state):
    f,store=state
    with f.adapter() as adapter:
        store.capture_hour(adapter)
        f.now+=H*M
        f.funding-=10
        f.trading+=10
        f.funding_bills=[bill("funding",1,f.now-1,"131",-10,90)]
        f.trading_bills=[bill("trading",10,f.now,"1",10,910,subType="11",**{"from":"6","to":"18"})]
        report=store.capture_hour(adapter)
    assert report["pagination_complete"] and report["cashflow_reason"]=="unmatched_transfer"


def test_zero_balance_omission_after_withdrawal(state):
    f,store=state
    with f.adapter() as adapter:
        store.capture_hour(adapter)
        f.now+=H*M
        f.funding=0
        f.funding_bills=[bill("funding",1,f.now,"2",-100,0)]
        report=store.capture_hour(adapter)
    assert report["candidate_external_flow_usd"]=="-100" and report["nav"]=="1"
    assert store.history()["records"][-1]["snapshot"]["funding"]==[]


def test_funding_same_millisecond_still_ambiguous(state):
    f,store=state
    with f.adapter() as adapter:
        store.capture_hour(adapter)
        f.now+=H*M
        f.funding+=2
        f.funding_bills=[bill("funding",2,f.now,"1",1,102),bill("funding",1,f.now,"1",1,101)]
        report=store.capture_hour(adapter)
    assert report["pagination_complete"] and report["cashflow_reason"]=="ambiguous_bill_order"
    assert report["nav"] is None


@pytest.mark.parametrize("kind",["gzip","deadline"])
def test_response_encoding_and_midstream_deadline(monkeypatch,kind):
    f=Fixture()
    monotonic=[0]
    monkeypatch.setattr(a.time,"monotonic",lambda:monotonic[0])
    class Stream(httpx.SyncByteStream):
        def __iter__(self):
            yield b"x"*8192
            monotonic[0]=a.MAX_CAPTURE_MS/1000+1
            yield b"x"*8192
    if kind=="gzip":
        f.overrides[a.CONFIG]=lambda req:httpx.Response(200,headers={"Content-Encoding":"gzip"},stream=Stream())
    else:
        f.overrides[a.CONFIG]=lambda req:httpx.Response(200,stream=Stream())
    with f.adapter() as adapter,pytest.raises(ValueError,match=a._ERROR):
        adapter.capture(key=KEY)
    assert [r.url.path for r in f.requests]==[a.CONFIG]
    if kind=="deadline":
        assert monotonic[0]>a.MAX_CAPTURE_MS/1000


def test_missing_database_readonly_no_creation(tmp_path):
    private=tmp_path/"private"
    private.mkdir(mode=0o700)
    cfg=private/q.CONFIG_NAME
    cfg.write_text("{}",encoding="utf-8")
    cfg.chmod(0o600)
    with pytest.raises(ValueError):
        l.AccountLedger(private)
    assert sorted(p.name for p in private.iterdir())==[q.CONFIG_NAME]


def test_previous_draft_ledger_version_not_opened_or_overwritten(state):
    f,store=state
    with closing(sqlite3.connect(store.path)) as db:
        db.execute("UPDATE meta SET version='2.5c1.0' WHERE id=1")
        db.commit()
    before=store.path.read_bytes()
    with pytest.raises(ValueError):
        l.AccountLedger(store.directory,clock=lambda:f.now//M)
    with pytest.raises(FileExistsError):
        l.AccountLedger(store.directory,create=True,clock=lambda:f.now//M)
    assert store.path.read_bytes()==before


@pytest.mark.parametrize("inversion",[False,True])
def test_trading_multiple_rows_per_page_full_reverse(state,monkeypatch,inversion):
    monkeypatch.setattr(a,"LIMIT",2)
    f,store=state
    with f.adapter() as adapter:
        store.capture_hour(adapter)
        f.now+=H*M
        f.trading=910
        f.trading_bills=[bill("trading",102,f.now,"2",4,910),
                         bill("trading",101,f.now-1000 if inversion else f.now,"2",3,906),
                         bill("trading",100,f.now,"2",2,903),bill("trading",99,f.now,"2",1,901)]
        report=store.capture_hour(adapter)
    assert report["pagination_complete"] is not inversion
    assert report["nav"]==(None if inversion else "1.01")
    if not inversion:
        with store._read() as (_,(salt,_,rows,_,_)):
            assert [(r["seq"],r["id"]) for r in rows[-1]["capture"]["bills"]]==[
                (i,a.tag(salt,"trading:"+str(98+i))) for i in range(1,5)]


@pytest.mark.parametrize("outside",[False,True])
def test_capture_clock_sample_after_read_snapshot(state,monkeypatch,outside):
    from contextlib import contextmanager
    f,store=state
    other=l.AccountLedger(store.directory,clock=lambda:f.now//M)
    original=store._read
    # Deterministically advance another instance before the reader acquires
    # its committed SQLite snapshot, rather than relying on a sleep/race.
    @contextmanager
    def read():
        f.now+=M
        with f.adapter() as adapter:
            committed=other.capture_hour(adapter)
        assert committed["nav"] is None  # not an exact valuation boundary
        if outside:
            f.now=(START+q.WINDOW)*M
        with original() as result:
            yield result
    monkeypatch.setattr(store,"_read",read)
    with f.adapter() as adapter:
        if outside:
            with pytest.raises(ValueError):
                store.capture_hour(adapter)
        else:
            assert store.capture_hour(adapter)["nav_reason"]=="valuation_boundary_unverified"
    assert len(f.requests)==5  # other instance only
