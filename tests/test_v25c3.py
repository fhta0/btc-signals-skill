"""V2.5c-3 synthetic validation, frozen splits and privacy regressions."""
from copy import deepcopy
from hashlib import sha256
from decimal import Decimal
from pathlib import Path
import sys

import pytest
import httpx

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
def test_nonpure_spot_zero_rejected(archive,monkeypatch,cash,units,usd):
    f,store=archive
    f.funding=1000-int(usd); f.trading=int(usd); f.positions=[]
    f.overrides[a.BALANCE]=lambda req: __import__("httpx").Response(200,json={"code":"0","data":[{
        "uTime":str(f.now),"totalEq":usd,"details":[{"ccy":"BTC","spotBal":"0",
            "cashBal":cash,"eq":units,"eqUsd":usd}]}]})
    populate(f,store)
    result=p.research_archive(store,_both_spot_scopes(f),allow_local_archive=True)
    assert result["account"]["market_coverage"]=="incomplete" and result["decision_status"]=="wait_for_data"
    # The new diagnostic counters overlap intentionally; also check the
    # failure remains visible to consumers inspecting either coverage axis.
    monkeypatch.setenv("OKX_ADVISOR_V25C3_VALIDATION","1")
    out=v.validate_archive(store,_both_spot_scopes(f),quotes(f.now),allow_local_archive=True)
    cv=out["coverage"]
    assert cv["nonpure_components"]==cv["unknown_asset_components"]==cv["unverified_usd_valuation_components"]==1
    assert cv["negative_equity_components"]==int(Decimal(usd)<0)
    assert cv["asset_quote_coverage"]=="partial_or_unknown" and not out["real_nav_authorized"]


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


# PR #12 first review: timestamp semantics, exact scoring and split isolation.
@pytest.mark.parametrize("kind,offset,expected",[
    ("age",60000,"normal"),("age",60001,"unknown"),
    ("skew",10000,"normal"),("skew",10001,"unknown"),
    ("delay",60000,"normal"),("delay",60001,"unknown"),
    ("spread","0.9951","normal"),("spread","0.995","disagreement"),
])
def test_quote_boundary_both_sides(kind,offset,expected):
    q=quotes()
    cutoff=T+300000
    if kind=="age":
        for row in q[:2]:
            row.update(observed_ms=T-offset,received_ms=T-offset)
    elif kind=="skew":
        q[0].update(observed_ms=T-offset,received_ms=T-offset)
    elif kind=="delay":
        q[0]["received_ms"]=T+offset
    else:
        q[0]["price"]=offset
    assert v.stablecoin_report(q,valuation_ms=T,cutoff_ms=cutoff)["USDT"]==expected


@pytest.mark.parametrize("seconds",[60,61,300,4500])
@pytest.mark.parametrize("price,status",[("1","normal"),("0.95","depeg")])
def test_historical_synchronous_quotes_remain_asof_diagnostic(seconds,price,status):
    q=quotes(usdt=price)
    assert v.stablecoin_report(q,valuation_ms=T,cutoff_ms=T+seconds*1000)["USDT"]==status


@pytest.mark.parametrize("price,status",[("1","normal"),("0.95","depeg")])
def test_archive_cutoff_not_quote_freshness_clock(archive,monkeypatch,price,status):
    f,store=archive
    _set_balances(f,0,[("USDT",1000)]); populate(f,store)
    quote=quotes(f.now,usdt=price)
    # Market ledger is assessed five minutes after the archived valuation.
    f.now+=240000
    monkeypatch.setenv("OKX_ADVISOR_V25C3_VALIDATION","1")
    before=store.path.read_bytes()
    report=v.validate_archive(store,_both_spot_scopes(f),quote,allow_local_archive=True)
    assert report["fresh"] and report["market_valid"] and report["stablecoins"]["USDT"]==status
    assert report["coverage"]["asset_quote_coverage"]==("fixture_components_covered" if status=="normal" else "partial_or_unknown")
    assert report["decision_status"]=="wait_for_data" and store.path.read_bytes()==before
    # A receipt just before the late cutoff was not timely at the observation.
    late=deepcopy(quote); late[0]["received_ms"]=f.now+59000
    report=v.validate_archive(store,_both_spot_scopes(f),late,allow_local_archive=True)
    assert report["stablecoins"]["USDT"]=="unknown"


def test_delayed_labels_do_not_age_timely_quotes():
    tr,te=datasets()
    for row in tr+te: row["available_ms"]+=300000
    plan=v.freeze_calibration(tr,holdout_commitment=v.fixture_commitment(te))
    assert plan["candidate"]==[1,1,10]
    assert v.evaluate_holdout(tr,te,plan)["fixture_holdout_passed"]


