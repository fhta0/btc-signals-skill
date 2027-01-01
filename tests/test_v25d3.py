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
from tests.test_v25d2 import evidence, _sign_package, _account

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
              package_hash=_digest(package),valuation_ms=valuation,
              available_ms=max(valuation,package["certificate"]["body"]["available_ms"],package["revocations"]["body"]["available_ms"]),**kw)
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
                         pages=[dict(params=params,rows=[])],origin=p["mode"]["origin"],allow_local=True,allow_live=p["mode"]["origin"]=="okx")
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
    # A stale result is blocked even if historic packages were valid at entry.
    now[0]+=501
    assert s.accept_shadow(journal,vault,frames=frames,expected_checkpoint=head,trust=anchors,allow_local=True)["status"]=="blocked"


def test_vault_readonly_and_disjoint_scope(history):
    journal,vault,head,first,gen,params,now,frames,anchors,backup=history
    before=vault.path.read_bytes()
    assert vault.inspect(expected_checkpoint=head)["checkpoint"]==head
    assert vault.path.read_bytes()==before
    with pytest.raises(ValueError): v.CheckpointVault(vault.directory,**params,expected_checkpoint=first)
    with pytest.raises(ValueError): vault.tick()
    with pytest.raises(ValueError): v.CheckpointVault(journal.directory,**params,expected_checkpoint=gen,create=True)
    assert not (journal.directory/v.DB_NAME).exists()
    with pytest.raises(ValueError): j.EvidenceJournal(vault.directory,**params,expected_checkpoint=gen,create=True)
    assert not (vault.directory/j.DB_NAME).exists()
    child=v.CheckpointVault(_dir(journal.directory/"child"),**params,expected_checkpoint=gen,create=True)
    with pytest.raises(ValueError): child.advance(journal,expected_previous=gen,expected_checkpoint=head)


def test_funding_full_tie_replay_cannot_claim_completion():
    lo=T-H
    rows=[bill("funding",i,T-1,"1","1",str(i)) for i in range(100)]
    pages=[dict(params={"limit":"100","after":str(T+1)},rows=rows),
           dict(params={"limit":"100","after":str(T)},rows=rows)]
    with pytest.raises(ValueError): c.replay_raw_pages(key=KEY,scope_tag=h("scope"),source="funding",
                           from_ms=lo,valuation_ms=T,pages=pages,allow_local=True)


def _resign_role(frame,keys,role,**changes):
    b=frame[role]["body"]
    b.update(changes)
    frame[role]["signature"]=keys[role].sign(canonical(b).encode()).hex()


@pytest.mark.parametrize("delay",[1,110_000])
def test_primary_capture_causality(hour,delay):
    f,trust,keys,anchors,signers=hour;p=f["package"]
    # Both primary and independent signatures are valid. Only the actual
    # capture receipt contradicts primary's declared availability.
    _edit(p,keys,"certificate",expires_ms=T+200_000)
    _edit(p,keys,"revocations",expires_ms=T+200_000)
    capture=f["captures"][0]["capture"];capture["received_ms"]=T+delay
    _resign(f,signers)
    _resign_role(f,signers,"collection_reference",available_ms=T+delay)
    assert c.validate_capture(f["captures"][0])["received_ms"]==T+delay
    assert e.verify_package(p,trust=trust,now_ms=T+delay)["status"]=="fixture_evidence_candidate"
    assert s.verify_hour(f,evidence_trust=trust,trust=anchors,at_ms=T+delay,allow_local=True)["status"]=="blocked"
    # Inclusive bound: the exact receipt time is valid when declared honestly
    # and within the original 60s cutoff rule.
    if delay==1:
        p["primary"]["available_ms"]=T+delay;p["cutoff_ms"]=T+delay
        _edit(p,keys,"inventory",available_ms=T+delay)
        _edit(p,keys,"certificate",available_ms=T+delay,cutoff_ms=T+delay,issued_ms=T+delay)
        _edit(p,keys,"revocations",available_ms=T+delay)
        _sign_package(p,keys);_resign(f,signers)
        _resign_role(f,signers,"collection_reference",available_ms=T+delay)
        assert s.verify_hour(f,evidence_trust=trust,trust=anchors,at_ms=T+delay,allow_local=True)["status"]=="fixture_hour_candidate"
        for role in s.ROLES:
            _resign_role(f,signers,role,available_ms=T)
            assert s.verify_hour(f,evidence_trust=trust,trust=anchors,at_ms=T+delay,allow_local=True)["status"]=="blocked"
            _resign_role(f,signers,role,available_ms=T+delay)
    else:
        p["primary"]["available_ms"]=T+delay;p["cutoff_ms"]=T+delay
        _edit(p,keys,"inventory",available_ms=T+delay)
        _edit(p,keys,"certificate",available_ms=T+delay,cutoff_ms=T+delay,issued_ms=T+delay)
        _edit(p,keys,"revocations",available_ms=T+delay)
        _sign_package(p,keys);_resign(f,signers)
        assert s.verify_hour(f,evidence_trust=trust,trust=anchors,at_ms=T+delay,allow_local=True)["status"]=="blocked"


