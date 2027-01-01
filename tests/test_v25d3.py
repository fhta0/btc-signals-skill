"""V2.5d-3 offline collection, independent evidence and recovery boundaries."""
from copy import deepcopy
from pathlib import Path
import sys
import shutil
import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
from crypto_advisor import shadow_collection as c, shadow_acceptance as s, checkpoint_custody as v
from crypto_advisor import account_readonly as a, evidence_validation as e, evidence_journal as j, scheduler as q
from crypto_advisor.account_ledger import _digest
from crypto_advisor.contracts import canonical
from tests.test_v25c1 import Fixture, CONF, KEY, bill
from tests.test_v25d1 import candidate, h, T, _edit
from tests.test_v25d2 import evidence, _sign_package

H=c.HOUR


@pytest.fixture(autouse=True)
def gates(monkeypatch):
    monkeypatch.setenv(c.GATE,"1");monkeypatch.setenv(e.LOCAL_GATE,"1")
    monkeypatch.delenv(c.LIVE_GATE,raising=False);monkeypatch.delenv(e.LIVE_GATE,raising=False)
    monkeypatch.setattr(httpx,"HTTPTransport",lambda **kw:pytest.fail("real network"))


def test_default_collection_gates(monkeypatch):
    monkeypatch.delenv(c.GATE)
    with pytest.raises(ValueError): c.collect_readonly(key=KEY,previous_ms=T-H,allow_local=True)
    with pytest.raises(ValueError): s.verify_hour({},evidence_trust={},trust={},at_ms=T,allow_local=True)
    monkeypatch.setenv(c.GATE,"1")
    with pytest.raises(ValueError): c.collect_readonly(key=KEY,previous_ms=T-H,allow_local=True,allow_live=True)


def _wire(f,role="master"):
    f.positions=[]
    f.overrides[a.CONFIG]={"code":"0","data":[dict(perm="read_only",uid=f.uid,
       mainUid=f.uid if role=="master" else "12345",acctLv="2",posMode="net_mode",autoLoan=False)]}
    return c.collect_readonly(key=KEY,previous_ms=T-H,allow_local=True,
        config=CONF,transport=httpx.MockTransport(f.handle),clock=lambda:f.now)


def test_capture_readonly_pages_and_privacy():
    f=Fixture()
    f.funding_bills=[bill("funding",i,T-i,"1","1",str(i)) for i in range(1,102)]
    capture=_wire(f,"subaccount")
    assert capture["mode"]["account_role"]=="subaccount" and capture["master_scope_tag"]!=capture["scope_tag"]
    assert len(capture["capture"]["bills"])==101 and len(capture["pages"])==3
    assert "SENSITIVE_RAW_SENTINEL" not in canonical(capture) and f.uid not in canonical(capture)
    assert all(req.method=="GET" for req in f.requests)


@pytest.mark.parametrize("bad",["cursor","truncated","extra","duplicate","time","oversized"])
def test_raw_transcript_replay(bad):
    source="trading";lo=T-H;hi=T
    rows=[bill(source,i,T-i,"2","1",str(i)) for i in range(200,100,-1)]
    # descending timestamp and descending billId
    for idx,row in enumerate(rows): row["ts"]=str(T-idx)
    p1=dict(params={"limit":"100","begin":str(lo),"end":str(hi+1)},rows=rows)
    p2=dict(params={**p1["params"],"after":"101"},rows=[bill(source,100,T-100,"2","1","1")])
    pages=[p1,p2]
    ok=c.replay_raw_pages(key=KEY,scope_tag=h("testscope"),from_ms=lo,valuation_ms=hi,source=source,pages=pages,allow_local=True)
    assert len(ok["bills"])==101 and len(ok["pages"])==2
    if bad=="cursor": p2["params"]["after"]="102"
    elif bad=="truncated": pages.pop()
    elif bad=="extra": pages.append(deepcopy(p2))
    elif bad=="duplicate": p2["rows"][0]["billId"]="101"
    elif bad=="time": p2["rows"][0]["ts"]=str(hi+2)
    elif bad=="oversized": p2["rows"]*=101
    with pytest.raises(ValueError): c.replay_raw_pages(key=KEY,scope_tag=h("testscope"),from_ms=lo,valuation_ms=hi,source=source,pages=pages,allow_local=True)


