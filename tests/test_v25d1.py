"""Offline direct quote schemas, account mode and signed evidence regressions."""
from copy import deepcopy
from decimal import Decimal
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
            assert req.url.path=="/0/public/Trades" and req.url.params["count"]=="50"
            if pair=="USDTUSD":
                if bad=="missing": return httpx.Response(404)
                if bad=="redirect": return httpx.Response(302,headers={"Location":"https://example.org"})
                if bad=="duplicate": return httpx.Response(200,content=b'{"error":[],"error":[]}')
                if bad=="oversize": return httpx.Response(200,content=b"x"*(q.MAX_BODY+1))
                if bad=="wrong_pair": pair="BTCUSD"
            t=T//1000+(-61 if bad=="stale" and pair=="USDTUSD" else 1 if bad=="future" and pair=="USDTUSD" else 0)
            price="0.98" if bad=="depeg" and pair=="USDTUSD" else "1"
            return httpx.Response(200,json={"error":[],"result":{("USDTZUSD" if pair=="USDTUSD" else pair):[[price,"1",t,"b","l","",1]],"last":"1"}})
        assert req.url.host=="api.gemini.com" and req.url.path in ("/v1/trades/usdtusd","/v1/trades/usdcusd")
        assert req.url.params["limit_trades"]=="50" and req.url.params["include_breaks"]=="false"
        assert req.headers["User-Agent"]==q.USER_AGENT
        return httpx.Response(200,json=[{"timestampms":T,"price":"1","amount":"1","tid":1}])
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
              auto_borrow=False,spot_borrow=False,account_role="master",read_only=True,received_ms=T)
    def sign(role,**values):
        body=dict(version=r.VERSION,role=role,origin=mode["origin"],scope_tag=mode["scope_tag"],
                  available_ms=T,**values)
        if role in ("inventory","reconciliation","ground_truth"): body["mode_hash"]=_digest(mode)
        return dict(body=body,signature=keys[role].sign(canonical(body).encode()).hex())
    quote_batch={"origin":"fixture","cutoff_ms":T,"quotes":[dict(origin="fixture",source=source,pair=coin+"-USD",
        price="1",observed_ms=T,received_ms=T) for source in q.SOURCES for coin in q.COINS]}
    dims={d:dict(status="verified_empty",evidence_hash=h(d)) for d in r.DIMENSIONS}
    dims["stablecoin_quotes"]=dict(status="complete",evidence_hash=_digest(quote_batch))
    i=sign("inventory",snapshot_hash=h("snapshot"),valuation_ms=T,dimensions=dims)
    recon=sign("reconciliation",snapshot_hash=h("snapshot"),evidence_hash=h("recon"),equity_error_usd="0.01",transfer_error_ms=0)
    t=sign("ground_truth",snapshot_hash=h("snapshot"),evidence_hash=h("truth"),split_hash=h("split"),label="verified")
    c=sign("certificate",serial=h("cert"),evidence_hash=_digest(dict(mode=mode,inventory=i,reconciliation=recon,truth=t,quote_batch=quote_batch)),
           cutoff_ms=T,issued_ms=T,expires_ms=T+1000)
    v=sign("revocations",certificate_key=trust["certificate"],sequence=0,expires_ms=T+500,revoked_serials=[])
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


def _trade(when, price="1", tid=1, **extra):
    return dict(timestampms=when,price=price,amount="1",tid=tid,**extra)


def _kraken(when, price="1", tid=1, amount="1"):
    return [price,amount,when,"b","l","",tid]