@pytest.mark.parametrize("suffix",["","-journal","-wal","-shm"])
@pytest.mark.parametrize("peer",["evidence","vault"])
def test_peer_entries_rejected_before_create(tmp_path,hour,suffix,peer):
    f,trust,_,_,_=hour;scope=f["package"]["mode"]["scope_tag"]
    params=dict(scope_tag=scope,origin="fixture",trust=trust,allow_local=True,clock=lambda:T)
    genesis=j.initial_checkpoint(scope_tag=scope,origin="fixture",trust=trust)
    directory=_dir(tmp_path/"private")
    name,other,cls=(j.DB_NAME,v.DB_NAME,v.CheckpointVault) if peer=="evidence" else (v.DB_NAME,j.DB_NAME,j.EvidenceJournal)
    entry=directory/(name+suffix);entry.write_bytes(b"sentinel");entry.chmod(0o600)
    with pytest.raises(ValueError): cls(directory,**params,expected_checkpoint=genesis,create=True)
    assert not (directory/other).exists() and entry.read_bytes()==b"sentinel"


def test_peer_entries_rejected_on_inspection_and_reopen(history):
    journal,vault,head,_,_,params,_,_,_,_=history
    for obj,peer,cls in ((vault,j.DB_NAME,v.CheckpointVault),(journal,v.DB_NAME,j.EvidenceJournal)):
        entry=obj.directory/(peer+"-wal");entry.write_bytes(b"sentinel");entry.chmod(0o600)
        before=obj.path.read_bytes()
        with pytest.raises(ValueError): cls(obj.directory,**params,expected_checkpoint=head)
        with pytest.raises(ValueError):
            if obj is vault: obj.inspect(expected_checkpoint=head)
            else: obj.audit(expected_checkpoint=head)
        assert obj.path.read_bytes()==before
        entry.unlink()


def test_vault_rechecks_paths_before_validation(history,monkeypatch):
    _,vault,head,*_=history
    original=vault._paths;checks=[]
    def checked():
        checks.append(1)
        if len(checks)==2: raise ValueError("identity replaced")
        original()
    monkeypatch.setattr(vault,"_paths",checked)
    monkeypatch.setattr(vault,"_validate",lambda *_:pytest.fail("validated before identity recheck"))
    with pytest.raises(ValueError): vault.inspect(expected_checkpoint=head)
    assert len(checks)==2


def _set_bills(frame,idx,funding,trading):
    cap=frame["captures"][idx];tag=cap["scope_tag"]
    hi=cap["capture"]["snapshot"]["valuation_ms"];lo=cap["from_ms"];bills=[];receipts=[]
    for source,raw,params in (("funding",funding,{"limit":"100","after":str(hi+1)}),
                              ("trading",trading,{"limit":"100","begin":str(lo),"end":str(hi+1)})):
        proof=c.replay_raw_pages(key=KEY,scope_tag=tag,from_ms=lo,valuation_ms=hi,source=source,
                                 pages=[dict(params=params,rows=raw)],allow_local=True)
        frame["references"][idx][source]=proof
        bills.extend(proof["bills"]);receipts.extend(proof["pages"])
    cap["capture"]["bills"]=sorted(bills,key=a.bill_order);cap["pages"]=receipts
    return cap["capture"]["bills"]


