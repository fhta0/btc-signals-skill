"""V2.5c-3 synthetic validation, frozen splits and privacy regressions."""
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
import sys

import pytest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
from crypto_advisor import account_validation as v, account_calibration as c
from crypto_advisor import account_readonly as a, personal_research as p
from crypto_advisor.contracts import canonical, Origin
from tests.test_v25c2 import archive, populate, ledger_for, _set_balances, _both_spot_scopes, _unattested_archive
from tests.test_v25c1 import bill, H, M, START

T=START*M


def quotes(t=T, usdt="1", usdc="1"):
    return [dict(origin="fixture",source=source,pair=coin+"-USD",
                 price=price,observed_ms=t,received_ms=t)
            for coin,price in (("USDT",usdt),("USDC",usdc)) for source in v.SOURCES]


@pytest.mark.parametrize("price,status",[("0.99","depeg"),("1.01","depeg"),
    ("0.9901","normal"),("1.0099","normal"),("1","normal")])
@pytest.mark.parametrize("coin",v.COINS)
def test_exact_depeg_edges(price,status,coin):
    q=quotes(usdt=price if coin=="USDT" else "1",usdc=price if coin=="USDC" else "1")
    out=v.stablecoin_report(q,valuation_ms=T,cutoff_ms=T)
    assert out[coin]==status


@pytest.mark.parametrize("change,expected",[
    ("missing","unknown"),("stale","unknown"),("skew","unknown"),
    ("disagree","disagreement"),("one_depeg","depeg"),
    ("duplicate","reject"),("source","reject"),("pair","reject"),
    ("future","reject"),("receipt","reject"),("origin","reject"),
    ("zero","reject"),("type","reject")])
def test_quote_contract(change,expected):
    q=quotes()
    if change=="missing": q.pop(1)
    elif change=="stale": q[0].update(observed_ms=T-60001,received_ms=T-60001)
    elif change=="skew": q[0]["observed_ms"]=T-10001
    elif change=="disagree": q[0]["price"]="0.995"
    elif change=="one_depeg": q[0]["price"]="0.98"
    elif change=="duplicate": q[1]["source"]=q[0]["source"]
    elif change=="source": q[0]["source"]="unknown"
    elif change=="pair": q[0]["pair"]="USDT-USDT"
    elif change=="future": q[0].update(observed_ms=T+1,received_ms=T+1)
    elif change=="receipt": q[0]["received_ms"]=T+1
    elif change=="origin": q[0]["origin"]="public"
    elif change=="zero": q[0]["price"]="0"
    elif change=="type": q[0]["price"]=True
    if expected=="reject":
        with pytest.raises(ValueError): v.stablecoin_report(q,valuation_ms=T,cutoff_ms=T)
    else:
        assert v.stablecoin_report(q,valuation_ms=T,cutoff_ms=T)["USDT"]==expected


@pytest.mark.parametrize("cash,units,usd", [("-1","-1","-500"),("1","1","500"),("0","0","500")])
def test_nonpure_spot_zero_rejected(archive,cash,units,usd):
    f,store=archive
    f.funding=1000-int(usd); f.trading=int(usd); f.positions=[]
    f.overrides[a.BALANCE]=lambda req: __import__("httpx").Response(200,json={"code":"0","data":[{
        "uTime":str(f.now),"totalEq":usd,"details":[{"ccy":"BTC","spotBal":"0",
            "cashBal":cash,"eq":units,"eqUsd":usd}]}]})
    populate(f,store)
    result=p.research_archive(store,_both_spot_scopes(f),allow_local_archive=True)
    assert result["account"]["market_coverage"]=="incomplete" and result["decision_status"]=="wait_for_data"


def test_unknown_transfer_subcode_excluded(archive):
    f,store=archive
    with f.adapter() as adapter:
        store.capture_hour(adapter)
        f.now+=H*M
        f.trading+=10
        f.trading_bills=[bill("trading",2,f.now,"1",10,910,subType="99",**{"from":"6","to":"18"})]
        store.capture_hour(adapter)
    report=c.calibration_report(store,allow_local_archive=True)
    assert report["complete_candidate_statements"]==1
    assert report["excluded_trading_transfer_rows"]==1
    assert all(not any(row.values()) for row in report["transfer_diagnostics_by_window_ms"].values())


