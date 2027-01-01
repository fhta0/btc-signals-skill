"""Offline evidence content, separate revocations and rollback regression."""
from copy import deepcopy
from contextlib import closing
from pathlib import Path
import sqlite3
import sys

import pytest
import httpx

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
from crypto_advisor import evidence_validation as e, evidence_journal as j, readiness as r, scheduler as q
from crypto_advisor.account_ledger import _digest
from crypto_advisor.contracts import canonical
from tests.test_v25d1 import candidate, h, T, _edit

KEYS=("mode","inventory","reconciliation","truth","certificate","revocations","quote_batch","cutoff_ms")


def _account(tag, *, funding="100", trading="900", debt="10", earn="20", classic="5"):
    from decimal import Decimal
    def plus(*values): return str(sum(map(Decimal,values)))
    def asset(n): return {"ccy":"USD","amount":n,"usd":n}
    def rows(n): return [asset(n)] if Decimal(n)>0 else []
    gross=plus(trading,debt)
    pos={"instType":"SWAP","instId":"BTC-USDT-SWAP","posSide":"net","ccy":"USDT",
         "pos":"1","notionalUsd":"100","upl":"2","markPx":"100"}
    projection={"valuation_ms":T,"trading_ms":T,"valuation":{"funding":funding,"trading":trading,"earn":earn,"classic":classic},
                "all_accounts_total":plus(funding,trading,earn,classic),"trading_equity":trading,
                "spot":[{"ccy":"USD","cashBal":trading,"eq":trading,"eqUsd":trading,"spotBal":None}],
                "funding":[{"ccy":"USD","bal":funding,"availBal":funding,"frozenBal":"0"}] if Decimal(funding)>0 else [],
                "positions":[pos]}
    dims={"funding":rows(funding),"trading":rows(gross),"earn":rows(earn),"classic":rows(classic),
          "liabilities":rows(debt),"collateral":rows("5"),"positions":[deepcopy(pos)],
          "settlement":[{"position_hash":_digest(pos),"ccy":"USDT"}],"cash_flows":[]}
    return {"scope_tag":tag,"projection":projection,"dimensions":dims}


def _sign_package(package,keys,*,error="0"):
    mode=package["mode"]
    primary=package["primary"]; ref=package["reference"]; roster=package["roster"]
    _edit(package,keys,"inventory",origin=mode["origin"],mode_hash=_digest(mode),
          snapshot_hash=_digest(primary),dimensions=e.dimension_manifest(primary,package["quote_batch"]))
    _edit(package,keys,"reconciliation",origin=mode["origin"],mode_hash=_digest(mode),
          snapshot_hash=_digest(primary),evidence_hash=_digest(ref),equity_error_usd=error)
    _edit(package,keys,"truth",origin=mode["origin"],mode_hash=_digest(mode),
          snapshot_hash=_digest(primary),evidence_hash=_digest(roster))
    _edit(package,keys,"certificate",origin=mode["origin"],
          evidence_hash=_digest({k:package[k] for k in ("mode","inventory","reconciliation","truth","quote_batch")}))
    _edit(package,keys,"revocations",origin=mode["origin"])


@pytest.fixture
def evidence(candidate):
    args,keys=candidate
    trust=args["trust"]
    package={k:args[k] for k in KEYS}
    tags=sorted([package["mode"]["scope_tag"],h("subaccount")])
    accounts=[_account(tag) for tag in tags]
    # Exact two-leg, cross-account transfer; no double-counted external flow.
    for idx,row in enumerate(accounts):
        n="5" if idx==0 else "-5"
        row["dimensions"]["cash_flows"]=[{"id":h("leg"+str(idx)),"kind":"internal",
            "transfer_id":h("two-leg"),"observed_ms":T-1,"ccy":"USD","amount":n,"usd":n}]
    common=dict(origin="fixture",scope_tag=package["mode"]["scope_tag"],valuation_ms=T,
                from_ms=T-3600*1000,available_ms=T,complete=True)
    package["primary"]=dict(common,source_hash=h("primary export"),accounts=accounts)
    package["reference"]=dict(common,source_hash=h("reference export"),accounts=deepcopy(accounts))
    package["roster"]={k:common[k] for k in ("origin","scope_tag","valuation_ms","available_ms","complete")}
    package["roster"].update(source_hash=h("roster statement"),accounts=tags)
    _sign_package(package,keys)
    return package,trust,keys


def test_default_local_gate_before_inspection(evidence,monkeypatch):
    p,trust,_=evidence
    monkeypatch.delenv(e.LOCAL_GATE,raising=False)
    monkeypatch.setattr(e,"verify_package",lambda *a,**kw:pytest.fail("validation before consent"))
    with pytest.raises(ValueError): e.validate_evidence(p,trust=trust,now_ms=T,allow_local=True)
    with pytest.raises(ValueError): j.EvidenceJournal("unread",scope_tag=p["mode"]["scope_tag"],origin="fixture",
        trust=trust,expected_checkpoint=h("fake"),allow_local=True)


