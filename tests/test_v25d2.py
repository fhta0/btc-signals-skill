"""Offline evidence content, separate revocations and rollback regression."""
from copy import deepcopy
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
    pos={"instType":"SWAP","instId":"BTC-USDT-SWAP","posSide":"long","ccy":"USDT",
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
    now=[T//1000]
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
    with sqlite3.connect(store.path) as db: db.execute("UPDATE evidence_events SET payload='{}'")
    with pytest.raises(ValueError): open_store(anchor)


def test_expiry_and_clock_rollback(journal):
    store,gen,open_store,now,p,trust,keys=journal
    anchor=store.record_revocations(p["revocations"],expected_checkpoint=gen)["checkpoint"]
    anchor=store.record_candidate(p,expected_checkpoint=anchor)["checkpoint"]
    now[0]+=1
    audit=store.audit(expected_checkpoint=anchor)
    assert not audit["revocations_current"] and audit["current_candidates"]==0
    now[0]-=2
    with pytest.raises(ValueError): store.audit(expected_checkpoint=anchor)


def test_gates_checked_at_each_operation(journal,monkeypatch):
    store,gen,_,_,p,_,_=journal
    monkeypatch.delenv(e.LOCAL_GATE,raising=False)
    with pytest.raises(ValueError): store.record_revocations(p["revocations"],expected_checkpoint=gen)
    with pytest.raises(ValueError): store.audit(expected_checkpoint=gen)