def _flow_rows(bills,transfer=None):
    return sorted([dict(id=b["id"],kind="external" if b["source"]=="funding" and b["type"] in ("1","2") else "internal",
                transfer_id=None if b["source"]=="funding" and b["type"] in ("1","2") else transfer,
                observed_ms=b["ts"],ccy=b["ccy"],amount=b["delta"],usd=b["delta"]) for b in bills],key=lambda f:f["id"])


def _funding_prior(frame,idx,value):
    p=frame["previous"][idx]["projection"];p["funding"][0].update(bal=value,availBal=value)
    p["valuation"]["funding"]=value;p["all_accounts_total"]=str(int(p["trading_equity"])+int(value)+int(p["valuation"]["earn"])+int(p["valuation"]["classic"]))


def _trading_prior(frame,idx,value):
    p=frame["previous"][idx]["projection"];p["spot"][0].update(cashBal=value,eq=value,eqUsd=value)
    p["valuation"]["trading"]=p["trading_equity"]=value
    p["all_accounts_total"]=str(int(value)+int(p["valuation"]["funding"])+int(p["valuation"]["earn"])+int(p["valuation"]["classic"]))


def _sync_flow(frame,keys,signers,idx,flows):
    p=frame["package"];p["primary"]["accounts"][idx]["dimensions"]["cash_flows"]=flows
    p["reference"]["accounts"]=deepcopy(p["primary"]["accounts"])
    _sign_package(p,keys);_resign(frame,signers)


@pytest.mark.parametrize("kind",["deposit","withdrawal","transfer"])
def test_nonempty_usd_cashflow(hour,kind):
    f,trust,keys,anchors,signers=hour
    if kind=="deposit":
        _funding_prior(f,0,"95")
        bills=_set_bills(f,0,[bill("funding",10,T,"1","5","100")],[])
    elif kind=="withdrawal":
        _funding_prior(f,0,"105")
        bills=_set_bills(f,0,[bill("funding",10,T,"2","-5","100")],[])
    else:
        _funding_prior(f,0,"105");_trading_prior(f,0,"895")
        bills=_set_bills(f,0,[bill("funding",10,T-1,"131","-5","100")],
                         [bill("trading",11,T-1,"1","5","900",**{"from":"6","to":"18","subType":"11"})])
    _sync_flow(f,keys,signers,0,_flow_rows(bills,h("transfer")))
    out=_result(f,trust,anchors)
    assert out["status"]=="fixture_hour_candidate" and out["bills_checked"]==len(bills)
    # Raw flow and manifest disagree although each manifest is independently signed.
    if kind!="transfer":
        flows=deepcopy(f["package"]["primary"]["accounts"][0]["dimensions"]["cash_flows"])
        flows[0]["usd"]=flows[0]["amount"]="6" if kind=="deposit" else "-6"
        _sync_flow(f,keys,signers,0,flows)
        assert e.verify_package(f["package"],trust=trust,now_ms=T)["status"]=="fixture_evidence_candidate"
        assert _result(f,trust,anchors)["status"]=="blocked"


def test_unsupported_nonusd_transfer_and_cross_account(hour):
    f,trust,keys,anchors,signers=hour
    # Non-USD internal balance continuity alone is not enough for USD attestation.
    before=deepcopy(f["previous"][0]["projection"]);after=deepcopy(before)
    after.update(valuation_ms=T,trading_ms=T)
    for side in (before,after):
        side["funding"][0]["ccy"]="BTC";side["spot"][0]["ccy"]="BTC"
    after["funding"][0]["bal"]="95";after["spot"][0]["cashBal"]="905"
    rows=_set_bills(f,0,[bill("funding",10,T-1,"131","-5","95",ccy="BTC")],
                    [bill("trading",11,T-1,"1","5","905",ccy="BTC",**{"from":"6","to":"18","subType":"11"})])
    assert a.cashflow(before,after,rows,True)[1]=="reconciled_candidate"
    with pytest.raises(ValueError): s._expected_flows(rows,_flow_rows(rows,h("btc")))
    # Cross-account pair cannot be accepted as within-account cash continuity.
    _funding_prior(f,0,"105");_trading_prior(f,1,"895")
    f0=_set_bills(f,0,[bill("funding",20,T-1,"131","-5","100")],[])
    f1=_set_bills(f,1,[],[bill("trading",21,T-1,"1","5","900",**{"from":"6","to":"18","subType":"11"})])
    p=f["package"];pair=h("cross")
    p["primary"]["accounts"][0]["dimensions"]["cash_flows"]=_flow_rows(f0,pair)
    _sync_flow(f,keys,signers,1,_flow_rows(f1,pair))
    assert e.verify_package(p,trust=trust,now_ms=T)["status"]=="fixture_evidence_candidate"
    assert _result(f,trust,anchors)["status"]=="blocked"