def test_complete_evidence(evidence,monkeypatch):
    p,trust,_=evidence
    monkeypatch.setenv(e.LOCAL_GATE,"1")
    result=e.validate_evidence(p,trust=trust,now_ms=T,allow_local=True)
    assert result["status"]=="fixture_evidence_candidate" and result["accounts_checked"]==2
    assert result["dimensions_checked"]==11 and result["real_nav_authorized"] is False
    assert result["decision_status"]=="wait_for_data" and result["reconciliation_changed"] is False
    assert "scope_tag" not in canonical(result)


@pytest.mark.parametrize("bad",["missing_sub","roster_omits","duplicate_account","incomplete","missing_debt","excess_collateral",
    "unknown_asset","funding_disagrees","unknown_settlement","missing_position","flow_mismatch","flow_time","same_source",
    "reference_amount","false_error","mode_sub","future_export","missing_dimension","quote_mismatch","roster_duplicate",
    "reference_scope","projection_total","signed_dimension","over_cent","external_reclassified"])
def test_independent_content_gate(evidence,monkeypatch,bad):
    p,trust,keys=evidence
    monkeypatch.setenv(e.LOCAL_GATE,"1")
    row=p["primary"]["accounts"][0]; dims=row["dimensions"]
    if bad=="missing_sub": p["primary"]["accounts"].pop()
    elif bad=="roster_omits": p["roster"]["accounts"].pop()
    elif bad=="duplicate_account": p["primary"]["accounts"].append(deepcopy(row))
    elif bad=="incomplete": p["primary"]["complete"]=False
    elif bad=="missing_debt": dims["liabilities"]=[]
    elif bad=="excess_collateral": dims["collateral"][0].update(amount="10000",usd="10000")
    elif bad=="unknown_asset": dims["trading"][0]["ccy"]="BTC"
    elif bad=="funding_disagrees": dims["funding"][0].update(amount="101",usd="101")
    elif bad=="unknown_settlement": dims["settlement"][0]["ccy"]="USD"
    elif bad=="missing_position": dims["positions"]=[]
    elif bad=="flow_mismatch": dims["cash_flows"][0].update(amount="6",usd="6")
    elif bad=="flow_time": dims["cash_flows"][0]["observed_ms"]=T-2
    elif bad=="same_source": p["reference"]["source_hash"]=p["primary"]["source_hash"]
    elif bad=="reference_amount": p["reference"]["accounts"][0]["dimensions"]["collateral"][0].update(amount="6",usd="6")
    elif bad=="false_error": pass
    elif bad=="mode_sub": p["mode"]["account_role"]="subaccount"
    elif bad=="future_export": p["primary"]["available_ms"]=T+1
    elif bad=="missing_dimension": dims["earn"]=[]
    elif bad=="quote_mismatch": p["quote_batch"]["quotes"][0]["price"]="0.98"
    elif bad=="roster_duplicate": p["roster"]["accounts"].append(p["roster"]["accounts"][0])
    elif bad=="reference_scope": p["reference"]["scope_tag"]=h("other")
    elif bad=="projection_total": row["projection"]["all_accounts_total"]="9999"
    elif bad=="over_cent": p["reference"]["accounts"][0]["projection"]["all_accounts_total"]="1025.02"
    elif bad=="external_reclassified": dims["cash_flows"][0].update(kind="external",transfer_id=None)
    # Re-sign all affected envelopes: verifier must reject inconsistent underlying
    # evidence rather than simply relying on an invalid signature.
    _sign_package(p,keys,error="0.005" if bad=="false_error" else "0")
    if bad=="signed_dimension":
        ds=deepcopy(p["inventory"]["body"]["dimensions"]); ds["funding"]["evidence_hash"]=h("false proof")
        _edit(p,keys,"inventory",dimensions=ds)
        _edit(p,keys,"certificate",evidence_hash=_digest({k:p[k] for k in ("mode","inventory","reconciliation","truth","quote_batch")}))
    result=e.validate_evidence(p,trust=trust,now_ms=T,allow_local=True)
    assert result["status"]=="blocked" and result["real_nav_authorized"] is False


def test_cent_boundary_and_cancellation(evidence,monkeypatch):
    p,trust,keys=evidence; monkeypatch.setenv(e.LOCAL_GATE,"1")
    p["reference"]["accounts"][0]["projection"]["all_accounts_total"]="1025.01"
    _sign_package(p,keys,error="-0.01")
    assert e.validate_evidence(p,trust=trust,now_ms=T,allow_local=True)["status"]=="fixture_evidence_candidate"
    # Equal opposite errors must not net to zero and hide aggregate mismatch.
    p["reference"]["accounts"][1]["projection"]["all_accounts_total"]="1024.99"
    _sign_package(p,keys)
    assert e.validate_evidence(p,trust=trust,now_ms=T,allow_local=True)["status"]=="blocked"


