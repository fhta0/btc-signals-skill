"""Offline direct quote schemas, account mode and signed evidence regressions."""
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
import sys

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
from crypto_advisor import public_quotes as q, readiness as r, account_readonly as a
from crypto_advisor.account_ledger import _digest
from crypto_advisor.contracts import canonical
from tests.test_v25c1 import CONF, Fixture, START, M

T=START*M


def test_default_gates(monkeypatch):
    monkeypatch.delenv(q.GATE,raising=False)
    monkeypatch.delenv(r.GATE,raising=False)
    monkeypatch.setattr(httpx,"HTTPTransport",lambda **kw:pytest.fail("network"))
    for flag in (False,True,1,"1"):
        with pytest.raises(ValueError): q.collect_quotes(allow_public=flag)
        with pytest.raises(ValueError): r.inspect_mode(key=b"x"*32,allow_private=flag)


@pytest.mark.parametrize("bad", [None,"missing","stale","depeg","future","redirect","duplicate","wrong_pair","oversize"])
def test_direct_quotes(bad):
    requests=[]
    def handle(req):
        requests.append(req)
        assert req.method=="GET" and "authorization" not in req.headers and "ok-access-key" not in req.headers
        if req.url.host=="api.kraken.com":
            pair=req.url.params["pair"]
            assert req.url.path=="/0/public/Trades" and req.url.params["count"]=="1"
            if pair=="USDTUSD":
                if bad=="missing": return httpx.Response(404)
                if bad=="redirect": return httpx.Response(302,headers={"Location":"https://example.org"})
                if bad=="duplicate": return httpx.Response(200,content=b'{"error":[],"error":[]}')
                if bad=="oversize": return httpx.Response(200,content=b"x"*(q.MAX_BODY+1))
                if bad=="wrong_pair": pair="BTCUSD"
            t=T//1000+(-61 if bad=="stale" and pair=="USDTUSD" else 1 if bad=="future" and pair=="USDTUSD" else 0)
            price="0.98" if bad=="depeg" and pair=="USDTUSD" else "1"
            return httpx.Response(200,json={"error":[],"result":{pair:[[price,"1",t,"b","l","",1]],"last":"1"}})
        assert req.url.host=="api.gemini.com" and req.url.path in ("/v1/trades/usdtusd","/v1/trades/usdcusd")
        return httpx.Response(200,json=[{"timestampms":T,"price":"1"}])
    out=q.collect_quotes(transport=httpx.MockTransport(handle),clock=lambda:T)
    assert len(requests)==4 and out["origin"]=="fixture"
    report=q.quote_report(out,valuation_ms=T)
    assert report["stablecoins"]=={"USDT":"normal" if bad is None else "depeg" if bad=="depeg" else "unknown","USDC":"normal"}
    assert report["real_nav_authorized"] is False
    out["origin"]="public_trade"
    with pytest.raises(ValueError): q.quote_report(out,valuation_ms=T)


@pytest.mark.parametrize("field,value",[("perm","read_only,trade"),("acctLv","5"),("posMode","unknown"),("autoLoan","false"),("mainUid",""),("perm","withdraw")])
def test_mode_rejects_invalid(field,value):
    f=Fixture()
    data={"perm":"read_only","uid":f.uid,"mainUid":f.uid,"acctLv":"2","posMode":"net_mode","autoLoan":False}
    data[field]=value
    f.overrides[a.CONFIG]={"code":"0","data":[data]}
    with pytest.raises(ValueError):
        r.inspect_mode(key=b"x"*32,config=CONF,transport=httpx.MockTransport(f.handle),clock=lambda:T)
    assert len(f.requests)==1


@pytest.mark.parametrize("level",["1","2","3","4"])
def test_mode_minimal(level):
    f=Fixture()
    f.overrides[a.CONFIG]={"code":"0","data":[{"perm":"read_only","uid":f.uid,"mainUid":f.uid,
        "acctLv":level,"posMode":"net_mode","autoLoan":False,"raw":"SENSITIVE_RAW_SENTINEL"}]}
    out=r.inspect_mode(key=b"x"*32,config=CONF,transport=httpx.MockTransport(f.handle),clock=lambda:T)
    assert out["account_role"]=="master" and out["account_mode"]==level and out["origin"]=="fixture"
    assert f.uid not in canonical(out) and "SENSITIVE" not in canonical(out)
    assert len(f.requests)==1


def h(s): return sha256(s.encode()).hexdigest()