def test_cross_account_duplicate_nonflow_bill(hour):
    f,trust,_,anchors,signers=hour
    for i in (0,1):
        _trading_prior(f,i,"899")
        _set_bills(f,i,[],[bill("trading",20,T-1,"2","1","900")])
    _resign(f,signers)
    assert _result(f,trust,anchors)["status"]=="blocked"
    _set_bills(f,1,[],[bill("trading",21,T-1,"2","1","900")])
    _resign(f,signers)
    assert _result(f,trust,anchors)["status"]=="fixture_hour_candidate"


def _next_package(p,keys,delta,seq):
    p2=deepcopy(p);_shift(p2,delta)
    _edit(p2,keys,"certificate",serial=h("hour "+str(seq)))
    _edit(p2,keys,"revocations",sequence=seq);_sign_package(p2,keys)
    return p2


def _record_hours(tmp_path,frames,trust,keys,*,live=False,monkeypatch=None):
    p=frames[0]["package"];scope=p["mode"]["scope_tag"];origin=p["mode"]["origin"]
    now=[p["primary"]["valuation_ms"]]
    params=dict(scope_tag=scope,origin=origin,trust=trust,allow_local=True,allow_live=live)
    if live: monkeypatch.setattr(j.time,"time_ns",lambda:now[0]*1_000_000)
    else: params["clock"]=lambda:now[0]
    genesis=j.initial_checkpoint(scope_tag=scope,origin=origin,trust=trust)
    journal=j.EvidenceJournal(_dir(tmp_path/"hourly-journal"),**params,expected_checkpoint=genesis,create=True)
    vault=v.CheckpointVault(_dir(tmp_path/"hourly-vault"),**params,expected_checkpoint=genesis,create=True)
    head=genesis
    for f in frames:
        p=f["package"];now[0]=p["primary"]["valuation_ms"]
        head=journal.record_revocations(p["revocations"],expected_checkpoint=head)["checkpoint"]
        head=journal.record_candidate(p,expected_checkpoint=head)["checkpoint"]
    vault.advance(journal,expected_previous=genesis,expected_checkpoint=head)
    return journal,vault,head,genesis,params,now


def test_shadow_accepts_nonempty_usd_cashflows(tmp_path,hour):
    f,trust,keys,anchors,signers=hour
    p2=_next_package(f["package"],keys,H,1);row=p2["primary"]["accounts"][0]
    tag=row["scope_tag"];changed=_account(tag,funding="105",trading="905")
    changed["projection"].update(valuation_ms=T+H,trading_ms=T+H)
    p2["primary"]["accounts"][0]=changed;p2["reference"]["accounts"]=deepcopy(p2["primary"]["accounts"])
    _sign_package(p2,keys);f2=_frame(p2,signers)
    f2["previous"]=[{"scope_tag":x["scope_tag"],"projection":deepcopy(x["projection"])} for x in f["package"]["primary"]["accounts"]]
    bills=_set_bills(f2,0,[bill("funding",12,T+H,"1","10","105"),bill("funding",10,T+H-1,"131","-5","95")],
                    [bill("trading",11,T+H-1,"1","5","905",**{"from":"6","to":"18","subType":"11"})])
    _sync_flow(f2,keys,signers,0,_flow_rows(bills,h("hour transfer")))
    assert _result(f2,trust,anchors)["status"]=="fixture_hour_candidate"
    frames=[f,f2];journal,vault,head,*_=_record_hours(tmp_path,frames,trust,keys)
    out=s.accept_shadow(journal,vault,frames=frames,expected_checkpoint=head,trust=anchors,allow_local=True)
    assert out["status"]=="fixture_shadow_candidate" and out["real_nav_authorized"] is False