def test_archive_default_gate_before_read(archive,monkeypatch):
    f,store=archive
    monkeypatch.setattr(store,"_read",lambda:pytest.fail("read before authorization"))
    monkeypatch.delenv("OKX_ADVISOR_V25C3_VALIDATION",raising=False)
    with pytest.raises(ValueError): v.validate_archive(store,ledger_for(f),[],allow_local_archive=True)
    monkeypatch.setenv("OKX_ADVISOR_V25C3_VALIDATION","1")
    for val in (False,1,"1"):
        with pytest.raises(ValueError): v.validate_archive(store,ledger_for(f),[],allow_local_archive=val)


@pytest.mark.parametrize("coin",v.COINS)
@pytest.mark.parametrize("depeg",[False,True])
def test_stablecoin_archive_local_only(archive,monkeypatch,coin,depeg):
    f,store=archive
    _set_balances(f,0,[(coin,1000)]); populate(f,store)
    monkeypatch.setenv("OKX_ADVISOR_V25C3_VALIDATION","1")
    q=quotes(f.now,**{coin.lower():"0.95" if depeg else "1"})
    before=store.path.read_bytes(); requests=len(f.requests)
    out=v.validate_archive(store,_both_spot_scopes(f),q,allow_local_archive=True)
    assert store.path.read_bytes()==before and len(f.requests)==requests
    assert out["coverage"]["stablecoin_components"]==1
    assert out["coverage"]["unknown_asset_components"]==int(depeg)
    assert out["stablecoins"][coin]==("depeg" if depeg else "normal")
    assert out["coverage"]["collateral_coverage"]==out["coverage"]["liability_coverage"]=="unverified"
    assert not out["real_nav_authorized"] and out["decision_status"]=="wait_for_data"
    for secret in (f.uid,"scope_tag","cashBal","eqUsd","notionalUsd","billId"):
        assert secret not in canonical(out)


def test_live_shape_never_accepts_fixture_quotes_or_nav(archive,monkeypatch):
    f,store=archive; _unattested_archive(f,store)
    monkeypatch.setenv("OKX_ADVISOR_V25C3_VALIDATION","1")
    ledger=ledger_for(f,origin=Origin.PUBLIC)
    with pytest.raises(ValueError): v.validate_archive(store,ledger,quotes(f.now),allow_local_archive=True)
    out=v.validate_archive(store,ledger,[],allow_local_archive=True)
    assert out["nav_certification"]=="not_authorized" and not out["real_nav_authorized"]
    assert out["coverage"]["uncovered_settlement_positions"]==1


def _case(t,index,good):
    leg=lambda d,ts:{"ccy":"USD","delta":d,"ts":ts}
    return dict(origin="fixture",id=sha256(str(index).encode()).hexdigest(),as_of_ms=t,available_ms=t,
        reported="1000.01" if good else "1001",reference="1000",equity_valid=good,
        funding=[leg("-10",t-20)],trading=[leg("10",t-10 if good else t-5)],
        truth_pairs=[[0,0]] if good else [],quotes=quotes(t,"1" if good else "0.98","1" if good else "1.02"),
        stablecoin_truth={"USDT":"normal" if good else "depeg","USDC":"normal" if good else "depeg"})


def datasets():
    # The invalid pair is intentionally outside the successful 10ms window.
    tr=[_case(T,0,True),_case(T+H*M,1,False)]
    te=[_case(T+2*H*M,2,True),_case(T+3*H*M,3,False)]
    for case in (tr[1],te[1]): case["funding"][0]["ts"]-=100
    return tr,te


def test_training_only_frozen_selection_and_holdout():
    tr,te=datasets()
    plan=v.freeze_calibration(tr,holdout_commitment=v.fixture_commitment(te))
    assert plan["candidate"]==[1,1,10]
    out=v.evaluate_holdout(tr,te,plan)
    assert out["fixture_holdout_passed"] and not any(out["errors"].values())
    assert not out["independent_truth_verified"] and not out["real_nav_authorized"]
    assert out["certified_tolerance"] is out["certified_transfer_window_ms"] is None
    te[0]["trading"][0]["ts"]-=50
    # A separately precommitted harder holdout must not change trained parameters.
    new=v.freeze_calibration(tr,holdout_commitment=v.fixture_commitment(te))
    assert new["candidate"]==plan["candidate"]
    out=v.evaluate_holdout(tr,te,new)
    assert not out["fixture_holdout_passed"] and out["errors"]["transfer_missed_pairs"]==1