def _sign(role,keys,package,valuation,**kw):
    body=dict(version=c.VERSION,role=role,origin=package["mode"]["origin"],scope_tag=package["mode"]["scope_tag"],
              package_hash=_digest(package),valuation_ms=valuation,available_ms=valuation,**kw)
    return dict(body=body,signature=keys[role].sign(canonical(body).encode()).hex())


def _resign(frame,keys):
    p=frame["package"]; t=p["primary"]["valuation_ms"]
    accounts=[]; configs=[]
    for cap,prev,export in zip(frame["captures"],frame["previous"],frame["references"]):
        tag=cap["scope_tag"]
        accounts.append(dict(scope_tag=tag,capture_hash=_digest(cap),previous_hash=_digest(prev["projection"]),
                             bills_hash=_digest(cap["capture"]["bills"]),reference_hash=_digest(export)))
        configs.append(dict(scope_tag=tag,master_scope_tag=cap["master_scope_tag"],mode=deepcopy(cap["mode"])))
    frame["collection_reference"]=_sign("collection_reference",keys,p,t,source_hash=h("collection"+str(t)),accounts=accounts)
    frame["configuration"]=_sign("configuration",keys,p,t,source_hash=h("config"+str(t)),accounts=configs)
    for role,source in zip(("price_a","price_b"),s.SOURCES):
        frame[role]=_sign(role,keys,p,t,source=source,source_hash=h(source+str(t)),
                         quotes=[dict(ccy="BTC",usd_price="50000",observed_ms=t,received_ms=t)])


def _frame(p,keys):
    t=p["primary"]["valuation_ms"]; lo=p["primary"]["from_ms"];master=p["mode"]["scope_tag"]
    caps=[];prev=[];exports=[]
    for row in p["primary"]["accounts"]:
        tag=row["scope_tag"];mode=deepcopy(p["mode"])
        if tag!=master: mode.update(scope_tag=tag,account_role="subaccount")
        snap=row["projection"];previous=deepcopy(snap);previous.update(valuation_ms=lo,trading_ms=lo)
        prev.append(dict(scope_tag=tag,projection=previous))
        pages=[c._receipt(KEY,"funding",{"limit":"100","after":str(t+1)},[]),
               c._receipt(KEY,"trading",{"limit":"100","begin":str(lo),"end":str(t+1)},[])]
        proof={"scope_tag":tag}
        for source,params in (("funding",{"limit":"100","after":str(t+1)}),("trading",{"limit":"100","begin":str(lo),"end":str(t+1)})):
            proof[source]=c.replay_raw_pages(key=KEY,scope_tag=tag,from_ms=lo,valuation_ms=t,source=source,
                         pages=[dict(params=params,rows=[])],allow_local=True)
        exports.append(proof)
        caps.append(dict(version=c.VERSION,origin=p["mode"]["origin"],scope_tag=tag,master_scope_tag=master,from_ms=lo,mode=mode,
                capture=dict(origin=p["mode"]["origin"],scope=a.SCOPE,scope_tag=tag,started_ms=t,sampled_ms=t,received_ms=t,
                             snapshot=deepcopy(snap),pagination_complete=True,bills=[]),pages=pages))
    frame=dict(package=p,captures=caps,previous=prev,references=exports)
    _resign(frame,keys)
    return frame


@pytest.fixture
def hour(evidence):
    p,trust,keys=evidence
    for k in ("primary","reference"):
        for row in p[k]["accounts"]: row["dimensions"]["cash_flows"]=[]
    _sign_package(p,keys)
    signers={role:Ed25519PrivateKey.generate() for role in s.ROLES}
    anchors={k:x.public_key().public_bytes_raw().hex() for k,x in signers.items()}
    return _frame(p,signers),trust,keys,anchors,signers


def _result(frame,trust,anchors):
    return s.verify_hour(frame,evidence_trust=trust,trust=anchors,at_ms=frame["package"]["primary"]["valuation_ms"],allow_local=True)


def test_hour_candidate(hour):
    f,trust,_,anchors,_=hour
    out=_result(f,trust,anchors)
    assert out["status"]=="fixture_hour_candidate" and out["accounts_checked"]==2 and out["nonstable_prices_checked"]==1
    assert out["real_nav_authorized"] is False and "scope_tag" not in canonical(out)


@pytest.mark.parametrize("bad",["missing_capture","incomplete","sub_mode","wrong_master","reference_hash","tamper","previous",
    "missing_price","stale_price","divergent_price","future_price","duplicate_price_source","signer_reuse","page_caps","partial_pages","missing_reference","wrong_reference_scope","reference_bills"])