def test_cross_account_swapped_transfer_ids(hour):
    f,trust,keys,anchors,signers=hour;p=f["package"]
    for i in (0,1):
        _funding_prior(f,i,"105");_trading_prior(f,i,"895")
        rows=_set_bills(f,i,[bill("funding",10+i,T-1,"131","-5","100")],
                        [bill("trading",20+i,T-1,"1","5","900",**{"from":"6","to":"18","subType":"11"})])
        flows=_flow_rows(rows,h("pair"+str(i)))
        p["primary"]["accounts"][i]["dimensions"]["cash_flows"]=flows
    _sync_flow(f,keys,signers,1,p["primary"]["accounts"][1]["dimensions"]["cash_flows"])
    assert _result(f,trust,anchors)["status"]=="fixture_hour_candidate"
    for i,row in enumerate(p["primary"]["accounts"]):
        for flow in row["dimensions"]["cash_flows"]:
            if flow["amount"]=="5": flow["transfer_id"]=h("pair"+str(1-i))
    _sync_flow(f,keys,signers,1,p["primary"]["accounts"][1]["dimensions"]["cash_flows"])
    assert e.verify_package(p,trust=trust,now_ms=T)["status"]=="fixture_evidence_candidate"
    assert _result(f,trust,anchors)["status"]=="blocked"


def test_live_shaped_hour_shadow_and_replay(tmp_path,hour,monkeypatch):
    f,trust,keys,anchors,signers=hour;p=f["package"]
    p["mode"]["origin"]="okx"
    for k in ("primary","reference","roster"): p[k]["origin"]="okx"
    p["quote_batch"]["origin"]="public_trade"
    for row in p["quote_batch"]["quotes"]: row["origin"]="public_trade"
    _sign_package(p,keys)
    scope=p["mode"]["scope_tag"];gen=j.initial_checkpoint(scope_tag=scope,origin="okx",trust=trust)
    opts=dict(scope_tag=scope,origin="okx",trust=trust,expected_checkpoint=gen,allow_local=True)
    with pytest.raises(ValueError): v.CheckpointVault("unread",**opts,allow_live=True)
    monkeypatch.setenv(c.LIVE_GATE,"1")
    with pytest.raises(ValueError): v.CheckpointVault("unread",**opts)
    with pytest.raises(ValueError): v.CheckpointVault("unread",**opts,allow_live=True,clock=lambda:T)
    with pytest.raises(ValueError): c.replay_raw_pages(key=KEY,scope_tag=scope,from_ms=T-H,valuation_ms=T,source="funding",
                           pages=[],origin="okx",allow_local=True)
    f=_frame(p,signers)
    assert s.verify_hour(f,evidence_trust=trust,trust=anchors,at_ms=T,allow_local=True,allow_live=True)["status"]=="blocked"
    monkeypatch.setenv(e.LIVE_GATE,"1")
    assert s.verify_hour(f,evidence_trust=trust,trust=anchors,at_ms=T,allow_local=True)["status"]=="blocked"
    out=s.verify_hour(f,evidence_trust=trust,trust=anchors,at_ms=T,allow_local=True,allow_live=True)
    assert out["status"]=="signed_hour_candidate_only" and out["real_nav_authorized"] is False
    f2=_frame(_next_package(p,keys,H,1),signers);frames=[f,f2]
    journal,vault,head,*_=_record_hours(tmp_path,frames,trust,keys,live=True,monkeypatch=monkeypatch)
    args=dict(frames=frames,expected_checkpoint=head,trust=anchors,allow_local=True)
    with pytest.raises(ValueError): s.accept_shadow(journal,vault,**args)
    monkeypatch.delenv(e.LIVE_GATE)
    assert s.accept_shadow(journal,vault,**args,allow_live=True)["status"]=="blocked"
    monkeypatch.setenv(e.LIVE_GATE,"1")
    monkeypatch.delenv(c.LIVE_GATE)
    with pytest.raises(ValueError): s.accept_shadow(journal,vault,**args,allow_live=True)
    monkeypatch.setenv(c.LIVE_GATE,"1")
    out=s.accept_shadow(journal,vault,**args,allow_live=True)
    assert out["status"]=="signed_shadow_candidate_only" and out["real_nav_authorized"] is False