@pytest.mark.parametrize("alias",["USDTUSD","USDTZUSD","USDCUSD","USDCZUSD"])
def test_kraken_aliases(alias):
    assert q._parse("kraken_spot",alias[:4],{"error":[],"result":{alias:[_kraken(T//1000)],"last":"1"}})==[("1",T)]


@pytest.mark.parametrize("bad",["wrong_coin","both_aliases","numeric_cursor","zero_qty","id","reverse","duplicate_id","over_window"])
def test_kraken_rejects_bad_window(bad):
    rows=[_kraken(T//1000)]
    result={"USDTZUSD":rows,"last":"1"}
    if bad=="wrong_coin": result["USDCUSD"]=result.pop("USDTZUSD")
    elif bad=="both_aliases": result["USDTUSD"]=rows
    elif bad=="numeric_cursor": result["last"]=1
    elif bad=="zero_qty": rows[0][1]="0"
    elif bad=="id": rows[0][6]=True
    elif bad=="reverse": rows.append(_kraken(T//1000-1,tid=2))
    elif bad=="duplicate_id": rows.append(_kraken(T//1000+1))
    elif bad=="over_window": rows[:]=[_kraken(T//1000,tid=i+1) for i in range(q.MAX_TRADES+1)]
    with pytest.raises(ValueError): q._parse("kraken_spot","USDT",{"error":[],"result":result})


@pytest.mark.parametrize("field,value",[("amount","0"),("amount","-1"),("tid",0),("tid",True),("broken",True),("broken","false")])
def test_gemini_rejects_bad_trade(field,value):
    row=_trade(T)
    row[field]=value
    with pytest.raises(ValueError): q._parse("gemini_spot","USDT",[row])


def test_kraken_fraction_ceil():
    rows=q._parse("kraken_spot","USDT",{"error":[],"result":{"USDTZUSD":[_kraken(Decimal(T//1000)+Decimal("0.0001"))],"last":"1"}})
    assert rows==[("1",T+1)]


@pytest.mark.parametrize("missing", [False, True])
def test_asof_window_realistic_receipt(missing):
    requests=[]
    def handler(req):
        requests.append(req)
        assert req.headers["User-Agent"]==q.USER_AGENT
        if req.url.host=="api.kraken.com":
            coin=req.url.params["pair"][:4]
            rows=[_kraken(T//1000-2,"0.98",1),_kraken(T//1000,"1",2),_kraken(T//1000+1,"0.90",3)]
            if missing and coin=="USDT": rows=rows[-1:]
            return httpx.Response(200,json={"error":[],"result":{coin+"ZUSD":rows,"last":"1"}})
        # Latest-first wire shape, including future (but before receipt).
        return httpx.Response(200,json=[_trade(T+500,"0.90",3),_trade(T,"1",2),_trade(T-1000,"0.98",1)])
    batch=q.collect_quotes(transport=httpx.MockTransport(handler),clock=lambda:T+2000)
    assert len(requests)==4 and batch["cutoff_ms"]==T+2000
    assert any(T<row["observed_ms"]<=row["received_ms"] for row in batch["quotes"])
    assert q.quote_report(batch,valuation_ms=T)["stablecoins"]=={
        "USDT":"unknown" if missing else "normal","USDC":"normal"}
    # At a later valuation the stress actually is observable.
    assert q.quote_report(batch,valuation_ms=T+1000)["stablecoins"]=={"USDT":"depeg","USDC":"depeg"}


@pytest.mark.parametrize("bad",["future_receipt","wrong_source","mixed_origin","descending","wrong_receipt","window_overflow","valuation_after_cutoff"])
def test_report_validates_unselected_rows(candidate,bad):
    args,_=candidate
    batch=args["quote_batch"]
    row=deepcopy(batch["quotes"][0]); row.update(observed_ms=T+1,received_ms=T+2)
    batch["cutoff_ms"]=T+2
    batch["quotes"][0]["received_ms"]=T+2
    batch["quotes"].append(row)
    if bad=="future_receipt": row["received_ms"]=T
    elif bad=="wrong_source": row["source"]="untrusted"
    elif bad=="mixed_origin": row["origin"]="public_trade"
    elif bad=="descending": row["observed_ms"]=T-1
    elif bad=="wrong_receipt": row["received_ms"]=T+1
    elif bad=="window_overflow": batch["quotes"].extend(deepcopy(row) for _ in range(q.MAX_TRADES))
    with pytest.raises(ValueError):
        q.quote_report(batch,valuation_ms=T+3 if bad=="valuation_after_cutoff" else T)


@pytest.mark.parametrize("first_gate", [True,False])
def test_readiness_gates_independent(monkeypatch,first_gate):
    from advisor.config import Config
    monkeypatch.setattr(Config,"from_env",lambda:pytest.fail("credentials touched"))
    monkeypatch.setenv(r.GATE,"1" if first_gate else "0")
    monkeypatch.setenv("OKX_ADVISOR_V25C_READONLY","0" if first_gate else "1")
    with pytest.raises(ValueError): r.inspect_mode(key=b"x"*32,allow_private=True)


@pytest.mark.parametrize("allow,clock",[(False,None),(1,None),("1",None),(True,lambda:T)])
def test_public_flag_independent(monkeypatch,allow,clock):
    monkeypatch.setenv(q.GATE,"1")
    monkeypatch.setattr(httpx,"HTTPTransport",lambda **kw:pytest.fail("network transport"))
    with pytest.raises(ValueError): q.collect_quotes(allow_public=allow,clock=clock)


@pytest.mark.parametrize("level,pos,borrow,valid",[
    ("1","",True,True),("1","",False,True),("1","net_mode",None,True),
    ("2","",True,False),("3","",False,False),("4","",False,False),
    ("1","","true",False),("1","",1,False)])
def test_spot_modes(level,pos,borrow,valid):
    f=Fixture()
    row={"perm":"read_only","uid":f.uid,"mainUid":"876543210123456789","acctLv":level,"posMode":pos,"autoLoan":False}
    if borrow is not None: row["enableSpotBorrow"]=borrow
    f.overrides[a.CONFIG]={"code":"0","data":[row]}
    def inspect(): return r.inspect_mode(key=b"x"*32,config=CONF,transport=httpx.MockTransport(f.handle),clock=lambda:T)
    if valid:
        mode=inspect()
        assert mode["spot_borrow"] is borrow and mode["position_mode"]==pos and mode["account_role"]=="subaccount"
        assert row["mainUid"] not in canonical(mode)
        r._mode(mode,T)
    else:
        with pytest.raises(ValueError): inspect()


@pytest.mark.parametrize("count",[0,2])
def test_mode_response_cardinality(count):
    f=Fixture()
    row={"perm":"read_only","uid":f.uid,"mainUid":f.uid,"acctLv":"1","posMode":"","autoLoan":False}
    f.overrides[a.CONFIG]={"code":"0","data":[row]*count}
    with pytest.raises(ValueError): r.inspect_mode(key=b"x"*32,config=CONF,transport=httpx.MockTransport(f.handle),clock=lambda:T)


def _edit(args,keys,role,**changes):
    env=args[role]
    env["body"].update(changes)
    env["signature"]=keys[env["body"]["role"]].sign(canonical(env["body"]).encode()).hex()


def _rebind(args,keys):
    _edit(args,keys,"certificate",evidence_hash=_digest({k:args[k] for k in ("mode","inventory","reconciliation","truth","quote_batch")}))


def _status(args,expected):
    result=r.evaluate_readiness(**args)
    assert result["status"]==expected
    assert result["real_nav_authorized"] is False and result["decision_status"]=="wait_for_data"
    assert result["reconciliation_changed"] is False


@pytest.mark.parametrize("bad",["bundle","quote_hash","quote_status","inventory_mode","reconciliation_mode","truth_mode","issuer","sequence_bool","sequence_negative","cutoff"])
def test_independent_signature_bindings(candidate,bad):
    args,keys=candidate
    if bad=="bundle":
        # Change a valid, correctly signed truth field; no certificate rebind.
        _edit(args,keys,"truth",split_hash=h("different split"))
    elif bad in ("quote_hash","quote_status"):
        if bad=="quote_hash": args["quote_batch"]["quotes"][0]["price"]="1.0001"
        else:
            dims=deepcopy(args["inventory"]["body"]["dimensions"])
            dims["stablecoin_quotes"]["status"]="verified_empty"
            _edit(args,keys,"inventory",dimensions=dims)
        _rebind(args,keys)
    elif bad.endswith("_mode"):
        _edit(args,keys,bad.removesuffix("_mode"),mode_hash=h("other mode"))
        _rebind(args,keys)
    elif bad=="issuer": _edit(args,keys,"revocations",certificate_key=h("old issuer"))
    elif bad=="sequence_bool": _edit(args,keys,"revocations",sequence=True)
    elif bad=="sequence_negative": _edit(args,keys,"revocations",sequence=-1)
    elif bad=="cutoff":
        # Both unsigned cutoff choices fit all time constraints; only signed
        # cutoff mismatch should block. Issue/receipt after original cutoff.
        _edit(args,keys,"certificate",issued_ms=T+10,available_ms=T+10)
        _edit(args,keys,"revocations",available_ms=T+10)
        args["now_ms"]=T+10; args["cutoff_ms"]=T+1
    _status(args,"blocked")


@pytest.mark.parametrize("quote_origin,expected",[("public_trade","signed_candidate_only"),("fixture","blocked")])
def test_live_shaped_candidate_never_nav(candidate,quote_origin,expected):
    args,keys=candidate
    args["mode"]["origin"]="okx"
    args["quote_batch"]["origin"]=quote_origin
    for row in args["quote_batch"]["quotes"]: row["origin"]=quote_origin
    for role in ("inventory","reconciliation","truth"):
        _edit(args,keys,role,origin="okx",mode_hash=_digest(args["mode"]))
    dims=deepcopy(args["inventory"]["body"]["dimensions"])
    dims["stablecoin_quotes"]["evidence_hash"]=_digest(args["quote_batch"])
    _edit(args,keys,"inventory",dimensions=dims)
    _edit(args,keys,"certificate",origin="okx")
    _edit(args,keys,"revocations",origin="okx")
    _rebind(args,keys)
    _status(args,expected)


@pytest.mark.parametrize("bad,expected",[("exact","fixture_candidate"),("old_revocation","blocked"),
    ("revocation_long","blocked"),("cert_long","blocked"),("early_issue","blocked"),
    ("cert_last_ms","fixture_candidate"),("revocation_last_ms","fixture_candidate")])
def test_lifecycle_boundaries(candidate,bad,expected):
    args,keys=candidate
    issued=T+10
    expires=T+r.MAX_CERT_AGE
    available=issued
    rev_expires=available+r.MAX_REVOCATION_AGE
    now=issued
    if bad=="old_revocation": available=issued-1; rev_expires=available+r.MAX_REVOCATION_AGE
    elif bad=="revocation_long": rev_expires+=1
    elif bad=="cert_long": expires+=1
    elif bad=="early_issue": issued=T-1; expires=T+1000
    elif bad=="cert_last_ms":
        now=expires-1; available=now; rev_expires=now+1
    elif bad=="revocation_last_ms": now=rev_expires-1
    _edit(args,keys,"certificate",issued_ms=issued,available_ms=max(issued,T),expires_ms=expires)
    _edit(args,keys,"revocations",available_ms=available,expires_ms=rev_expires)
    args["now_ms"]=now
    _status(args,expected)


def test_deep_malformed_evidence_is_blocked(candidate):
    args,_=candidate
    cyclic=[]; cyclic.append(cyclic)
    args["inventory"]["body"]["dimensions"]=cyclic
    _status(args,"blocked")


def test_recursionerror_boundary(candidate,monkeypatch):
    args,_=candidate
    def bad(*a,**kw): raise RecursionError("fixture")
    monkeypatch.setattr(r,"_digest",bad)
    _status(args,"blocked")


def test_equal_millisecond_venue_order(candidate):
    args,_=candidate
    k=q._parse("kraken_spot","USDT",{"error":[],"result":{"USDTZUSD":[
        _kraken(Decimal(T//1000)-Decimal("0.0002"),"0.98",1),
        _kraken(Decimal(T//1000)-Decimal("0.0001"),"1",2)],"last":"1"}})
    g=q._parse("gemini_spot","USDT",[_trade(T,"1",2),_trade(T,"0.98",1)])
    assert k==g==[("0.98",T),("1",T)]
    batch=args["quote_batch"]
    batch["quotes"]=[row for row in batch["quotes"] if row["pair"]!="USDT-USD"]
    for source,window in zip(q.SOURCES,(k,g)):
        batch["quotes"].extend(dict(origin="fixture",source=source,pair="USDT-USD",price=p,
                                    observed_ms=t,received_ms=T) for p,t in window)
    assert q.quote_report(batch,valuation_ms=T)["stablecoins"]["USDT"]=="normal"


def test_prior_protocol_envelope_blocked(candidate):
    args,keys=candidate
    _edit(args,keys,"inventory",version="2.5d1.0")
    _rebind(args,keys)
    _status(args,"blocked")


def test_explicit_null_broken_rejected():
    with pytest.raises(ValueError):
        q._parse("gemini_spot","USDT",[_trade(T,broken=None)])
