"""Local-only personal analysis, isolated public model, calibration and safety."""
from contextlib import closing
from datetime import datetime, timezone,timedelta
from decimal import Decimal
from pathlib import Path
import json
import sqlite3
import sys

import pytest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
from crypto_advisor import personal_research as p, account_calibration as c
from crypto_advisor import account_ledger as l, account_readonly as a
from crypto_advisor import scheduler as q
from crypto_advisor.contracts import Origin,Kind,Market,utc,envelope,canonical,FRAME_SECONDS
from crypto_advisor.evidence import EvidenceLedger
from crypto_advisor.research_demo import demo_ledger
from tests.test_v25c1 import Fixture,bill,START,H,M
from tests.test_v22c import book,provider,FakeEndpoint,policy


def ledger_for(f, *, origin=Origin.FIXTURE, missing=False, conflict=False, spot=False):
    cutoff=datetime.fromtimestamp(f.now/1000,timezone.utc)+timedelta(seconds=60)
    items=[]
    for e in demo_ledger().entries:
        x=e.envelope
        if missing and x.kind==Kind.TICKER: continue
        instant=datetime.fromtimestamp(f.now/1000,timezone.utc)
        if x.kind in FRAME_SECONDS:
            t=int(instant.timestamp())//FRAME_SECONDS[x.kind]*FRAME_SECONDS[x.kind]
            instant=datetime.fromtimestamp(t,timezone.utc)
        values=dict(x.values)
        if conflict and x.kind in (Kind.CANDLE_15M,Kind.CANDLE_1H):
            values["macd_histogram"]="1" if x.kind==Kind.CANDLE_15M else "-1"
        items.append(envelope(x.kind,"BTC-USDT" if spot else x.instrument,
                              Market.SPOT if spot else x.market_type,origin,cutoff,instant,values))
    return EvidenceLedger.seal("PRIVATE_SENTINEL_RUN_ID",cutoff,origin,items)