def test_active_revocation_and_fork(history,hour,tmp_path):
    journal,vault,head,first,gen,params,now,frames,anchors,backup=history
    _,_,keys,_,_=hour
    # A fork shares the same pin and enough records, but diverges from the
    # already retained fourth event. All fork entries remain validly signed.
    fork=j.EvidenceJournal(backup,**params,expected_checkpoint=first)
    alternate=deepcopy(frames[1]["package"])
    _edit(alternate,keys,"certificate",serial=h("fork certificate"))
    forkhead=fork.record_revocations(alternate["revocations"],expected_checkpoint=first)["checkpoint"]
    forkhead=fork.record_candidate(alternate,expected_checkpoint=forkhead)["checkpoint"]
    assert fork.audit(expected_checkpoint=forkhead)["records"]==4
    with pytest.raises(ValueError): vault.advance(fork,expected_previous=head,expected_checkpoint=forkhead)
    assert vault.inspect(expected_checkpoint=head)["checkpoint"]==head
    longer=deepcopy(alternate)
    _edit(longer,keys,"revocations",sequence=2)
    longerhead=fork.record_revocations(longer["revocations"],expected_checkpoint=forkhead)["checkpoint"]
    assert fork.audit(expected_checkpoint=longerhead)["records"]==5
    with pytest.raises(ValueError): vault.advance(fork,expected_previous=head,expected_checkpoint=longerhead)
    assert vault.inspect(expected_checkpoint=head)["checkpoint"]==head
    latest=deepcopy(frames[1]["package"])
    _edit(latest,keys,"revocations",sequence=2,revoked_serials=[frames[0]["package"]["certificate"]["body"]["serial"]])
    newhead=journal.record_revocations(latest["revocations"],expected_checkpoint=head)["checkpoint"]
    vault.advance(journal,expected_previous=head,expected_checkpoint=newhead)
    assert journal.audit(expected_checkpoint=newhead)["revocations_current"] is True
    assert s.accept_shadow(journal,vault,frames=frames,expected_checkpoint=newhead,trust=anchors,allow_local=True)["status"]=="blocked"


def test_actual_24_hour_limit(tmp_path,hour):
    f,trust,keys,anchors,signers=hour;p=f["package"]
    frames=[f]+[_frame(_next_package(p,keys,i*H,i),signers) for i in range(1,25)]
    journal,vault,head,*_=_record_hours(tmp_path,frames,trust,keys)
    args=dict(expected_checkpoint=head,trust=anchors,allow_local=True)
    out=s.accept_shadow(journal,vault,frames=frames[1:],**args)
    assert out["status"]=="fixture_shadow_candidate" and out["hours_checked"]==24
    assert s.accept_shadow(journal,vault,frames=frames,**args)["status"]=="blocked"


def test_exact_frame_size_bound_before_signature(hour,monkeypatch):
    f,trust,_,anchors,_=hour
    size=len(canonical(f))
    monkeypatch.setattr(s,"MAX_FRAME",size)
    assert _result(f,trust,anchors)["status"]=="fixture_hour_candidate"
    monkeypatch.setattr(s,"MAX_FRAME",size-1)
    monkeypatch.setattr(e,"verify_package",lambda *a,**kw:pytest.fail("signature before size bound"))
    assert _result(f,trust,anchors)["status"]=="blocked"
    assert size<1_000_000


@pytest.mark.parametrize("count",[0,128,129])
def test_nonstable_price_coverage_bounds(hour,count):
    f,trust,keys,anchors,signers=hour;p=f["package"]
    # Use exact account manifest with no derivative currency or a fully
    # balanced independent earn inventory containing the requested currencies.
    for row in p["primary"]["accounts"]:
        row["projection"]["positions"]=[];row["dimensions"]["positions"]=[];row["dimensions"]["settlement"]=[]
    currencies=["X"+str(i) for i in range(count)]
    # Spread coverage over two accounts so 129 currencies do not violate
    # the unrelated per-dimension 128-row cap.
    for row,coins in zip(p["primary"]["accounts"],(currencies[:64],currencies[64:])):
        row["dimensions"]["earn"]=[dict(ccy=x,amount="1",usd="1") for x in sorted(coins)]
        row["projection"]["valuation"]["earn"]=str(len(coins));row["projection"]["all_accounts_total"]=str(1005+len(coins))
    p["reference"]["accounts"]=deepcopy(p["primary"]["accounts"]);_sign_package(p,keys)
    f=_frame(p,signers)
    quotes=[dict(ccy=x,usd_price="1",observed_ms=T,received_ms=T) for x in sorted(currencies)]
    for role in ("price_a","price_b"): _resign_role(f,signers,role,quotes=deepcopy(quotes))
    assert e.verify_package(p,trust=trust,now_ms=T)["status"]=="fixture_evidence_candidate"
    if count==129:
        assert _result(f,trust,anchors)["status"]=="blocked"
    else:
        out=_result(f,trust,anchors)
        assert out["status"]=="fixture_hour_candidate" and out["nonstable_prices_checked"]==count
        if count==0:
            f["price_a"]["signature"]="0"*128
            assert _result(f,trust,anchors)["status"]=="blocked"