def test_hour_blocks_inconsistent_evidence(hour,bad):
    f,trust,_,anchors,keys=hour
    if bad=="missing_capture": f["captures"].pop()
    elif bad=="incomplete": f["captures"][0]["capture"]["pagination_complete"]=False
    elif bad=="sub_mode":
        sub=next(x for x in f["captures"] if x["mode"]["account_role"]=="subaccount")
        sub["mode"]["position_mode"]="long_short_mode"
    elif bad=="wrong_master": f["captures"][0]["master_scope_tag"]=h("unrelated")
    elif bad=="previous": f["previous"][0]["projection"]["funding"][0].update(bal="99",availBal="99")
    elif bad=="page_caps": f["captures"][0]["pages"][0]["count"]=101
    elif bad=="partial_pages": f["captures"][0]["pages"].pop()
    elif bad=="missing_reference": f["references"].pop()
    elif bad=="wrong_reference_scope": f["references"][0]["funding"]["scope_tag"]=h("other")
    elif bad=="reference_bills":
        tag=f["references"][0]["scope_tag"]
        f["references"][0]["funding"]=c.replay_raw_pages(key=KEY,scope_tag=tag,source="funding",from_ms=T-H,valuation_ms=T,
          pages=[dict(params={"limit":"100","after":str(T+1)},rows=[bill("funding",123,T,"1","1","1")])],allow_local=True)
    _resign(f,keys)
    if bad=="reference_hash":
        b=f["collection_reference"]["body"];b["accounts"][0]["bills_hash"]=h("false")
    elif bad in ("missing_price","stale_price","divergent_price","future_price","duplicate_price_source"):
        b=f["price_a"]["body"]
        if bad=="missing_price": b["quotes"]=[]
        elif bad=="stale_price": b["quotes"][0]["observed_ms"]=T-61000
        elif bad=="divergent_price": b["quotes"][0]["usd_price"]="52000"
        elif bad=="future_price": b["quotes"][0]["received_ms"]=T+1
        elif bad=="duplicate_price_source": b["source_hash"]=f["price_b"]["body"]["source_hash"]
    else: b=None
    if b is not None:
        role=b["role"];f[role]["signature"]=keys[role].sign(canonical(b).encode()).hex()
    if bad=="tamper": f["configuration"]["signature"]="0"*128
    if bad=="signer_reuse": anchors["price_a"]=trust["inventory"]
    assert _result(f,trust,anchors)["status"]=="blocked"


def _shift(obj,delta):
    if type(obj) is dict:
        for k,x in list(obj.items()):
            if k in ("valuation_ms","trading_ms","received_ms","available_ms","issued_ms","expires_ms","cutoff_ms","observed_ms","from_ms") and type(x) is int:
                obj[k]=x+delta
            else: _shift(x,delta)
    elif type(obj) is list:
        for x in obj: _shift(x,delta)


def _dir(path):
    path.mkdir(mode=0o700);f=path/q.CONFIG_NAME;f.write_text("{}",encoding="utf-8");f.chmod(0o600)
    return path


@pytest.fixture
def history(tmp_path,hour):
    f,trust,keys,anchors,signers=hour;p=f["package"];scope=p["mode"]["scope_tag"]
    now=[T];params=dict(scope_tag=scope,origin="fixture",trust=trust,allow_local=True,clock=lambda:now[0])
    genesis=j.initial_checkpoint(scope_tag=scope,origin="fixture",trust=trust)
    journal=j.EvidenceJournal(_dir(tmp_path/"journal"),**params,expected_checkpoint=genesis,create=True)
    vault=v.CheckpointVault(_dir(tmp_path/"vault"),**params,expected_checkpoint=genesis,create=True)
    head=journal.record_revocations(p["revocations"],expected_checkpoint=genesis)["checkpoint"]
    first=journal.record_candidate(p,expected_checkpoint=head)["checkpoint"]
    vault.advance(journal,expected_previous=genesis,expected_checkpoint=first)
    backup=tmp_path/"first-copy";_dir(backup);shutil.copy2(journal.path,backup/j.DB_NAME)
    p2=deepcopy(p);_shift(p2,H);_edit(p2,keys,"certificate",serial=h("second hour"))
    _edit(p2,keys,"revocations",sequence=1);_sign_package(p2,keys)
    f2=_frame(p2,signers)
    now[0]=T+H
    head=journal.record_revocations(p2["revocations"],expected_checkpoint=first)["checkpoint"]
    latest=journal.record_candidate(p2,expected_checkpoint=head)["checkpoint"]
    vault.advance(journal,expected_previous=first,expected_checkpoint=latest)
    return journal,vault,latest,first,genesis,params,now,[f,f2],anchors,backup