@pytest.fixture
def archive(tmp_path,monkeypatch):
    directory=tmp_path/"private"
    directory.mkdir(mode=0o700)
    cfg=directory/q.CONFIG_NAME
    cfg.write_text("{}",encoding="utf-8"); cfg.chmod(0o600)
    f=Fixture()
    store=l.AccountLedger(directory,create=True,clock=lambda:f.now//M)
    monkeypatch.setenv("OKX_ADVISOR_V25C2_LOCAL_RESEARCH","1")
    return f,store


def populate(f,store):
    with f.adapter() as adapter:
        store.capture_hour(adapter)
        f.now+=H*M
        store.capture_hour(adapter)


def test_default_archive_gate_zero_reads(archive,monkeypatch):
    f,store=archive
    def fail(): pytest.fail("Archive opened before gate")
    monkeypatch.setattr(store,"_read",fail)
    for call in (lambda:p.research_archive(store,ledger_for(f)),lambda:c.calibration_report(store),
                 lambda:p.evaluate_archive_fixture(store,ledger_for(f))):
        with pytest.raises(ValueError,match=p._ERROR): call()
    monkeypatch.delenv("OKX_ADVISOR_V25C2_LOCAL_RESEARCH")
    with pytest.raises(ValueError):
        p.research_archive(store,ledger_for(f),allow_local_archive=True)


def test_fixture_local_projection_no_private_data_to_prompt(archive,monkeypatch):
    f,store=archive
    populate(f,store)
    old=store.path.read_bytes()
    seen=[]
    real=p.run_agents
    def spy(ledger,**kw):
        seen.append(canonical(ledger.public_view()))
        assert ledger.run_id=="v25c2-public-market"
        return real(ledger,**kw)
    monkeypatch.setattr(p,"run_agents",spy)
    before=len(f.requests)
    result=p.research_archive(store,ledger_for(f),allow_local_archive=True)
    assert len(seen)==1 and store.path.read_bytes()==old and len(f.requests)==before
    assert result["model"]["stages"]==4 and result["model"]["external_model_calls"]==0
    assert result["account"]["market_coverage"]=="covered"
    assert result["account"]["drawdown"]=="below_warning"
    assert result["risk_increase_authorized"] is False
    for sentinel in (f.uid,"PRIVATE_SENTINEL","scope_tag","billId","notionalUsd","cashBal","upl","equity_usd","SYNTHETIC"):
        assert sentinel not in canonical(result) and sentinel not in seen[0]


def test_missing_market_precludes_model(archive,monkeypatch):
    f,store=archive; populate(f,store)
    monkeypatch.setattr(p,"run_agents",lambda *a,**kw:pytest.fail("invalid data passed to model"))
    report=p.research_archive(store,ledger_for(f,missing=True),allow_local_archive=True)
    assert report["decision_status"]=="wait_for_data" and report["model"]["stages"]==0


def test_private_asset_not_covered_and_drawdown_breach(archive):
    f,store=archive
    with f.adapter() as adapter:
        store.capture_hour(adapter)
        f.now+=H*M
        f.trading-=250
        f.trading_bills=[bill("trading",11,f.now,"2",-250,650)]
        # Additional contract exposure outside the predeclared market universe.
        f.positions[0]["instId"]="SOL-USDT-SWAP"
        store.capture_hour(adapter)
    result=p.research_archive(store,ledger_for(f),allow_local_archive=True)
    assert result["account"]["drawdown"]=="breach"
    assert result["account"]["market_coverage"]=="incomplete"
    assert "SOL" not in canonical(result)
    assert not result["risk_increase_authorized"]


def test_stale_future_and_mixed_origin(archive):
    f,store=archive; populate(f,store)
    old=f.now
    f.now+=2*H*M
    stale=p.research_archive(store,ledger_for(f),allow_local_archive=True)
    assert not stale["account"]["fresh"] and stale["decision_status"]=="wait_for_data"
    f.now=old-H*M
    with pytest.raises(ValueError): p.research_archive(store,ledger_for(f),allow_local_archive=True)
    f.now=old
    with pytest.raises(ValueError): p.research_archive(store,ledger_for(f,origin=Origin.PUBLIC),allow_local_archive=True)


def test_duplicate_scope_and_no_custom_market(archive,monkeypatch):
    f,store=archive; populate(f,store)
    source=ledger_for(f)
    # Distinct content hash, same kind and scope: duplicates cannot be used.
    entries=[e.envelope for e in source.entries]
    x=entries[-1]
    second=envelope(x.kind,x.instrument,x.market_type,x.origin,utc(x.cutoff_utc),
                    utc(x.as_of_utc),{**dict(x.values),"last":"101"})
    bad=EvidenceLedger.seal("dup",source.cutoff_utc,source.origin,entries+[second])
    report=p.research_archive(store,bad,allow_local_archive=True)
    assert report["model"]["stages"]==0
    from dataclasses import replace
    other=EvidenceLedger.seal("other",source.cutoff_utc,source.origin,
                               [replace(x,instrument="SOL-USDT-SWAP") for x in entries])
    with pytest.raises(ValueError): p.research_archive(store,other,allow_local_archive=True)


def test_paired_same_fixture_and_challenge(archive):
    f,store=archive; populate(f,store)
    result=p.evaluate_archive_fixture(store,ledger_for(f,conflict=True),allow_local_archive=True)
    assert result["same_snapshot"] and not result["investment_performance_measured"]
    arms=result["arms"]
    assert arms["single"]["validated_model_stages"]==1 and arms["team"]["validated_model_stages"]==4
    assert arms["team"]["concerns"]>arms["single"]["concerns"]
    assert all(not v["risk_increase_authorized"] and v["cost_usd"]=="0" for v in arms.values())


def test_first_anchor_and_spot_scope_not_assumed_covered(archive):
    f,store=archive
    with f.adapter() as adapter: store.capture_hour(adapter)
    report=p.research_archive(store,ledger_for(f,spot=True),allow_local_archive=True)
    assert report["account"]["drawdown"]=="unknown" and report["account"]["market_coverage"]=="incomplete"


def test_calibration_no_rule_change_and_unique_candidates(archive):
    f,store=archive
    with f.adapter() as adapter:
        store.capture_hour(adapter)
        f.now+=H*M
        f.funding-=10; f.trading+=10
        f.funding_bills=[bill("funding",1,f.now-5,"131",-10,90)]
        f.trading_bills=[bill("trading",2,f.now,"1",10,910,subType="11",**{"from":"6","to":"18"})]
        report=store.capture_hour(adapter)
    assert report["cashflow_reason"]=="unmatched_transfer" and report["nav"] is None
    before=store.path.read_bytes()
    result=c.calibration_report(store,allow_local_archive=True)
    assert store.path.read_bytes()==before
    assert result["eligible_equity_observations"]==2
    assert result["absolute_error_cents_bins"]=={"0":6}
    assert result["transfer_diagnostics_by_window_ms"]["0"]["unique_candidate_pairs"]==0
    assert result["transfer_diagnostics_by_window_ms"]["10"]["unique_candidate_pairs"]==1
    assert not result["independent_truth_verified"] and not result["reconciliation_changed"]
    assert result["certified_transfer_window_ms"] is None and result["certified_tolerance"] is None


def test_ambiguous_transfer_candidate_is_never_unique():
    t=START*M
    rows=[{"source":"funding","type":"131","ccy":"USD","delta":"-10","ts":t},
          {"source":"funding","type":"131","ccy":"USD","delta":"-10","ts":t+3},
          {"source":"trading","type":"1","ccy":"USD","delta":"10","ts":t+2,
           "from_":"6","to":"18","subtype":"11"}]
    assert c._transfer_counts(rows,10)=={"unique_candidate_pairs":0,"ambiguous_funding_legs":2,"ambiguous_trading_legs":1,"unmatched_legs":0}


def _unattested_archive(f,store):
    # Explicit synthetic stand-in for the shape of a live archive; never
    # accesses OKX and never claims a real observation.
    with f.adapter() as adapter: store.capture_hour(adapter)
    with closing(sqlite3.connect(store.path)) as db:
        slot,raw,_=db.execute("SELECT * FROM account_history").fetchone()
        row=json.loads(raw); row["capture"]["origin"]="okx"
        _,row["report"]=l._derive(row["capture"],slot,None,None)
        raw=canonical(row); digest=l._digest([l._ZERO,slot,raw])
        db.execute("UPDATE account_history SET payload=?,digest=?",(raw,digest))
        db.execute("UPDATE account_meta SET tail=?",(digest,)); db.commit()


def test_public_default_zero_model_and_unknown_real_nav(archive,monkeypatch):
    f,store=archive; _unattested_archive(f,store)
    monkeypatch.setattr(p,"run_agents",lambda *a,**kw:pytest.fail("external model touched"))
    result=p.research_archive(store,ledger_for(f,origin=Origin.PUBLIC),allow_local_archive=True)
    assert result["model"]["kind"]=="disabled" and result["account"]["drawdown"]=="unknown"
    assert result["decision_status"]=="wait_for_data"
    with pytest.raises(ValueError):
        p.evaluate_archive_fixture(store,ledger_for(f,origin=Origin.PUBLIC),allow_local_archive=True)


def test_explicit_public_model_budget_mock_only(archive,tmp_path,monkeypatch):
    f,store=archive; _unattested_archive(f,store)
    endpoint=FakeEndpoint(); b=book(tmp_path)
    adapter,pol=provider(b,endpoint)
    ledger=ledger_for(f,origin=Origin.PUBLIC)
    kwargs=dict(allow_local_archive=True,mode="team",adapter=adapter,policy=pol,budget=b)
    with pytest.raises(ValueError): p.research_archive(store,ledger,**kwargs)
    monkeypatch.delenv("OKX_ADVISOR_V25C2_PUBLIC_MODEL",raising=False)
    with pytest.raises(ValueError): p.research_archive(store,ledger,allow_paid_public_model=True,**kwargs)
    assert not endpoint.calls and b.used==0
    monkeypatch.setenv("OKX_ADVISOR_V25C2_PUBLIC_MODEL","1")
    result=p.research_archive(store,ledger,allow_paid_public_model=True,**kwargs)
    assert result["model"]["external_model_calls"]==4 and len(endpoint.calls)==8
    assert b.used>0 and not result["risk_increase_authorized"]
    assert result["decision_status"]=="wait_for_data"
    wire=canonical(endpoint.calls)
    for forbidden in (f.uid,"PRIVATE_SENTINEL","scope_tag","cashBal","notionalUsd","equity_usd",
                      "gross_contract_exposure","drawdown"):
        assert forbidden not in wire


def test_mock_public_budget_limit(archive,tmp_path,monkeypatch):
    f,store=archive; _unattested_archive(f,store)
    endpoint=FakeEndpoint(); b=book(tmp_path,daily="0.0001",monthly="0.0001")
    adapter,pol=provider(b,endpoint)
    monkeypatch.setenv("OKX_ADVISOR_V25C2_PUBLIC_MODEL","1")
    result=p.research_archive(store,ledger_for(f,origin=Origin.PUBLIC),allow_local_archive=True,
                           allow_paid_public_model=True,adapter=adapter,policy=pol,budget=b)
    assert not endpoint.calls and b.used==0 and result["model"]["external_model_calls"]==0
    assert result["model"]["status"]=="wait_for_data" and "model_execution_incomplete" in result["risk"]["concerns"]
    assert not result["model"]["unresolved"] and not result["risk_increase_authorized"]


def test_historical_breach_survives_recovery(archive):
    f,store=archive
    with f.adapter() as adapter:
        store.capture_hour(adapter)
        f.now+=H*M
        f.trading-=250
        f.trading_bills=[bill("trading",11,f.now,"2",-250,650)]
        store.capture_hour(adapter)
        f.now+=H*M
        f.trading+=250
        f.trading_bills=[bill("trading",12,f.now,"2",250,900),*f.trading_bills]
        store.capture_hour(adapter)
    report=p.research_archive(store,ledger_for(f),allow_local_archive=True)
    assert report["account"]["drawdown"]=="below_warning"
    assert report["account"]["maximum_drawdown"]=="breach"
    assert "historical_drawdown_breach" in report["risk"]["concerns"]
    assert report["decision_status"]=="risk_review"


def test_calibration_nonzero_error_and_undefined_denominator(archive):
    f,store=archive
    f.funding=f.trading=0
    # Sum mismatch with zero trading denominator; observable diagnostics only.
    f.overrides[a.VALUATION]={"code":"0","data":[{"ts":str(f.now),
        "totalBal":"0","details":{"funding":"0","trading":"0.02"}}]}
    with f.adapter() as adapter:
        assert store.capture_hour(adapter)["equity_usd"] is None
    result=c.calibration_report(store,allow_local_archive=True)
    assert result["absolute_error_cents_bins"]=={"10":2,"0":1}
    assert result["relative_error_bps_bins"]=={"undefined":3}
    assert not result["real_nav_authorized"]


@pytest.mark.parametrize("mode",["single","team"])
@pytest.mark.parametrize("fault,reason",[(TimeoutError,"timeout"),(ValueError,"invalid_stage")])
def test_model_execution_failure_is_hard_gate(archive,monkeypatch,mode,fault,reason):
    from crypto_advisor.agents import FixtureAdapter
    f,store=archive; populate(f,store)
    def fail(self,request):
        raise fault("synthetic")
    monkeypatch.setattr(FixtureAdapter,"invoke",fail)
    result=p.research_archive(store,ledger_for(f),allow_local_archive=True,mode=mode)
    assert result["account"]["drawdown"]=="below_warning" and result["account"]["market_coverage"]=="covered"
    assert result["model"]["status"]=="wait_for_data" and result["model"]["reason"]==reason
    assert not result["model"]["unresolved"]
    assert result["decision_status"]=="wait_for_data" and result["strategy"]["status"]=="abstain"
    assert "model_execution_incomplete" in result["risk"]["concerns"]
    assert not result["risk_increase_authorized"]


@pytest.mark.parametrize("mode",["single","team"])
def test_valid_semantic_disagreement_is_not_execution_failure(archive,mode):
    f,store=archive; populate(f,store)
    result=p.research_archive(store,ledger_for(f),allow_local_archive=True,mode=mode)
    assert result["model"]["status"]=="research_only" and result["model"]["unresolved"]
    assert "model_execution_incomplete" not in result["risk"]["concerns"]
    assert ("model_disagreement" in result["challenger"]["concerns"])==(mode=="team")
    assert result["decision_status"]==("risk_review" if mode=="team" else "research_only")


def _resolved_fixture(monkeypatch):
    from dataclasses import replace
    from crypto_advisor.agents import FixtureAdapter
    original=FixtureAdapter.invoke
    def resolved(self,request):
        reply=original(self,request)
        obj=json.loads(reply.content)
        obj.update(thesis="range_bound",challenge="none_identified")
        if "unresolved" in obj: obj["unresolved"]=False
        return replace(reply,content=canonical(obj))
    monkeypatch.setattr(FixtureAdapter,"invoke",resolved)


def _set_balances(f,funding,assets):
    import httpx
    f.funding=funding
    f.trading=sum(amount for _,amount in assets)
    f.positions=[]
    def balance(_request):
        return httpx.Response(200,json={"code":"0","data":[{"uTime":str(f.now),"totalEq":str(f.trading),
            "details":[{"ccy":ccy,"eqUsd":str(amount),"eq":str(amount),"cashBal":str(amount),
                        "spotBal":str(amount) if ccy!="USD" else ""} for ccy,amount in assets]}]})
    f.overrides[a.BALANCE]=balance


def _both_spot_scopes(f):
    from dataclasses import replace
    ledger=ledger_for(f,spot=True)
    btc=[e.envelope for e in ledger.entries]
    return EvidenceLedger.seal("test-spot",ledger.cutoff_utc,ledger.origin,
                                btc+[replace(x,instrument="ETH-USDT") for x in btc])


@pytest.mark.parametrize("funding,assets,band",[
    (0,[("USD",1000)],"at_most_half"),
    (1000,[],"at_most_half"),
    (990,[("BTC",10)],"at_most_half"),
    (0,[("BTC",400),("USD",600)],"at_most_half"),
    (0,[("BTC",500),("ETH",500)],"at_most_half"),
    (0,[("BTC",501),("ETH",499)],"above_half"),
    (0,[("BTC",600),("ETH",400),("USD",-500)],"above_half"),
    (0,[("BTC",400),("ETH",400),("USD",-500)],"at_most_half"),
])
def test_concentration_scope_and_resolved_team_path(archive,monkeypatch,funding,assets,band):
    f,store=archive; _set_balances(f,funding,assets); populate(f,store)
    _resolved_fixture(monkeypatch)
    result=p.research_archive(store,_both_spot_scopes(f),allow_local_archive=True)
    assert result["model"]["status"]=="research_only" and not result["model"]["unresolved"]
    assert result["account"]["market_coverage"]=="covered" and result["account"]["drawdown"]=="below_warning"
    assert result["account"]["positive_trading_equity_concentration"]==band
    assert ("concentration_review" in result["risk"]["concerns"])==(band=="above_half")
    assert result["decision_status"]==("risk_review" if band=="above_half" else "research_only")
    assert result["strategy"]["status"]==("abstain" if band=="above_half" else "hypothesis_only")
    assert not result["risk_increase_authorized"]


@pytest.mark.parametrize("ccy",["USDT","USDC"])
def test_stablecoin_not_usd_and_uncovered_pending_independent_evidence(archive,ccy):
    f,store=archive; _set_balances(f,0,[(ccy,1000)]); populate(f,store)
    result=p.research_archive(store,_both_spot_scopes(f),allow_local_archive=True)
    assert result["account"]["market_coverage"]=="incomplete"
    assert result["decision_status"]=="wait_for_data" and not result["risk_increase_authorized"]
    assert ccy not in canonical(result["account"])


@pytest.mark.parametrize("fund,trade,window,expected",[
    ([0],[0,3],10,(0,1,2,0)),
    ([0,8],[4,12],5,(0,2,2,0)),
    ([0],[0,50],0,(1,0,0,1)),
    ([0],[0,50],100,(0,1,2,0)),
    ([0,0],[0,0],0,(0,2,2,0)),
    ([],[5],10,(0,0,0,1)),
    ([5],[],10,(0,0,0,1)),
])
def test_transfer_windows_bidirectional_partition(fund,trade,window,expected):
    t=START*M
    rows=[{"source":"funding","type":"131","ccy":"USD","delta":"-10","ts":t+x} for x in fund]
    rows += [{"source":"trading","type":"1","ccy":"USD","delta":"10","ts":t+x,
              "from_":"6","to":"18","subtype":"11"} for x in trade]
    result=c._transfer_counts(rows,window)
    assert result==dict(zip(c._TRANSFER_FIELDS,expected))
    assert len(fund)+len(trade)==2*result["unique_candidate_pairs"]+result["ambiguous_funding_legs"]+result["ambiguous_trading_legs"]+result["unmatched_legs"]
    assert c._transfer_counts(list(reversed(rows)),window)==result


@pytest.mark.parametrize("anchor",[False,True])
def test_calibration_windows_fixed_zero_when_no_complete_statement(archive,anchor):
    f,store=archive
    if anchor:
        with f.adapter() as adapter: store.capture_hour(adapter)
    result=c.calibration_report(store,allow_local_archive=True)
    assert result["complete_candidate_statements"]==0
    assert result["transfer_diagnostics_by_window_ms"]=={str(w):dict.fromkeys(c._TRANSFER_FIELDS,0) for w in c.WINDOWS}


@pytest.mark.parametrize("bad",["truthy_local","truthy_paid","subclass"])
def test_strict_authorization_before_archive_read(archive,monkeypatch,bad):
    f,store=archive
    def fail(*args,**kwargs): pytest.fail("archive read or model execution before rejection")
    monkeypatch.setattr(store,"_read",fail)
    monkeypatch.setattr(p,"run_agents",fail)
    kwargs={"allow_local_archive":True}
    if bad=="truthy_local": kwargs["allow_local_archive"]=1
    elif bad=="truthy_paid": kwargs["allow_paid_public_model"]=1
    else:
        class Subclass(l.AccountLedger):
            _read=fail
        store=object.__new__(Subclass)  # no constructor/open, exact-type rejection
    with pytest.raises(ValueError,match=p._ERROR):
        p.research_archive(store,ledger_for(f),**kwargs)


@pytest.mark.parametrize("mode,stages",[("single",1),("team",4)])
def test_fixed_run_id_repeated_calls_reserve_and_settle_independently(archive,tmp_path,monkeypatch,mode,stages):
    f,store=archive; _unattested_archive(f,store)
    endpoint=FakeEndpoint(); b=book(tmp_path)
    adapter,pol=provider(b,endpoint)
    monkeypatch.setenv("OKX_ADVISOR_V25C2_PUBLIC_MODEL","1")
    ledger=ledger_for(f,origin=Origin.PUBLIC)
    kwargs=dict(allow_local_archive=True,allow_paid_public_model=True,mode=mode,adapter=adapter,policy=pol,budget=b)
    first=p.research_archive(store,ledger,**kwargs)
    first_cost=pol.cost(8,4)*stages
    assert b.used==first_cost and first["model"]["external_model_calls"]==stages
    second=p.research_archive(store,ledger,**kwargs)
    assert b.used==2*first_cost and second["model"]["external_model_calls"]==stages
    with closing(sqlite3.connect(b._path)) as db:
        rows=db.execute("SELECT id,binding,state FROM reservations").fetchall()
    assert len(rows)==2*stages and len({r[0] for r in rows})==2*stages
    assert len({r[1] for r in rows})==stages and all(r[2]=="settled" for r in rows)
    assert len(endpoint.calls)==4*stages
    assert not first["risk_increase_authorized"] and not second["risk_increase_authorized"]