def test_real_frame_byte_limit_before_signature(hour,monkeypatch):
    f,trust,_,anchors,_=hour
    assert s.MAX_FRAME==1_000_000
    f["price_a"]["signature"]="0"*(s.MAX_FRAME+1)
    monkeypatch.setattr(e,"verify_package",lambda *a,**kw:pytest.fail("oversize frame reached signature verification"))
    assert _result(f,trust,anchors)["status"]=="blocked"


def test_nonusd_internal_transfer_blocked_in_full_frame(hour):
    f,trust,keys,anchors,signers=hour;p=f["package"];row=p["primary"]["accounts"][0]
    # A coherent BTC book projection is allowed by the independent evidence
    # schema and by the per-currency replay. USD shadow flow proof is not.
    row["projection"]["funding"][0]["ccy"]="BTC"
    row["projection"]["spot"][0]["ccy"]="BTC"
    for dim in ("funding","trading","liabilities","collateral"):
        row["dimensions"][dim][0]["ccy"]="BTC"
    p["reference"]["accounts"]=deepcopy(p["primary"]["accounts"]);_sign_package(p,keys)
    f=_frame(p,signers)
    _funding_prior(f,0,"105");_trading_prior(f,0,"895")
    bills=_set_bills(f,0,[bill("funding",10,T-1,"131","-5","100",ccy="BTC")],
                [bill("trading",11,T-1,"1","5","900",ccy="BTC",**{"from":"6","to":"18","subType":"11"})])
    _sync_flow(f,keys,signers,0,_flow_rows(bills,h("btc-transfer")))
    assert e.verify_package(p,trust=trust,now_ms=T)["status"]=="fixture_evidence_candidate"
    assert a.cashflow(f["previous"][0]["projection"],f["captures"][0]["capture"]["snapshot"],bills,True)[1]=="reconciled_candidate"
    assert _result(f,trust,anchors)["status"]=="blocked"


def test_cashflow_timestamp_mismatch_after_valid_manifest(hour):
    f,trust,keys,anchors,signers=hour;p=f["package"]
    _funding_prior(f,0,"95")
    bills=_set_bills(f,0,[bill("funding",10,T,"1","5","100")],[])
    flows=_flow_rows(bills)
    _sync_flow(f,keys,signers,0,flows)
    assert _result(f,trust,anchors)["status"]=="fixture_hour_candidate"
    flows=deepcopy(flows);flows[0]["observed_ms"]=T-1
    _sync_flow(f,keys,signers,0,flows)
    assert e.verify_package(p,trust=trust,now_ms=T)["status"]=="fixture_evidence_candidate"
    assert _result(f,trust,anchors)["status"]=="blocked"


def test_dangling_peer_link_before_creation(tmp_path,hour):
    f,trust,_,_,_=hour;scope=f["package"]["mode"]["scope_tag"]
    params=dict(scope_tag=scope,origin="fixture",trust=trust,allow_local=True,clock=lambda:T)
    genesis=j.initial_checkpoint(scope_tag=scope,origin="fixture",trust=trust)
    directory=_dir(tmp_path/"private")
    try:
        (directory/(j.DB_NAME+"-wal")).symlink_to(directory/"missing")
    except (OSError,NotImplementedError):
        pytest.skip("Symlink creation unavailable")
    with pytest.raises(ValueError): v.CheckpointVault(directory,**params,expected_checkpoint=genesis,create=True)
    assert not (directory/v.DB_NAME).exists()