def test_contiguous_shadow_and_restore(history,tmp_path):
    journal,vault,head,first,gen,params,now,frames,anchors,backup=history
    status=s.accept_shadow(journal,vault,frames=frames,expected_checkpoint=head,trust=anchors,allow_local=True)
    assert status["status"]=="fixture_shadow_candidate" and status["hours_checked"]==2 and status["real_nav_authorized"] is False
    restored_dir=_dir(tmp_path/"restored");shutil.copy2(journal.path,restored_dir/j.DB_NAME)
    restored=j.EvidenceJournal(restored_dir,**params,expected_checkpoint=head)
    assert vault.verify_recovery(restored,expected_checkpoint=head)["status"]=="checkpoint_matched"
    old=j.EvidenceJournal(backup,**params,expected_checkpoint=first)
    with pytest.raises(ValueError): vault.verify_recovery(old,expected_checkpoint=head)
    with pytest.raises(ValueError): vault.advance(old,expected_previous=head,expected_checkpoint=first)
    with pytest.raises(ValueError): vault.advance(journal,expected_previous=gen,expected_checkpoint=head)
    assert vault.inspect(expected_checkpoint=head)["records"]==4


@pytest.mark.parametrize("bad",["reorder","duplicate","stale_anchor","missing","late","disconnected"])
def test_shadow_blocks_gaps_replay_and_late(history,bad):
    journal,vault,head,first,gen,params,now,frames,anchors,backup=history
    if bad=="reorder": frames.reverse()
    elif bad=="duplicate": frames[1]=frames[0]
    elif bad=="stale_anchor": head=first
    elif bad=="missing": frames.pop()
    elif bad=="late": now[0]+=H+c.WINDOW
    elif bad=="disconnected": frames[1]["previous"][0]["projection"]["trading_equity"]="1"
    assert s.accept_shadow(journal,vault,frames=frames,expected_checkpoint=head,trust=anchors,allow_local=True)["status"]=="blocked"


def test_live_gates_before_config_or_network(monkeypatch):
    monkeypatch.setenv(c.LIVE_GATE,"1")
    monkeypatch.delenv("OKX_ADVISOR_V25C_READONLY",raising=False)
    with pytest.raises(ValueError): c.collect_readonly(key=KEY,previous_ms=T-H,allow_local=True,allow_live=True)
    with pytest.raises(ValueError): c.collect_readonly(key=KEY,previous_ms=T-H,allow_local=True,allow_live=True,
                                                    transport=httpx.MockTransport(lambda _:pytest.fail("fixture live")))


def test_expired_revocation_blocks_historical_candidate(history):
    journal,vault,head,first,gen,params,now,frames,anchors,backup=history
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    # No signing keys retained by test history's journal. A stale/revoked
    # result is blocked even if the historic packages were valid at entry.
    now[0]+=501
    assert s.accept_shadow(journal,vault,frames=frames,expected_checkpoint=head,trust=anchors,allow_local=True)["status"]=="blocked"


def test_vault_readonly_and_disjoint_scope(history):
    journal,vault,head,first,gen,params,now,frames,anchors,backup=history
    before=vault.path.read_bytes()
    assert vault.inspect(expected_checkpoint=head)["checkpoint"]==head
    assert vault.path.read_bytes()==before
    with pytest.raises(ValueError): v.CheckpointVault(vault.directory,**params,expected_checkpoint=first)
    with pytest.raises(ValueError): vault.tick()
    same=v.CheckpointVault(journal.directory,**params,expected_checkpoint=gen,create=True)
    with pytest.raises(ValueError): same.advance(journal,expected_previous=gen,expected_checkpoint=head)


def test_funding_full_tie_replay_cannot_claim_completion():
    lo=T-H
    rows=[bill("funding",i,T-1,"1","1",str(i)) for i in range(100)]
    pages=[dict(params={"limit":"100","after":str(T+1)},rows=rows),
           dict(params={"limit":"100","after":str(T)},rows=rows)]
    with pytest.raises(ValueError): c.replay_raw_pages(key=KEY,scope_tag=h("scope"),source="funding",
                           from_ms=lo,valuation_ms=T,pages=pages,allow_local=True)