@pytest.mark.parametrize("leg",["funding","trading","quote"])
@pytest.mark.parametrize("offset",[-1,0])
def test_holdout_feature_time_cannot_overlap_train_end(leg,offset):
    tr,te=datasets()
    # Use a nonzero label delay to make the actual boundary distinct from
    # the training observation timestamp and still preserve a later holdout.
    tr[-1]["available_ms"]+=300000
    boundary=tr[-1]["available_ms"]
    if leg=="quote":
        te[0]["quotes"][0].update(observed_ms=boundary+offset,received_ms=boundary+offset)
    else:
        te[0][leg][0]["ts"]=boundary+offset
    assert te[0]["as_of_ms"]>boundary
    plan=v.freeze_calibration(tr,holdout_commitment=v.fixture_commitment(te))
    with pytest.raises(ValueError,match=p._ERROR):
        v.evaluate_holdout(tr,te,plan)


def test_holdout_features_immediately_after_train_end_pass():
    tr,te=datasets()
    boundary=tr[-1]["available_ms"]
    te[0]=_case(boundary+21,2,True)
    # Earliest funding leg is boundary+1. A quote may also arrive at
    # boundary+1 (well within the as-of age/skew contract).
    te[0]["quotes"][0].update(observed_ms=boundary+1,received_ms=boundary+1)
    plan=v.freeze_calibration(tr,holdout_commitment=v.fixture_commitment(te))
    assert v.evaluate_holdout(tr,te,plan)["fixture_holdout_passed"]


def test_holdout_false_transfer_pair_is_not_just_pair_count():
    tr,te=datasets()
    # All training parameters stay fixed; the held-out negative sample now
    # has an unlabelled mutual degree-one pair within the selected window.
    te[1]["funding"][0]["ts"]=te[1]["trading"][0]["ts"]
    plan=v.freeze_calibration(tr,holdout_commitment=v.fixture_commitment(te))
    out=v.evaluate_holdout(tr,te,plan)
    assert plan["candidate"]==[1,1,10] and not out["fixture_holdout_passed"]
    assert out["errors"]["transfer_false_pairs"]==1 and out["errors"]["transfer_missed_pairs"]==0


@pytest.mark.parametrize("split",["training","holdout"])
@pytest.mark.parametrize("price",["0.98","0.995"])
def test_stablecoin_label_error_is_scored(split,price):
    tr,te=datasets()
    (tr if split=="training" else te)[0]["quotes"][0]["price"]=price
    plan=v.freeze_calibration(tr,holdout_commitment=v.fixture_commitment(te))
    out=v.evaluate_holdout(tr,te,plan)
    assert not out["fixture_holdout_passed"]
    if split=="training":
        assert plan["candidate"] is None and out["errors"] is None
    else:
        assert plan["candidate"]==[1,1,10] and out["errors"]["stablecoin_errors"]==1


@pytest.mark.parametrize("key,value",[
    ("candidate",{1,10}),("candidate",(1,1,10)),("candidate",[True,1,10]),
    ("candidate",[1,1]),("candidate",[1,1,11]),("candidate",[1.0,1,10]),
    ("version",[]),("version","wrong"),("training_digest",None),
    ("training_digest","wrong"),("holdout_commitment",{}),
])
def test_invalid_plan_type_has_sanitized_failure(key,value):
    tr,te=datasets()
    plan=v.freeze_calibration(tr,holdout_commitment=v.fixture_commitment(te))
    plan[key]=value
    with pytest.raises(ValueError,match=p._ERROR):
        v.evaluate_holdout(tr,te,plan)


@pytest.mark.parametrize("margin,quote_change,expected",[
    ("USD","normal",0),("USD","missing",1),("USD","depeg",1),
    ("USD","disagreement",1),("USDC","depeg",1),("USDC","margin_missing",1),
    ("USDC","normal",0),
])
def test_contract_quote_checks_margin_and_instrument_currency(archive,monkeypatch,margin,quote_change,expected):
    f,store=archive
    f.positions[0]["ccy"]=margin
    populate(f,store)
    q=quotes(f.now)
    if quote_change=="missing": q=q[2:]
    elif quote_change=="depeg": q[0]["price"]="0.98"
    elif quote_change=="disagreement": q[0]["price"]="0.995"
    elif quote_change=="margin_missing": q=q[:2]
    monkeypatch.setenv("OKX_ADVISOR_V25C3_VALIDATION","1")
    out=v.validate_archive(store,ledger_for(f),q,allow_local_archive=True)
    assert out["market_valid"] and out["coverage"]["uncovered_settlement_positions"]==expected
    assert out["coverage"]["asset_quote_coverage"]=="partial_or_unknown" and not out["real_nav_authorized"]