def test_live_shaped_requires_independent_gate(evidence,monkeypatch):
    p,trust,keys=evidence; monkeypatch.setenv(e.LOCAL_GATE,"1")
    monkeypatch.delenv(e.LIVE_GATE,raising=False)
    p["mode"]["origin"]="okx"
    for k in ("primary","reference","roster"): p[k]["origin"]="okx"
    p["quote_batch"]["origin"]="public_trade"
    for row in p["quote_batch"]["quotes"]: row["origin"]="public_trade"
    _sign_package(p,keys)
    assert e.validate_evidence(p,trust=trust,now_ms=T,allow_local=True,allow_live=True)["status"]=="blocked"
    monkeypatch.setenv(e.LIVE_GATE,"1")
    assert e.validate_evidence(p,trust=trust,now_ms=T,allow_local=True)["status"]=="blocked"
    result=e.validate_evidence(p,trust=trust,now_ms=T,allow_local=True,allow_live=True)
    assert result["status"]=="signed_evidence_candidate_only" and result["real_nav_authorized"] is False


@pytest.fixture
def journal(tmp_path,evidence,monkeypatch):
    p,trust,keys=evidence
    monkeypatch.setenv(e.LOCAL_GATE,"1")
    directory=tmp_path/"private";directory.mkdir(mode=0o700)
    cfg=directory/q.CONFIG_NAME;cfg.write_text("{}",encoding="utf-8");cfg.chmod(0o600)
    now=[T]
    params=dict(scope_tag=p["mode"]["scope_tag"],origin="fixture",trust=trust)
    genesis=j.initial_checkpoint(**params)
    def open_store(checkpoint,create=False):
        return j.EvidenceJournal(directory,**params,expected_checkpoint=checkpoint,allow_local=True,
            create=create,clock=lambda:now[0])
    return open_store(genesis,True),genesis,open_store,now,p,trust,keys


def test_journal_candidate_and_revocation(journal):
    store,gen,open_store,now,p,trust,keys=journal
    with pytest.raises(ValueError): store.record_candidate(p,expected_checkpoint=gen)
    first=store.record_revocations(p["revocations"],expected_checkpoint=gen)["checkpoint"]
    assert store.record_revocations(p["revocations"],expected_checkpoint=first)["checkpoint"]==first
    anchor=store.record_candidate(p,expected_checkpoint=first)["checkpoint"]
    assert store.audit(expected_checkpoint=anchor)["current_candidates"]==1
    assert open_store(anchor).audit(expected_checkpoint=anchor)["candidates"]==1
    with pytest.raises(ValueError): open_store(first)
    with pytest.raises(ValueError): store.record_candidate(p,expected_checkpoint=anchor)
    _edit(p,keys,"revocations",sequence=1,revoked_serials=[p["certificate"]["body"]["serial"]])
    anchor2=store.record_revocations(p["revocations"],expected_checkpoint=anchor)["checkpoint"]
    out=open_store(anchor2).audit(expected_checkpoint=anchor2)
    assert out["current_candidates"]==0 and out["candidates"]==1 and out["real_nav_authorized"] is False
    with pytest.raises(ValueError): store.audit(expected_checkpoint=anchor)


@pytest.mark.parametrize("bad",["lower","equivocate","remove","old_available","wrong_issuer","wrong_scope","expired","future"])
def test_monotonic_revocation(journal,bad):
    store,gen,open_store,now,p,trust,keys=journal
    serial=h("revoked")
    initial=deepcopy(p["revocations"])
    _edit(p,keys,"revocations",sequence=2,revoked_serials=[serial],available_ms=T,expires_ms=T+10000)
    anchor=store.record_revocations(p["revocations"],expected_checkpoint=gen)["checkpoint"]
    if bad=="lower": _edit(p,keys,"revocations",sequence=1)
    elif bad=="equivocate": _edit(p,keys,"revocations",expires_ms=T+20000)
    elif bad=="remove": _edit(p,keys,"revocations",sequence=3,revoked_serials=[])
    elif bad=="old_available": _edit(p,keys,"revocations",sequence=3,available_ms=T-1)
    elif bad=="wrong_issuer": _edit(p,keys,"revocations",sequence=3,certificate_key=h("other issuer"))
    elif bad=="wrong_scope": _edit(p,keys,"revocations",sequence=3,scope_tag=h("other"))
    elif bad=="expired": _edit(p,keys,"revocations",sequence=3,expires_ms=T)
    elif bad=="future": _edit(p,keys,"revocations",sequence=3,available_ms=T+1)
    with pytest.raises(ValueError): store.record_revocations(p["revocations"],expected_checkpoint=anchor)
    assert open_store(anchor).audit(expected_checkpoint=anchor)["records"]==1


def test_whole_db_rollback_is_rejected(journal):
    store,gen,open_store,now,p,trust,keys=journal
    prior=store.path.read_bytes()
    anchor=store.record_revocations(p["revocations"],expected_checkpoint=gen)["checkpoint"]
    store.path.write_bytes(prior)
    with pytest.raises(ValueError): open_store(anchor)