@pytest.fixture
def candidate():
    keys={role:Ed25519PrivateKey.generate() for role in r.LABELS}
    trust={role:key.public_key().public_bytes_raw().hex() for role,key in keys.items()}
    mode=dict(version=r.VERSION,origin="fixture",scope_tag=h("scope"),account_mode="2",position_mode="net_mode",
              auto_borrow=False,account_role="master",read_only=True,received_ms=T)
    def sign(role,**values):
        body=dict(version=r.VERSION,role=role,origin=mode["origin"],scope_tag=mode["scope_tag"],
                  available_ms=T,**values)
        return dict(body=body,signature=keys[role].sign(canonical(body).encode()).hex())
    quote_batch={"origin":"fixture","cutoff_ms":T,"quotes":[dict(origin="fixture",source=source,pair=coin+"-USD",
        price="1",observed_ms=T,received_ms=T) for source in q.SOURCES for coin in q.COINS]}
    dims={d:dict(status="verified_empty",evidence_hash=h(d)) for d in r.DIMENSIONS}
    dims["stablecoin_quotes"]=dict(status="complete",evidence_hash=_digest(quote_batch))
    i=sign("inventory",snapshot_hash=h("snapshot"),valuation_ms=T,dimensions=dims)
    recon=sign("reconciliation",snapshot_hash=h("snapshot"),evidence_hash=h("recon"),equity_error_usd="0.01",transfer_error_ms=0)
    t=sign("ground_truth",snapshot_hash=h("snapshot"),evidence_hash=h("truth"),split_hash=h("split"),label="verified")
    c=sign("certificate",serial=h("cert"),evidence_hash=_digest(dict(mode=mode,inventory=i,reconciliation=recon,truth=t,quote_batch=quote_batch)),
           issued_ms=T,expires_ms=T+1000)
    v=sign("revocations",expires_ms=T+500,revoked_serials=[])
    return dict(mode=mode,inventory=i,reconciliation=recon,truth=t,certificate=c,revocations=v,
                trust=trust,quote_batch=quote_batch,cutoff_ms=T,now_ms=T),keys


def test_valid_candidate_never_nav(candidate):
    args,_=candidate
    result=r.evaluate_readiness(**args)
    assert result["status"]=="fixture_candidate" and result["real_nav_authorized"] is False
    assert result["decision_status"]=="wait_for_data"


@pytest.mark.parametrize("bad",["expired","revocation_expired","revoked","tamper","missing_dimension","duplicate_key","wrong_scope",
                              "future_label","loose_equity","loose_transfer","wrong_snapshot","same_evidence","unverified","bad_mode","depeg","mixed_quotes"])
def test_candidate_fail_closed(candidate,bad):
    args,keys=candidate
    def edit(role,**changes):
        env=args[role]
        env["body"].update(changes)
        env["signature"]=keys[env["body"]["role"]].sign(canonical(env["body"]).encode()).hex()
    if bad=="expired": args["now_ms"]=T+1000
    elif bad=="revocation_expired": args["now_ms"]=T+500
    elif bad=="revoked": edit("revocations",revoked_serials=[h("cert")])
    elif bad=="tamper": args["truth"]["body"]["label"]="tampered"
    elif bad=="duplicate_key": args["trust"]["ground_truth"]=args["trust"]["inventory"]
    elif bad=="wrong_scope": edit("truth",scope_tag=h("other"))
    elif bad=="future_label": edit("truth",available_ms=T+1)
    elif bad=="loose_equity": edit("reconciliation",equity_error_usd="0.0101")
    elif bad=="loose_transfer": edit("reconciliation",transfer_error_ms=1)
    elif bad=="wrong_snapshot": edit("truth",snapshot_hash=h("other"))
    elif bad=="same_evidence": edit("truth",evidence_hash=h("recon"))
    elif bad=="unverified": edit("truth",label="unknown")
    elif bad=="bad_mode": args["mode"]["read_only"]=False
    elif bad=="depeg": args["quote_batch"]["quotes"][0]["price"]="0.98"
    elif bad=="mixed_quotes": args["quote_batch"]["quotes"][0]["origin"]="public_trade"
    elif bad=="missing_dimension":
        dims=deepcopy(args["inventory"]["body"]["dimensions"]); del dims["subaccounts"]
        edit("inventory",dimensions=dims)
    # Re-bind all changed evidence apart from the direct signature tamper.
    if bad not in ("tamper",):
        edit("certificate",evidence_hash=_digest({k:args[k] for k in ("mode","inventory","reconciliation","truth","quote_batch")}))
    result=r.evaluate_readiness(**args)
    assert result["status"]=="blocked" and result["real_nav_authorized"] is False