@pytest.mark.parametrize("value,expected",[("99.99","within_fixture_band"),("100.01","within_fixture_band"),
    ("99.989","mismatch"),("100.011","mismatch")])
def test_funding_fixture_value_band(archive,monkeypatch,value,expected):
    f,store=archive
    _set_balances(f,Decimal(value),[("USD",0)])
    f.overrides[a.FUNDING]={"code":"0","data":[{"ccy":"USDT","bal":"100","availBal":"100","frozenBal":"0"}]}
    populate(f,store)
    monkeypatch.setenv("OKX_ADVISOR_V25C3_VALIDATION","1")
    out=v.validate_archive(store,_both_spot_scopes(f),quotes(f.now),allow_local_archive=True)
    assert out["coverage"]["funding_valuation_consistency"]==expected
    assert out["coverage"]["asset_quote_coverage"]==("fixture_components_covered" if expected=="within_fixture_band" else "partial_or_unknown")


@pytest.mark.parametrize("value,expected",[("100.01",0),("100.011",1),("99.989",1)])
def test_pure_spot_stablecoin_reported_usd_mismatch(archive,monkeypatch,value,expected):
    f,store=archive
    _set_balances(f,0,[("USDT",Decimal(value))])
    f.overrides[a.BALANCE]=lambda _: httpx.Response(200,json={"code":"0","data":[{
        "uTime":str(f.now),"totalEq":value,"details":[{"ccy":"USDT","spotBal":"100",
        "cashBal":"100","eq":"100","eqUsd":value}]}]})
    populate(f,store)
    monkeypatch.setenv("OKX_ADVISOR_V25C3_VALIDATION","1")
    out=v.validate_archive(store,_both_spot_scopes(f),quotes(f.now),allow_local_archive=True)
    assert out["coverage"]["unknown_asset_components"]==out["coverage"]["unverified_usd_valuation_components"]==expected
    assert out["coverage"]["nonpure_components"]==0
    assert out["coverage"]["asset_quote_coverage"]==("partial_or_unknown" if expected else "fixture_components_covered")


@pytest.mark.parametrize("live",[False,True])
def test_pure_usd_archive_only_fixture_can_cover(archive,monkeypatch,live):
    f,store=archive
    _set_balances(f,500,[("USD",500)])
    if live: _unattested_archive(f,store)
    else: populate(f,store)
    monkeypatch.setenv("OKX_ADVISOR_V25C3_VALIDATION","1")
    out=v.validate_archive(store,ledger_for(f,origin=Origin.PUBLIC if live else Origin.FIXTURE),
                           [],allow_local_archive=True)
    assert out["market_valid"] and out["fresh"]
    assert out["coverage"]["asset_quote_coverage"]==("partial_or_unknown" if live else "fixture_components_covered")
    assert not out["real_nav_authorized"] and out["decision_status"]=="wait_for_data"


@pytest.mark.parametrize("prices,collateral,debt,stress",[
    (("0.998","1.001"),"3.497","3.5015","3.5015"),
    (("0.996","0.998"),"3.494","3.497","3.5"),
])
def test_decimal_multicurrency_component_values_and_stress(prices,collateral,debt,stress):
    q=quotes(); q[0]["price"],q[1]["price"]=prices
    components=[dict(origin="fixture",role=role,ccy=coin,amount=amount)
        for role in ("collateral","liability") for coin,amount in (("USD","2"),("USDT","1.5"),("BTC","0.1"))]
    out=v.collateral_report(components,q,valuation_ms=T,cutoff_ms=T)
    assert out["roles"]["collateral"]=={"valued_components":2,"uncovered_components":1,
                                      "observed_component_value_usd":collateral}
    assert out["roles"]["liability"]=={"valued_components":2,"uncovered_components":1,
                                    "observed_component_value_usd":debt,"face_floor_component_value_usd":stress}
    assert not out["real_nav_authorized"] and out["inventory_completeness"]=="unverified"


def test_decimal_product_no_context_precision_loss():
    q=quotes(usdt="0.999999999999999999999999")
    components=[{"origin":"fixture","role":"collateral","ccy":"USDT","amount":"0.123456789012345678901234"}]
    out=v.collateral_report(components,q,valuation_ms=T,cutoff_ms=T)
    # Expected computed with independent high-precision Decimal.
    from decimal import localcontext
    with localcontext() as ctx:
        ctx.prec=80
        expected=format(Decimal(q[0]["price"])*Decimal(components[0]["amount"]),"f")
    assert out["roles"]["collateral"]["observed_component_value_usd"]==expected.rstrip("0")