def test_tamper_and_read_has_no_write(journal):
    store,gen,open_store,now,p,trust,keys=journal
    anchor=store.record_revocations(p["revocations"],expected_checkpoint=gen)["checkpoint"]
    before=store.path.read_bytes()
    assert store.audit(expected_checkpoint=anchor)["revocations_current"]
    assert store.path.read_bytes()==before
    with closing(sqlite3.connect(store.path)) as db, db: db.execute("UPDATE evidence_events SET payload='{}'")
    with pytest.raises(ValueError): open_store(anchor)


def test_expiry_and_clock_rollback(journal):
    store,gen,open_store,now,p,trust,keys=journal
    anchor=store.record_revocations(p["revocations"],expected_checkpoint=gen)["checkpoint"]
    anchor=store.record_candidate(p,expected_checkpoint=anchor)["checkpoint"]
    now[0]+=1000
    audit=store.audit(expected_checkpoint=anchor)
    assert not audit["revocations_current"] and audit["current_candidates"]==0
    now[0]-=2000
    with pytest.raises(ValueError): store.audit(expected_checkpoint=anchor)


def test_gates_checked_at_each_operation(journal,monkeypatch):
    store,gen,_,_,p,_,_=journal
    monkeypatch.delenv(e.LOCAL_GATE,raising=False)
    with pytest.raises(ValueError): store.record_revocations(p["revocations"],expected_checkpoint=gen)
    with pytest.raises(ValueError): store.audit(expected_checkpoint=gen)


def _both(p):
    return (p["primary"]["accounts"][0],p["reference"]["accounts"][0])


def _verify(p,trust,monkeypatch,now=T):
    monkeypatch.setenv(e.LOCAL_GATE,"1")
    return e.validate_evidence(p,trust=trust,now_ms=now,allow_local=True)["status"]


def _stable(p,coin,case):
    # Funding provides explicit units and exchange-book valuation. Gross
    # trading balances, liabilities and collateral independently exercise
    # stablecoin dimensions without changing the existing equity total.
    amount,book,mark=("0.04","0.04","0.04") if case=="rounding" else ("1000","1000","1000.25")
    prices=("0.9999","0.9999") if case=="rounding" else ("1.0002","1.0003")
    for k,row in enumerate(x for x in p["quote_batch"]["quotes"] if x["pair"]==coin+"-USD"):
        row["price"]=prices[k]
    for row in _both(p):
        proj=row["projection"]; dims=row["dimensions"]
        proj["funding"]=[dict(ccy=coin,bal=amount,availBal=amount,frozenBal="0")]
        proj["valuation"]["funding"]=book
        proj["all_accounts_total"]="925.04" if case=="rounding" else "1925"
        dims["funding"]=[dict(ccy=coin,amount=amount,usd=book,market_usd=mark)]
        if case=="mixed":
            # 910 gross - 10 liabilities = 900 book, market marks diverge.
            proj["spot"]=[dict(ccy=coin,cashBal="900",eq="900",eqUsd="900",spotBal=None)]
            dims["trading"]=[dict(ccy=coin,amount="910",usd="910",market_usd="910.2275")]
            dims["liabilities"]=[dict(ccy=coin,amount="10",usd="10",market_usd="10.0025")]
            dims["collateral"]=[dict(ccy=coin,amount="5",usd="5",market_usd="5.00125")]
    return amount,book,mark


@pytest.mark.parametrize("coin",["USDT","USDC"])
@pytest.mark.parametrize("case",["rounding","mixed","outside_band","missing_market","wrong_book","depeg","wrong_net_book","collateral_market"])
def test_stablecoin_independent_market_and_book(evidence,monkeypatch,coin,case):
    p,trust,keys=evidence
    _stable(p,coin,"rounding" if case=="rounding" else "mixed")
    for row in _both(p):
        dim=row["dimensions"]
        if case=="outside_band": dim["funding"][0]["market_usd"]="1001"
        elif case=="missing_market": del dim["funding"][0]["market_usd"]
        elif case=="wrong_book":
            # Signed statements match but book conversion itself is abnormal.
            dim["funding"][0]["usd"]="1200"
            row["projection"]["valuation"]["funding"]="1200"
            row["projection"]["all_accounts_total"]="2125"
        elif case=="wrong_net_book": dim["trading"][0]["usd"]="910.02"
    if case=="depeg":
        for quote in p["quote_batch"]["quotes"]:
            if quote["pair"]==coin+"-USD": quote["price"]="0.98"
    if case=="collateral_market":
        # Both marks individually valid within rounding bands, but a pledged
        # amount cannot round to a value inconsistent with the gross subset.
        for row in _both(p):
            row["dimensions"]["trading"][0]["market_usd"]="910.172" # exactly lower quote-band rounding boundary
            row["dimensions"]["collateral"][0]["market_usd"]="5.011"
    _sign_package(p,keys)
    expected="fixture_evidence_candidate" if case in ("rounding","mixed") else "blocked"
    assert _verify(p,trust,monkeypatch)==expected