@pytest.mark.parametrize("kind",["tampered","split","id","plan","origin","missing_class","future","overlap","pair_label"])
def test_calibration_rejects_leakage_or_bad_contract(kind):
    tr,te=datasets()
    plan=v.freeze_calibration(tr,holdout_commitment=v.fixture_commitment(te))
    if kind=="tampered": te[0]["reported"]="1000"
    elif kind=="plan": plan["candidate"]=[100,10,2000]
    elif kind=="split": te[0]=deepcopy(tr[0])
    elif kind=="id": te[0]["id"]=tr[0]["id"]
    elif kind=="origin": te[0]["origin"]="okx"
    elif kind=="missing_class": te[0]["equity_valid"]=False
    elif kind=="future": te[0]["quotes"][0]["received_ms"]+=1
    elif kind=="overlap": tr[-1]["available_ms"]=te[0]["as_of_ms"]
    elif kind=="pair_label": te[0]["truth_pairs"]=[[0,0],[0,0]]
    with pytest.raises(ValueError):
        if kind not in ("tampered","plan"):
            plan=v.freeze_calibration(tr,holdout_commitment=v.fixture_commitment(te))
        v.evaluate_holdout(tr,te,plan)


def test_ambiguous_pairs_cannot_pass_even_if_labelled():
    tr,te=datasets()
    tr[0]["trading"].append(dict(tr[0]["trading"][0]))
    plan=v.freeze_calibration(tr,holdout_commitment=v.fixture_commitment(te))
    assert plan["candidate"] is None
    assert not v.evaluate_holdout(tr,te,plan)["fixture_holdout_passed"]


def test_collateral_liability_conservative_independent_values():
    q=quotes()
    q[0]["price"]="0.998"; q[1]["price"]="1.001"
    components=[dict(origin="fixture",role=role,ccy="USDT",amount="1000")
                for role in ("collateral","liability")]
    out=v.collateral_report(components,q,valuation_ms=T,cutoff_ms=T)
    assert out["roles"]["collateral"]["observed_component_value_usd"]=="998"
    assert out["roles"]["liability"]["observed_component_value_usd"]=="1001"
    assert out["inventory_completeness"]=="unverified" and not out["real_nav_authorized"]
    out=v.collateral_report(components,quotes(usdt="0.97"),valuation_ms=T,cutoff_ms=T)
    assert all(x["uncovered_components"]==1 and x["observed_component_value_usd"] is None
               for x in out["roles"].values())


@pytest.mark.parametrize("changes",[{"amount":"-1"},{"amount":"0"},{"origin":"okx"},{"role":"margin"}])
def test_collateral_contract_rejects_invalid_components(changes):
    component=dict(origin="fixture",role="collateral",ccy="USD",amount="1")
    component.update(changes)
    with pytest.raises(ValueError): v.collateral_report([component],quotes(),valuation_ms=T,cutoff_ms=T)


def test_usd_and_btc_scope_are_not_full_portfolio_certification(archive,monkeypatch):
    f,store=archive; _set_balances(f,500,[("BTC",500)]); populate(f,store)
    monkeypatch.setenv("OKX_ADVISOR_V25C3_VALIDATION","1")
    out=v.validate_archive(store,_both_spot_scopes(f),quotes(f.now),allow_local_archive=True)
    assert out["coverage"]["unknown_asset_components"]==0
    assert out["coverage"]["unverified_usd_valuation_components"]==1
    assert out["coverage"]["asset_quote_coverage"]=="partial_or_unknown"
    assert not out["real_nav_authorized"]


def test_stale_archive_never_reports_coverage(archive,monkeypatch):
    f,store=archive; _set_balances(f,1000,[]); populate(f,store)
    monkeypatch.setenv("OKX_ADVISOR_V25C3_VALIDATION","1")
    f.now+=2*H*M
    out=v.validate_archive(store,_both_spot_scopes(f),[],allow_local_archive=True)
    assert not out["fresh"] and out["coverage"]["asset_quote_coverage"]=="partial_or_unknown"
    assert not out["real_nav_authorized"]