def test_holdout_equal_pair_counts_wrong_identity_fails():
    tr,te=datasets()
    case=te[0]
    t=case["as_of_ms"]
    # Two distinct exact-time components, but labels are deliberately crossed.
    case["funding"]=[{"ccy":"USD","delta":"-10","ts":t-100},
                     {"ccy":"USD","delta":"-10","ts":t-10}]
    case["trading"]=[{"ccy":"USD","delta":"10","ts":t-100},
                     {"ccy":"USD","delta":"10","ts":t-10}]
    case["truth_pairs"]=[[0,1],[1,0]]
    plan=v.freeze_calibration(tr,holdout_commitment=v.fixture_commitment(te))
    out=v.evaluate_holdout(tr,te,plan)
    assert not out["fixture_holdout_passed"]
    assert out["errors"]["transfer_false_pairs"]==out["errors"]["transfer_missed_pairs"]==2


@pytest.mark.parametrize("coin,cash,usd",[("SOL","10","1500"),("USDT","10","9.5"),("USD","-1","-1")])
def test_nonpure_component_has_overlapping_coverage_axes(archive,monkeypatch,coin,cash,usd):
    f,store=archive
    _set_balances(f,2000,[("USD",Decimal(usd))])
    f.overrides[a.BALANCE]=lambda _: httpx.Response(200,json={"code":"0","data":[{
        "uTime":str(f.now),"totalEq":usd,"details":[{"ccy":coin,"spotBal":"",
        "cashBal":cash,"eq":cash,"eqUsd":usd}]}]})
    populate(f,store)
    monkeypatch.setenv("OKX_ADVISOR_V25C3_VALIDATION","1")
    out=v.validate_archive(store,_both_spot_scopes(f),quotes(f.now,usdt="0.95"),allow_local_archive=True)
    cv=out["coverage"]
    assert cv["nonpure_components"]==cv["unknown_asset_components"]==cv["unverified_usd_valuation_components"]==1
    assert cv["negative_equity_components"]==int(Decimal(usd)<0)
    assert cv["stablecoin_components"]==int(coin in v.COINS)
    assert cv["asset_quote_coverage"]=="partial_or_unknown" and not out["real_nav_authorized"]


@pytest.mark.parametrize("quote_price",["0.95","1.02"])
def test_depeg_debt_does_not_gain_face_floor_valuation(quote_price):
    row={"origin":"fixture","role":"liability","ccy":"USDT","amount":"1"}
    out=v.collateral_report([row],quotes(usdt=quote_price),valuation_ms=T,cutoff_ms=T)
    assert out["roles"]["liability"]=={"valued_components":0,"uncovered_components":1,
        "observed_component_value_usd":None,"face_floor_component_value_usd":None}


@pytest.mark.parametrize("case",["observed_after_valuation","reverse_receipt","valuation_after_cutoff"])
def test_review_quote_causal_edges(case):
    q=quotes()
    valuation=cutoff=T
    if case=="observed_after_valuation":
        q[0].update(observed_ms=T+1,received_ms=T+2); cutoff=T+2
    elif case=="reverse_receipt": q[0]["received_ms"]=T-1
    else: valuation=T+1
    with pytest.raises(ValueError): v.stablecoin_report(q,valuation_ms=valuation,cutoff_ms=cutoff)


@pytest.mark.parametrize("case",["equity_mismatch","external","usd_spot"])
def test_review_archive_diagnostic_downgrade(archive,monkeypatch,case):
    f,store=archive
    _set_balances(f,0,[("USD",1000)])
    if case=="external": f.external=10
    elif case=="equity_mismatch":
        f.overrides[a.VALUATION]={"code":"0","data":[{"ts":str(f.now),"totalBal":"1001","details":{"funding":"0","trading":"1000"}}]}
    else:
        f.overrides[a.BALANCE]={"code":"0","data":[{"uTime":str(f.now),"totalEq":"1000","details":[
           {"ccy":"USD","eqUsd":"1000","eq":"1000","cashBal":"1000","spotBal":"1"}]}]}
    # one immutable archive row, avoid stale timestamp in overrides
    with f.adapter() as adapter: store.capture_hour(adapter)
    monkeypatch.setenv("OKX_ADVISOR_V25C3_VALIDATION","1")
    result=v.validate_archive(store,_both_spot_scopes(f),quotes(f.now),allow_local_archive=True)
    assert result["coverage"]["asset_quote_coverage"]=="partial_or_unknown"
    assert not result["real_nav_authorized"]