@pytest.mark.parametrize("value,expected",[("6666.67",True),("6666.66",True),("6666.68",False),("6666.65",False)])
def test_non_usd_partial_collateral(evidence,monkeypatch,value,expected):
    p,trust,keys=evidence
    for row in _both(p):
        proj=row["projection"]; dims=row["dimensions"]
        proj["spot"]=[dict(ccy="BTC",cashBal="0.3",eq="0.3",eqUsd="20000",spotBal=None)]
        proj["trading_equity"]="20000";proj["valuation"]["trading"]="20000";proj["all_accounts_total"]="20125"
        dims["trading"]=[dict(ccy="BTC",amount="0.3",usd="20000")]
        dims["liabilities"]=[]
        dims["collateral"]=[dict(ccy="BTC",amount="0.1",usd=value)]
    _sign_package(p,keys)
    assert (_verify(p,trust,monkeypatch)=="fixture_evidence_candidate")==expected


@pytest.mark.parametrize("level,mode,side,expected",[
    ("1","","net",False),("1","net_mode","net",False),("2","net_mode","long",False),
    ("2","long_short_mode","net",False),("2","long_short_mode","long",True),
    ("2","long_short_mode","short",True),("2","net_mode","net",True),("1","","empty",True)])
def test_master_position_mode(evidence,monkeypatch,level,mode,side,expected):
    p,trust,keys=evidence
    p["mode"].update(account_mode=level,position_mode=mode)
    for k in ("primary","reference"):
        row=next(x for x in p[k]["accounts"] if x["scope_tag"]==p["mode"]["scope_tag"])
        pos=row["projection"]["positions"]; dims=row["dimensions"]
        if side=="empty":
            pos.clear();dims["positions"]=[];dims["settlement"]=[]
        else:
            pos[0]["posSide"]=side
            dims["positions"]=deepcopy(pos)
            dims["settlement"]=[dict(position_hash=_digest(pos[0]),ccy=pos[0]["ccy"])]
    _sign_package(p,keys)
    assert (_verify(p,trust,monkeypatch)=="fixture_evidence_candidate")==expected


@pytest.mark.parametrize("bad",["100.00","+100","1e2","0100","-0"])
@pytest.mark.parametrize("target",["amount","usd","cash_flow"])
def test_noncanonical_values_never_sign_or_validate(evidence,monkeypatch,bad,target):
    p,trust,keys=evidence
    # Force equivalent spellings into both independently signed manifests.
    # The public digest helper rejects before hashing; emulate a malicious
    # signer bypassing that helper and verify the actual data gate too.
    ds=deepcopy(p["inventory"]["body"]["dimensions"])
    for row in _both(p):
        if target=="cash_flow":
            flow=row["dimensions"]["cash_flows"][0]
            prefix="-" if flow["amount"].startswith("-") else ""
            flow["amount"]={"100.00":prefix+"5.00","+100":prefix+"5.0" if prefix else "+5",
                            "1e2":prefix+"5e0","0100":prefix+"05","-0":"-0"}[bad]
        else: row["dimensions"]["funding"][0][target]=bad
    with pytest.raises(ValueError): e.dimension_manifest(p["primary"],p["quote_batch"])
    dim="cash_flows" if target=="cash_flow" else "funding"
    rows=[{"scope_tag":x["scope_tag"],"rows":x["dimensions"][dim]} for x in p["primary"]["accounts"]]
    ds[dim]["evidence_hash"]=_digest({"version":e.VERSION,"dimension":dim,"valuation_ms":T,"accounts":rows})
    with monkeypatch.context() as mp:
        mp.setattr(e,"dimension_manifest",lambda *a:ds)
        _sign_package(p,keys)
    assert _verify(p,trust,monkeypatch)=="blocked"


@pytest.mark.parametrize("case",["left","future","too_long","external","external_id","collision"])
def test_cashflow_windows_and_transfer_identity(evidence,monkeypatch,case):
    p,trust,keys=evidence
    for k in ("primary","reference"):
        m=p[k]
        if case=="too_long": m["from_ms"]=T-2*3600*1000-1
        for idx,row in enumerate(m["accounts"]):
            flows=row["dimensions"]["cash_flows"]
            f=flows[0]
            if case=="left": f["observed_ms"]=m["from_ms"]
            elif case=="future": f["observed_ms"]=T+1
            elif case in ("external","external_id"): f.update(kind="external",transfer_id=None if case=="external" else h("forbidden"))
            elif case=="collision":
                flows.append(dict(f,id=h("extra"+str(idx))))
                flows.sort(key=lambda x:x["id"])
    _sign_package(p,keys)
    assert (_verify(p,trust,monkeypatch)=="fixture_evidence_candidate")==(case=="external")


@pytest.mark.parametrize("which",["primary","reference","roster"])
def test_statement_cannot_postdate_its_signature(evidence,monkeypatch,which):
    p,trust,keys=evidence
    p["cutoff_ms"]=T+2
    p[which]["available_ms"]=T+1
    _sign_package(p,keys)
    _edit(p,keys,"certificate",cutoff_ms=T+2,available_ms=T+2,issued_ms=T+2)
    _edit(p,keys,"revocations",available_ms=T+2)
    # All V2.5d-1.1 signatures/ages valid; only the concrete statement is late.
    assert r.evaluate_readiness(**{k:p[k] for k in KEYS},trust=trust,now_ms=T+2)["status"]=="fixture_candidate"
    assert _verify(p,trust,monkeypatch,T+2)=="blocked"


@pytest.mark.parametrize("which",["accounts","rows","projection","package"])
def test_concrete_bounds_and_non_total_projection(evidence,monkeypatch,which):
    p,trust,keys=evidence
    if which=="package":
        p["primary"]["source_hash"]="x"*e.MAX_PACKAGE
        monkeypatch.setattr(r,"evaluate_readiness",lambda **kw:pytest.fail("size gate must precede signature verification"))
    elif which=="accounts":
        for k in ("primary","reference"):
            rows=p[k]["accounts"]
            for i in range(e.MAX_ACCOUNTS-1):
                new=_account(h("bounded"+str(i)));rows.append(new)
            rows.sort(key=lambda x:x["scope_tag"])
        p["roster"]["accounts"]=[x["scope_tag"] for x in p["primary"]["accounts"]]
        _sign_package(p,keys)
    elif which=="rows":
        for row in _both(p):
            row["dimensions"]["earn"]=[dict(ccy=f"C{i:03}",amount="1",usd="1") for i in range(e.MAX_ROWS)]
            row["projection"]["valuation"]["earn"]=str(e.MAX_ROWS)
            row["projection"]["all_accounts_total"]=str(1005+e.MAX_ROWS)
        _sign_package(p,keys)
        assert _verify(p,trust,monkeypatch)=="fixture_evidence_candidate"
        for row in _both(p):
            row["dimensions"]["earn"].append(dict(ccy=f"C{e.MAX_ROWS:03}",amount="1",usd="1"))
            row["projection"]["valuation"]["earn"]=str(e.MAX_ROWS+1)
            row["projection"]["all_accounts_total"]=str(1006+e.MAX_ROWS)
        _sign_package(p,keys)
    elif which=="projection":
        # cashBal can legitimately differ from equity, but two reference
        # projections must match even if their dimension data is identical.
        p["reference"]["accounts"][0]["projection"]["spot"][0]["cashBal"]="899"
        _sign_package(p,keys)
    assert _verify(p,trust,monkeypatch)=="blocked"


def test_old_dimension_protocol_is_rejected(evidence,monkeypatch):
    p,trust,keys=evidence
    ds=deepcopy(p["inventory"]["body"]["dimensions"])
    data=[{"scope_tag":x["scope_tag"],"rows":x["dimensions"]["funding"]} for x in p["primary"]["accounts"]]
    ds["funding"]["evidence_hash"]=_digest({"dimension":"funding","valuation_ms":T,"accounts":data})
    _edit(p,keys,"inventory",dimensions=ds)
    _edit(p,keys,"certificate",evidence_hash=_digest({k:p[k] for k in ("mode","inventory","reconciliation","truth","quote_batch")}))
    assert _verify(p,trust,monkeypatch)=="blocked"


def test_live_journal_gate_and_trusted_clock(journal,monkeypatch):
    store,_,_,_,p,trust,keys=journal
    params=dict(scope_tag=p["mode"]["scope_tag"],origin="okx",trust=trust)
    gen=j.initial_checkpoint(**params)
    directory=store.directory
    monkeypatch.delenv(e.LIVE_GATE,raising=False)
    with pytest.raises(ValueError): j.EvidenceJournal(directory,**params,expected_checkpoint=gen,allow_local=True,allow_live=True,create=True)
    monkeypatch.setenv(e.LIVE_GATE,"1")
    with pytest.raises(ValueError): j.EvidenceJournal(directory,**params,expected_checkpoint=gen,allow_local=True,create=True)
    with pytest.raises(ValueError): j.EvidenceJournal(directory,**params,expected_checkpoint=gen,allow_local=True,allow_live=True,create=True,clock=lambda:T)
    # A separate fixture-only directory exercises live-shaped gate + default
    # host clock deterministically; patch the clock source, never use network.
    live=directory.parent/"live-private";live.mkdir(mode=0o700)
    cfg=live/q.CONFIG_NAME;cfg.write_text("{}",encoding="utf-8");cfg.chmod(0o600)
    now=[T+200]
    monkeypatch.setattr(j.time,"time_ns",lambda:now[0]*1_000_000)
    p["mode"]["origin"]="okx"
    for k in ("primary","reference","roster"): p[k]["origin"]="okx"
    p["quote_batch"]["origin"]="public_trade"
    for row in p["quote_batch"]["quotes"]: row["origin"]="public_trade"
    _sign_package(p,keys)
    _edit(p,keys,"revocations",available_ms=T+200)
    s=j.EvidenceJournal(live,**params,expected_checkpoint=gen,allow_local=True,allow_live=True,create=True)
    anchor=s.record_revocations(p["revocations"],expected_checkpoint=gen)["checkpoint"]
    anchor=s.record_candidate(p,expected_checkpoint=anchor)["checkpoint"]
    now[0]=T+499
    assert s.audit(expected_checkpoint=anchor)["current_candidates"]==1
    now[0]=T+500
    assert s.audit(expected_checkpoint=anchor)["current_candidates"]==0
    monkeypatch.delenv(e.LIVE_GATE)
    with pytest.raises(ValueError): s.audit(expected_checkpoint=anchor)


def test_millisecond_revocation_and_candidate_expiry(journal):
    s,gen,open_store,now,p,trust,keys=journal
    _edit(p,keys,"revocations",available_ms=T+200,expires_ms=T+900)
    _edit(p,keys,"certificate",expires_ms=T+500)
    now[0]=T+199
    with pytest.raises(ValueError): s.record_revocations(p["revocations"],expected_checkpoint=gen)
    now[0]=T+200
    anchor=s.record_revocations(p["revocations"],expected_checkpoint=gen)["checkpoint"]
    now[0]=T+500
    with pytest.raises(ValueError): s.record_candidate(p,expected_checkpoint=anchor)
    # Previous rejected write leaves watermark/checkpoint unchanged.
    now[0]=T+499
    anchor=s.record_candidate(p,expected_checkpoint=anchor)["checkpoint"]
    assert open_store(anchor).audit(expected_checkpoint=anchor)["current_candidates"]==1
    now[0]=T+498
    with pytest.raises(ValueError): s.audit(expected_checkpoint=anchor)
    now[0]=T+500
    assert s.audit(expected_checkpoint=anchor)["current_candidates"]==0
    now[0]=T+900
    with pytest.raises(ValueError): s.record_revocations(p["revocations"],expected_checkpoint=anchor)
    assert not s.audit(expected_checkpoint=anchor)["revocations_current"]


def test_revocation_refresh_extends_current_candidate_not_certificate(journal):
    s,gen,open_store,now,p,trust,keys=journal
    _edit(p,keys,"certificate",expires_ms=T+r.MAX_CERT_AGE)
    _edit(p,keys,"revocations",expires_ms=T+r.MAX_REVOCATION_AGE)
    anchor=s.record_revocations(p["revocations"],expected_checkpoint=gen)["checkpoint"]
    anchor=s.record_candidate(p,expected_checkpoint=anchor)["checkpoint"]
    now[0]=T+r.MAX_REVOCATION_AGE
    assert not s.audit(expected_checkpoint=anchor)["revocations_current"]
    _edit(p,keys,"revocations",sequence=1,available_ms=now[0],expires_ms=now[0]+r.MAX_REVOCATION_AGE)
    anchor=s.record_revocations(p["revocations"],expected_checkpoint=anchor)["checkpoint"]
    assert open_store(anchor).audit(expected_checkpoint=anchor)["current_candidates"]==1
    now[0]=T+r.MAX_CERT_AGE-1
    _edit(p,keys,"revocations",sequence=2,available_ms=now[0],expires_ms=now[0]+r.MAX_REVOCATION_AGE)
    anchor=s.record_revocations(p["revocations"],expected_checkpoint=anchor)["checkpoint"]
    now[0]+=1
    assert s.audit(expected_checkpoint=anchor)["current_candidates"]==0


def test_event_capacity_fail_closed(journal):
    s,gen,open_store,now,p,trust,keys=journal
    assert j.MAX_EVENTS==128
    anchor=gen
    for n in range(j.MAX_EVENTS):
        _edit(p,keys,"revocations",sequence=n)
        anchor=s.record_revocations(p["revocations"],expected_checkpoint=anchor)["checkpoint"]
    before=s.path.read_bytes()
    _edit(p,keys,"revocations",sequence=j.MAX_EVENTS)
    with pytest.raises(ValueError): s.record_revocations(p["revocations"],expected_checkpoint=anchor)
    assert s.path.read_bytes()==before
    assert open_store(anchor).audit(expected_checkpoint=anchor)["records"]==j.MAX_EVENTS


def test_byte_capacity_inclusive_boundary(journal,monkeypatch):
    s,gen,open_store,now,p,trust,keys=journal
    assert j.MAX_BYTES==8_000_000
    # Use exact serialized event size as a reduced budget to test the same
    # comparison without filling megabytes in every platform's CI.
    limit=len(canonical(dict(kind="revocation",at=T,value=p["revocations"])))
    monkeypatch.setattr(j,"MAX_BYTES",limit)
    anchor=s.record_revocations(p["revocations"],expected_checkpoint=gen)["checkpoint"]
    before=s.path.read_bytes()
    _edit(p,keys,"revocations",sequence=1)
    with pytest.raises(ValueError): s.record_revocations(p["revocations"],expected_checkpoint=anchor)
    assert s.path.read_bytes()==before
    assert open_store(anchor).audit(expected_checkpoint=anchor)["records"]==1


def test_market_mark_bound_to_independent_statement(evidence,monkeypatch):
    p,trust,keys=evidence
    _stable(p,"USDT","mixed")
    p["reference"]["accounts"][0]["dimensions"]["funding"][0]["market_usd"]="1000.26"
    _sign_package(p,keys)
    assert _verify(p,trust,monkeypatch)=="blocked"


def test_old_seconds_journal_not_reinterpreted(journal):
    s,gen,open_store,now,p,trust,keys=journal
    anchor=s.record_revocations(p["revocations"],expected_checkpoint=gen)["checkpoint"]
    with closing(sqlite3.connect(s.path)) as db, db:
        db.execute("UPDATE meta SET version='2.5d2.0',last_clock=?",(T//1000,))
    with pytest.raises(ValueError): open_store(anchor)


@pytest.mark.parametrize("coin,asset_units,asset_usd,debt_units,debt_usd,net_units,net_usd,expected",[
    ("BTC","1","50000","2","20000","-1","30000",False),
    ("BTC","1","50000","1","49999","0","1",False),
    ("BTC","1","50000","2","100000","-1","-50000",True),
    ("BTC","0.000001","0.05","1","50000","-0.999999","-49999.95",True),
    ("USDT","100000","100990","100500","99505","-500","1485",False),
    ("USDT","1000","1000","1001","1001","-1","-1",True),
])
def test_same_currency_asset_debt_price_and_sign(evidence,monkeypatch,coin,asset_units,asset_usd,debt_units,debt_usd,net_units,net_usd,expected):
    from decimal import Decimal
    p,trust,keys=evidence
    for row in _both(p):
        proj=row["projection"];dims=row["dimensions"]
        proj["spot"]=[dict(ccy=coin,cashBal=net_units,eq=net_units,eqUsd=net_usd,spotBal=None)]
        proj["trading_equity"]=net_usd;proj["valuation"]["trading"]=net_usd
        proj["all_accounts_total"]=str(Decimal(125)+Decimal(net_usd))
        dims["trading"]=[dict(ccy=coin,amount=asset_units,usd=asset_usd)]
        dims["liabilities"]=[dict(ccy=coin,amount=debt_units,usd=debt_usd)]
        dims["collateral"]=[]
        if coin=="USDT":
            dims["trading"][0]["market_usd"]=asset_units
            dims["liabilities"][0]["market_usd"]=debt_units
    _sign_package(p,keys)
    assert (_verify(p,trust,monkeypatch)=="fixture_evidence_candidate")==expected


@pytest.mark.parametrize("field",["pos","notionalUsd","upl","markPx","market_usd","flow_usd"])
def test_pre_sign_all_numeric_fields(evidence,field):
    p,trust,keys=evidence
    row=p["primary"]["accounts"][0]
    if field=="market_usd":
        _stable(p,"USDT","mixed")
        row["dimensions"]["funding"][0]["market_usd"]="1000.250"
    elif field=="flow_usd":
        flow=row["dimensions"]["cash_flows"][0]
        flow["usd"]+=".0"
    else:
        pos=row["dimensions"]["positions"][0]
        pos[field]+=".0"
    with pytest.raises(ValueError): e.dimension_manifest(p["primary"],p["quote_batch"])


def test_stablecoin_gross_debt_market_price_compatibility(evidence,monkeypatch):
    p,trust,keys=evidence
    for row in p["quote_batch"]["quotes"]:
        if row["pair"]=="USDT-USD" and row["source"]==e.SOURCES[1]: row["price"]="1.001"
    for row in _both(p):
        proj=row["projection"];dims=row["dimensions"]
        proj["spot"]=[dict(ccy="USDT",cashBal="-500",eq="-500",eqUsd="-500",spotBal=None)]
        proj["trading_equity"]="-500";proj["valuation"]["trading"]="-500";proj["all_accounts_total"]="-375"
        dims["trading"]=[dict(ccy="USDT",amount="100000",usd="100000",market_usd="100000")]
        dims["liabilities"]=[dict(ccy="USDT",amount="100500",usd="100500",market_usd="100500")]
        dims["collateral"]=[]
    _sign_package(p,keys)
    assert _verify(p,trust,monkeypatch)=="fixture_evidence_candidate"
    for row in _both(p): row["dimensions"]["liabilities"][0]["market_usd"]="100600.5"
    _sign_package(p,keys)
    assert _verify(p,trust,monkeypatch)=="blocked"
