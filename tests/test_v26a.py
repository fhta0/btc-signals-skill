"""Deployment pilot: no transport, no real credentials, no paid calls."""
from copy import deepcopy
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sys
import time
import zipfile
from fractions import Fraction

import pytest
import httpx

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
from crypto_advisor import deployment as d, shadow_acceptance as s, shadow_collection as c, evidence_validation as e
from crypto_advisor.contracts import canonical
from tests.test_v25d1 import candidate, T, h
from tests.test_v25d2 import evidence, _sign_package
from tests.test_v25d3 import hour, gates, _frame, _resign_role, _dir

@pytest.fixture(autouse=True)
def deployment_gates(monkeypatch):
    monkeypatch.setenv(d.GATE,"1")
    monkeypatch.delenv(d.LIVE_GATE,raising=False)
    monkeypatch.setattr(httpx,"HTTPTransport",lambda **kw:pytest.fail("network"))
    for n in d.CREDENTIALS: monkeypatch.delenv(n,raising=False)

def _private(tmp_path):
    path=tmp_path/"private";path.mkdir(mode=0o700);return path

def _write(path,value):
    path.write_text(canonical(value),encoding="ascii");path.chmod(0o600)

def test_init_doctor_redaction_and_no_overwrite(tmp_path,monkeypatch,capsys):
    directory=_private(tmp_path)
    monkeypatch.delenv(d.GATE)
    with pytest.raises(ValueError): d.initialize(directory,allow_local=True)
    assert not (directory/d.CONFIG).exists()
    monkeypatch.setenv(d.GATE,"1")
    assert d.initialize(directory,allow_local=True)["status"]=="initialized"
    before=(directory/d.CONFIG).read_bytes()
    with pytest.raises(ValueError): d.initialize(directory,allow_local=True)
    for n in d.CREDENTIALS: monkeypatch.setenv(n,"SENSITIVE_SENTINEL")
    assert d.main(["doctor","--directory",str(directory),"--allow-local"])==0
    out=capsys.readouterr().out;assert "SENSITIVE_SENTINEL" not in out and str(directory) not in out
    assert json.loads(out)["credential_variables_present"] is True
    assert (directory/d.CONFIG).read_bytes()==before

@pytest.mark.parametrize("bad",["unsafe_flag","paid","email","nonbool","unknown","duplicate","huge"])
def test_config_fail_closed(tmp_path,bad):
    directory=_private(tmp_path);d.initialize(directory,allow_local=True)
    cfg=deepcopy(d.DEFAULT)
    if bad=="unsafe_flag": cfg["allow_trading"]=True
    if bad=="paid": cfg["allow_paid_model"]=True
    if bad=="email": cfg["allow_email"]=True
    if bad=="nonbool": cfg["allow_live_read"]=1
    if bad=="unknown": cfg["secret"]="NOT_A_KEY"
    _write(directory/d.CONFIG,cfg)
    if bad=="duplicate": (directory/d.CONFIG).write_text('{"version":"2.6a.0","version":"2.6a.0"}')
    if bad=="huge": (directory/d.CONFIG).write_bytes(b" "*8193)
    with pytest.raises(ValueError): d.doctor(directory,allow_local=True)

def test_capture_gates_before_credentials_and_paths(tmp_path,monkeypatch):
    directory=_private(tmp_path);d.initialize(directory,allow_local=True)
    monkeypatch.setattr(c,"collect_readonly",lambda **kw:pytest.fail("called before consent"))
    for flag in (False,True):
        with pytest.raises(ValueError): d.capture_hour(directory,previous_ms=T,allow_local=True,allow_live=flag)
    monkeypatch.setenv(d.LIVE_GATE,"1");monkeypatch.setenv(c.LIVE_GATE,"1")
    monkeypatch.setenv("OKX_ADVISOR_V25C_READONLY","1")
    with pytest.raises(ValueError): d.capture_hour(directory,previous_ms=T,allow_local=True,allow_live=True)
    assert not (directory/d.CAPTURE).exists()

def _live_cfg(directory,monkeypatch):
    cfg=dict(d.DEFAULT,allow_live_read=True,windows_acl_acknowledged=True)
    _write(directory/d.CONFIG,cfg)
    for key in (d.LIVE_GATE,c.LIVE_GATE,e.LIVE_GATE,"OKX_ADVISOR_V25C_READONLY"):
        monkeypatch.setenv(key,"1")

def _priced(hour):
    f,trust,keys,anchors,signers=hour;p=f["package"]
    for row in p["primary"]["accounts"]:
        # A real price-matched BTC earn row; margin/asset/liability values
        # remain mixed USD and a simple BTC-USDT SWAP.
        row["dimensions"]["earn"]=[dict(ccy="BTC",amount="0.0004",usd="20")]
        pos=row["projection"]["positions"][0]
        pos["markPx"]="50000";row["dimensions"]["positions"]=[deepcopy(pos)]
        from crypto_advisor.account_ledger import _digest
        row["dimensions"]["settlement"]=[dict(position_hash=_digest(pos),ccy="USDT")]
    p["reference"]["accounts"]=deepcopy(p["primary"]["accounts"]);_sign_package(p,keys)
    return _frame(p,signers),trust,keys,anchors,signers

def _probe(f,trust,anchors,live=False):
    return d.verify_hour(f,evidence_trust=trust,trust=anchors,at_ms=T,allow_local=True,allow_live=live)

def test_independent_market_values_are_not_nav(hour):
    f,trust,_,anchors,_=_priced(hour)
    r=_probe(f,trust,anchors);assert r["status"]=="fixture_deployment_candidate"
    assert r["market_usd_intervals"]["earn"]==["40","40"] and r["positions_checked"]==2
    assert r["real_nav_authorized"] is False and r["reconciliation_changed"] is False

@pytest.mark.parametrize("bad",["asset","mark","future","divergent","old"])
def test_price_gate_blocks(hour,bad):
    f,trust,keys,anchors,signers=_priced(hour);p=f["package"]
    if bad in ("asset","mark"):
        row=p["primary"]["accounts"][0]
        if bad=="asset": row["dimensions"]["earn"][0]["amount"]="0.004"
        else:
            from crypto_advisor.account_ledger import _digest
            pos=row["projection"]["positions"][0];pos["markPx"]="100"
            row["dimensions"]["positions"]=[deepcopy(pos)]
            row["dimensions"]["settlement"]=[dict(position_hash=_digest(pos),ccy="USDT")]
        p["reference"]["accounts"]=deepcopy(p["primary"]["accounts"]);_sign_package(p,keys)
        f=_frame(p,signers)
        assert s.verify_hour(f,evidence_trust=trust,trust=anchors,at_ms=T,allow_local=True)["status"]=="fixture_hour_candidate"
    else:
        quotes=deepcopy(f["price_a"]["body"]["quotes"])
        if bad=="future": quotes[0]["observed_ms"]=T+1
        elif bad=="divergent": quotes[0]["usd_price"]="52000"
        else: quotes[0]["observed_ms"]=T-60_001
        _resign_role(f,signers,"price_a",quotes=quotes)
    assert _probe(f,trust,anchors)["status"]=="blocked"

def _real(hour,monkeypatch,directory,*,multi=False):
    f,trust,keys,anchors,signers=_priced(hour);p=f["package"]
    _live_cfg(directory,monkeypatch)
    if not multi:
        scope=p["mode"]["scope_tag"]
        for k in ("primary","reference"):
            p[k]["accounts"]=[row for row in p[k]["accounts"] if row["scope_tag"]==scope]
        p["roster"]["accounts"]=[scope]
    p["mode"]["origin"]="okx"
    for k in ("primary","reference","roster"): p[k]["origin"]="okx"
    p["quote_batch"]["origin"]="public_trade"
    for row in p["quote_batch"]["quotes"]: row["origin"]="public_trade"
    _sign_package(p,keys)
    _write(directory/d.TRUST,dict(evidence_trust=trust,shadow_trust=anchors,expected_scope_tag=p["mode"]["scope_tag"]))
    return _frame(p,signers),trust,anchors

def test_authorized_mock_capture_and_acceptance(tmp_path,hour,monkeypatch,capsys):
    directory=_private(tmp_path);d.initialize(directory,allow_local=True)
    f,trust,anchors=_real(hour,monkeypatch,directory)
    cap=f["captures"][0]
    monkeypatch.setenv(d.KEY_NAME,"ab"*32)
    calls=[]
    def fake_collect(**kw):
        assert kw["allow_live"] is True and kw["allow_local"] is True
        calls.append(1);return cap
    monkeypatch.setattr(c,"collect_readonly",fake_collect)
    assert d.capture_hour(directory,previous_ms=T-c.HOUR,allow_local=True,allow_live=True)["status"]=="private_capture_written"
    assert len(calls)==1
    with pytest.raises(ValueError): d.capture_hour(directory,previous_ms=T-c.HOUR,allow_local=True,allow_live=True)
    assert len(calls)==1
    _write(directory/d.TRUST,dict(evidence_trust=trust,shadow_trust=anchors,expected_scope_tag=f["package"]["mode"]["scope_tag"]))
    _write(directory/d.FRAME,f);monkeypatch.setattr(time,"time_ns",lambda:T*1_000_000)
    assert d.main(["accept-hour","--directory",str(directory),"--allow-local","--allow-live"])==0
    out=capsys.readouterr().out
    assert json.loads(out)["status"]=="signed_deployment_candidate_only"
    assert "market_usd" not in out and cap["scope_tag"] not in out and "ab"*32 not in out
    # Local capture match is essential.
    _write(directory/d.CAPTURE,f["captures"][0]|{"scope_tag":h("wrong")})
    assert d.main(["accept-hour","--directory",str(directory),"--allow-local","--allow-live"])==2
    assert json.loads(capsys.readouterr().out)["status"]=="blocked"

def test_installer_preflight_and_isolated_commands(tmp_path,monkeypatch):
    source=Path(__file__).resolve().parents[1]/"deploy"/"install.py"
    spec=importlib.util.spec_from_file_location("deploy_install",source)
    mod=importlib.util.module_from_spec(spec);spec.loader.exec_module(mod)
    root=tmp_path/"runtime-root";root.mkdir(mode=0o700)
    house=tmp_path/"wheelhouse";house.mkdir(mode=0o700)
    wheel=house/"crypto_investment_advisor-test.whl";_fake_wheel(wheel)
    digest=hashlib.sha256(wheel.read_bytes()).hexdigest()
    with pytest.raises(ValueError): mod.install(root,wheel,house,"0"*64,windows_acl_acknowledged=True)
    assert mod.install(root,wheel,house,digest.upper(),windows_acl_acknowledged=True)=="preflight_ok"
    assert not (root/"runtime").exists()
    calls=[]
    monkeypatch.setenv("OKX_API_SECRET","SENSITIVE_SENTINEL")
    monkeypatch.setenv("PIP_INDEX_URL","SENSITIVE_SENTINEL")
    monkeypatch.setattr(mod.subprocess,"run",lambda args,**kw:calls.append((args,kw)))
    assert mod.install(root,wheel,house,digest,apply=True,windows_acl_acknowledged=True)=="installed_offline"
    assert len(calls)==4 and "--no-index" in calls[1][0] and "--only-binary=:all:" in calls[1][0]
    assert "--isolated" not in calls[1][0] and calls[1][1]["env"]["PIP_CONFIG_FILE"]==os.devnull
    assert str(wheel) not in [str(x) for x in calls[1][0]]
    assert Path(calls[1][0][-1]).read_bytes()==wheel.read_bytes()
    assert "-c" in calls[2][0]
    assert all("SENSITIVE_SENTINEL" not in str(kw["env"]) for _,kw in calls)
    with pytest.raises(ValueError): mod.install(root,wheel,house,digest,apply=True,windows_acl_acknowledged=True)

def _fake_wheel(path,requires=None):
    with zipfile.ZipFile(path,"w") as z:
        z.writestr("fake-1.dist-info/METADATA","Name: fake\nVersion: 1\n"+("Requires-Dist: "+requires+"\n" if requires else ""))
    return path


def _installer():
    source=Path(__file__).resolve().parents[1]/"deploy"/"install.py"
    spec=importlib.util.spec_from_file_location("deploy_install",source)
    mod=importlib.util.module_from_spec(spec);spec.loader.exec_module(mod);return mod


@pytest.mark.parametrize("bad",["sub_capture","sub_saved","multi_master","duplicate","trust_scope"])
def test_real_master_binding(tmp_path,hour,monkeypatch,bad):
    directory=_private(tmp_path);d.initialize(directory,allow_local=True)
    f,trust,anchors=_real(hour,monkeypatch,directory,multi=bad in ("sub_capture","sub_saved","multi_master"))
    cap=f["captures"][0]
    if bad in ("sub_capture","sub_saved"):
        cap=next(x for x in f["captures"] if x["mode"]["account_role"]=="subaccount")
    elif bad=="multi_master":
        cap=next(x for x in f["captures"] if x["mode"]["account_role"]=="master")
    monkeypatch.setenv(d.KEY_NAME,"ab"*32)
    monkeypatch.setattr(c,"collect_readonly",lambda **kw:cap)
    if bad=="sub_capture":
        with pytest.raises(ValueError): d.capture_hour(directory,previous_ms=T-c.HOUR,allow_local=True,allow_live=True)
        assert not (directory/d.CAPTURE).exists()
        return
    _write(directory/d.CAPTURE,cap)
    if bad=="duplicate": f["captures"].append(deepcopy(cap))
    if bad=="trust_scope": _write(directory/d.TRUST,dict(evidence_trust=trust,shadow_trust=anchors,expected_scope_tag=h("wrong")))
    _write(directory/d.FRAME,f);monkeypatch.setattr(time,"time_ns",lambda:T*1_000_000)
    assert d.accept_hour(directory,allow_local=True,allow_live=True)["status"]=="blocked"


@pytest.mark.parametrize("bad",["zero","uppercase","acl","missing_trust"])
def test_live_fine_grained_gates(tmp_path,hour,monkeypatch,bad,capsys):
    directory=_private(tmp_path);d.initialize(directory,allow_local=True)
    f,_,_=_real(hour,monkeypatch,directory)
    monkeypatch.setenv(d.KEY_NAME,"0"*64 if bad=="zero" else "AB"*32 if bad=="uppercase" else "ab"*32)
    if bad=="acl":
        monkeypatch.setattr(d,"_is_windows",lambda:True)
        _write(directory/d.CONFIG,dict(d.DEFAULT,allow_live_read=True))
    if bad=="missing_trust": (directory/d.TRUST).unlink()
    monkeypatch.setattr(c,"collect_readonly",lambda **kw:pytest.fail("called before gate"))
    with pytest.raises(ValueError): d.capture_hour(directory,previous_ms=T-c.HOUR,allow_local=True,allow_live=True)
    assert not (directory/d.CAPTURE).exists()
    if bad=="acl":
        _write(directory/d.CAPTURE,f["captures"][0]);_write(directory/d.FRAME,f)
        assert d.accept_hour(directory,allow_local=True,allow_live=True)["status"]=="blocked"


@pytest.mark.parametrize("op",["init","doctor"])
@pytest.mark.parametrize("extra",[["--allow-live"],["--previous-ms","1"]])
def test_cli_argument_exclusion(tmp_path,op,extra,capsys):
    assert d.main([op,"--directory",str(_private(tmp_path)),"--allow-local",*extra])==2
    assert json.loads(capsys.readouterr().out)["status"]=="blocked"


@pytest.mark.parametrize("role",["earn","liabilities","collateral"])
@pytest.mark.parametrize("edge",["low","high","below","above"])
def test_exact_book_band(hour,role,edge):
    f,*_=_priced(hour)
    for name in ("price_a","price_b"):
        f[name]["body"]["quotes"][0]["usd_price"]="1001" if name=="price_a" else "1002.996"
    row=f["package"]["primary"]["accounts"][0]
    row["dimensions"][role]=[dict(ccy="BTC",amount="1",usd={"low":"990.98","high":"1013.03596","below":"990.9799","above":"1013.03606"}[edge])]
    # Unit of the post-signature valuation gate: no fake signatures substituted
    # for end-to-end validation. Other tests use re-signed independent frames.
    for r in f["package"]["primary"]["accounts"]:
        r["dimensions"]["positions"]=[]
        if r is not row or role!="earn": r["dimensions"]["earn"]=[]
    if edge in ("below","above"):
        with pytest.raises(ValueError): d._market_values(f)
    else:
        out=d._market_values(f)["market_usd_intervals"][role]
        # USD collateral/debt of second account remains separate.
        if role=="earn": assert out==["1001","1002.996"]
        elif role=="liabilities": assert out==["1011","1012.996"]
        else: assert out==["1006","1007.996"]


@pytest.mark.parametrize("mark,ok",[("990",True),("1014.04",True),("989.9999",False),("1014.0401",False)])
def test_asymmetric_mark_band(hour,mark,ok):
    f,*_=_priced(hour)
    for name,price in (("price_a","1001"),("price_b","1002.996")):
        f[name]["body"]["quotes"][0]["usd_price"]=price
    for q in f["package"]["quote_batch"]["quotes"]:
        if q["pair"]=="USDT-USD": q["price"]="0.999" if q["source"]==e.SOURCES[0] else "1.001"
    for row in f["package"]["primary"]["accounts"]:
        row["dimensions"]["earn"]=[]
        row["dimensions"]["positions"][0]["markPx"]=mark
    if ok: assert d._market_values(f)["positions_checked"]==2
    else:
        with pytest.raises(ValueError): d._market_values(f)


def _sync(f,keys,signers):
    from crypto_advisor.account_ledger import _digest
    p=f["package"]
    for row in p["primary"]["accounts"]:
        pos=row["projection"]["positions"]
        row["dimensions"]["positions"]=deepcopy(pos)
        row["dimensions"]["settlement"]=sorted([dict(position_hash=_digest(x),ccy=x["ccy"]) for x in pos],key=lambda x:x["position_hash"])
    p["reference"]["accounts"]=deepcopy(p["primary"]["accounts"])
    _sign_package(p,keys)
    return _frame(p,signers)


@pytest.mark.parametrize("bad",["futures","four_parts","same_coin","settlement","inverse","cross","zero_notional","negative_notional"])
def test_unsupported_positions(hour,bad):
    f,trust,keys,anchors,signers=_priced(hour)
    pos=f["package"]["primary"]["accounts"][0]["dimensions"]["positions"][0]
    changes={
        "futures":{"instType":"FUTURES","instId":"BTC-USDT-270326"},
        "four_parts":{"instId":"BTC-USDT-X-SWAP"},"same_coin":{"instId":"BTC-BTC-SWAP","ccy":"BTC"},
        "settlement":{"ccy":"BTC"},"inverse":{"instId":"BTC-USD-SWAP","ccy":"BTC"},
        "cross":{"instId":"ETH-BTC-SWAP","ccy":"BTC"},"zero_notional":{"notionalUsd":"0"},"negative_notional":{"notionalUsd":"-1"}}
    pos.update(changes[bad])
    with pytest.raises(ValueError): d._market_values(f)
    if bad in ("futures","settlement","zero_notional","negative_notional","inverse"):
        f["package"]["primary"]["accounts"][0]["projection"]["positions"][0]=deepcopy(pos)
        signed=_sync(f,keys,signers)
        assert _probe(signed,trust,anchors)["status"]=="blocked"


@pytest.mark.parametrize("short",["net","short"])
@pytest.mark.parametrize("bad",[False,True])
def test_nonstable_debt_collateral_short(hour,short,bad):
    f,trust,keys,anchors,signers=_priced(hour);p=f["package"]
    if short=="short": p["mode"]["position_mode"]="long_short_mode"
    for row in p["primary"]["accounts"]:
        dims=row["dimensions"]
        dims["trading"]=[dict(ccy="BTC",amount="0.182" if bad else "0.0182",usd="910")]
        dims["liabilities"]=[dict(ccy="BTC",amount="0.002" if bad else "0.0002",usd="10")]
        dims["collateral"]=[dict(ccy="BTC",amount="0.001" if bad else "0.0001",usd="5")]
        qty="0.18" if bad else "0.018"
        row["projection"]["spot"]=[dict(ccy="BTC",cashBal=qty,eq=qty,eqUsd="900",spotBal=None)]
        pos=row["projection"]["positions"][0];pos.update(posSide=short,pos="-1" if short=="net" else "1")
    signed=_sync(f,keys,signers)
    assert s.verify_hour(signed,evidence_trust=trust,trust=anchors,at_ms=T,allow_local=True)["status"]=="fixture_hour_candidate"
    out=_probe(signed,trust,anchors)
    if bad: assert out["status"]=="blocked"
    else:
        assert out["status"]=="fixture_deployment_candidate"
        assert out["market_usd_intervals"]["liabilities"]==["20","20"]
        assert out["market_usd_intervals"]["collateral"]==["10","10"]
        assert out["market_usd_intervals"]["trading"]==["1820","1820"]


@pytest.mark.parametrize("bad",["root_repo","git_ancestor","outside_wheel","symlink","hardlink","invalid_name","empty","source_mode","wheel_mode","direct_dependency"])
def test_install_reject_paths(tmp_path,monkeypatch,bad,capsys):
    mod=_installer();root=tmp_path/"root";root.mkdir(mode=0o700)
    house=tmp_path/"house";house.mkdir(mode=0o700)
    wheel=_fake_wheel(house/"crypto_investment_advisor-test.whl")
    if bad=="root_repo": monkeypatch.setattr(mod,"ROOT",root)
    elif bad=="git_ancestor": (tmp_path/".git").mkdir()
    elif bad=="outside_wheel": wheel=_fake_wheel(tmp_path/wheel.name)
    elif bad=="symlink":
        other=house/"extra.whl"
        try: other.symlink_to(wheel)
        except OSError: pytest.skip("symlink unavailable")
    elif bad=="hardlink":
        try: os.link(wheel,house/"extra.whl")
        except OSError: pytest.skip("hard link unavailable")
    elif bad=="invalid_name": wheel.rename(house/"invalid+.whl");wheel=house/"invalid+.whl"
    elif bad=="empty": wheel.write_bytes(b"")
    elif bad in ("source_mode","wheel_mode"):
        if os.name!="posix": pytest.skip("POSIX mode checks")
        (house if bad=="source_mode" else wheel).chmod(0o777)
    elif bad=="direct_dependency": _fake_wheel(wheel,"fake @ https://example.invalid/fake.whl")
    digest=hashlib.sha256(wheel.read_bytes()).hexdigest()
    monkeypatch.setattr(mod.subprocess,"run",lambda *args,**kw:pytest.fail("unsafe install invoked"))
    args=["--root",str(root),"--wheel",str(wheel),"--wheelhouse",str(house),"--sha256",digest,"--windows-acl-acknowledged","--apply"]
    assert mod.main(args)==2
    assert capsys.readouterr().out.strip()=="installation_blocked"


def test_installer_stages_all_and_detects_source_swap(tmp_path,monkeypatch):
    mod=_installer();root=tmp_path/"root";root.mkdir(mode=0o700);house=tmp_path/"house";house.mkdir(mode=0o700)
    wheel=_fake_wheel(house/"crypto_investment_advisor-test.whl");dep=_fake_wheel(house/"dep-1-py3-none-any.whl")
    original=wheel.read_bytes();other=dep.read_bytes();calls=[]
    def run(args,**kw):
        calls.append(args)
        if len(calls)==1:
            wheel.write_bytes(b"changed");dep.write_bytes(b"changed")
        elif len(calls)==2:
            loc=Path(args[-1]);assert loc.read_bytes()==original
            assert (loc.parent/dep.name).read_bytes()==other
            assert loc.parent!=house
    monkeypatch.setattr(mod.subprocess,"run",run)
    assert mod.install(root,wheel,house,hashlib.sha256(original).hexdigest(),apply=True,windows_acl_acknowledged=True)=="installed_offline"
    assert len(calls)==4


@pytest.mark.parametrize("name",["certification-evidence.sqlite3","shadow-checkpoint.sqlite3-wal","scheduler.sqlite3-shm","account-research.sqlite3","research.sqlite3-journal"])
def test_deployment_refuses_state_files(tmp_path,name):
    directory=_private(tmp_path);(directory/name).touch()
    with pytest.raises(ValueError): d.initialize(directory,allow_local=True)
    assert not (directory/d.CONFIG).exists()


def test_state_store_refuses_hour_files(tmp_path):
    from crypto_advisor import scheduler as q
    directory=_dir(tmp_path/"store")
    d.initialize(directory,allow_local=True)
    with pytest.raises(ValueError): q.Scheduler(directory,create=True)
    assert not (directory/q.DB_NAME).exists()


@pytest.mark.parametrize("name",[d.TRUST,d.CAPTURE,d.FRAME])
def test_doctor_corrupt_file_redacted(tmp_path,name):
    directory=_private(tmp_path);d.initialize(directory,allow_local=True)
    (directory/name).write_bytes(b"PRIVATE_SENTINEL")
    (directory/name).chmod(0o600)
    with pytest.raises(ValueError) as exc: d.doctor(directory,allow_local=True)
    assert "PRIVATE_SENTINEL" not in str(exc.value) and str(directory) not in str(exc.value)
    assert type(exc.value) is ValueError
    assert d.accept_hour(directory,allow_local=True)["status"]=="blocked"


def test_chain_rechecks_every_deployment_price(tmp_path,hour):
    from tests.test_v25d3 import _next_package,_record_hours
    f,trust,keys,anchors,signers=_priced(hour)
    p2=_next_package(f["package"],keys,c.HOUR,1);f2=_frame(p2,signers)
    journal,vault,head,*_=_record_hours(tmp_path,[f,f2],trust,keys)
    dirs=[]
    for i,frame in enumerate((f,f2)):
        path=tmp_path/str(i);path.mkdir(mode=0o700);dirs.append(path)
        d.initialize(path,allow_local=True)
        _write(path/d.TRUST,dict(evidence_trust=trust,shadow_trust=anchors,expected_scope_tag=frame["package"]["mode"]["scope_tag"]))
        _write(path/d.FRAME,frame)
    assert d.accept_deployment_shadow(journal,vault,directories=dirs,expected_checkpoint=head,allow_local=True)["status"]=="fixture_deployment_shadow_candidate"
    # Re-sign only independent price evidence with matching dual-source but
    # unreasonable book/mark. Old chain accepts; new wrapper must block.
    for role in ("price_a","price_b"):
        quotes=deepcopy(f2[role]["body"]["quotes"]);quotes[0]["usd_price"]="10000"
        _resign_role(f2,signers,role,quotes=quotes)
    assert s.accept_shadow(journal,vault,frames=[f,f2],expected_checkpoint=head,trust=anchors,allow_local=True)["status"]=="fixture_shadow_candidate"
    _write(dirs[1]/d.FRAME,f2)
    assert d.accept_deployment_shadow(journal,vault,directories=dirs,expected_checkpoint=head,allow_local=True)["status"]=="blocked"

def test_real_chain_rechecks_local_master_receipt(tmp_path,hour,monkeypatch):
    from tests.test_v25d3 import _next_package,_record_hours
    first=tmp_path/"one";first.mkdir(mode=0o700);d.initialize(first,allow_local=True)
    f,trust,anchors=_real(hour,monkeypatch,first)
    _,_,keys,_,signers=hour
    p2=_next_package(f["package"],keys,c.HOUR,1);f2=_frame(p2,signers)
    second=tmp_path/"two";second.mkdir(mode=0o700);d.initialize(second,allow_local=True);_live_cfg(second,monkeypatch)
    for directory,frame in [(first,f),(second,f2)]:
        _write(directory/d.TRUST,dict(evidence_trust=trust,shadow_trust=anchors,expected_scope_tag=frame["package"]["mode"]["scope_tag"]))
        _write(directory/d.FRAME,frame);_write(directory/d.CAPTURE,frame["captures"][0])
    journal,vault,head,*_=_record_hours(tmp_path,[f,f2],trust,keys,live=True,monkeypatch=monkeypatch)
    args=dict(directories=[first,second],expected_checkpoint=head,allow_local=True,allow_live=True)
    assert d.accept_deployment_shadow(journal,vault,**args)["status"]=="signed_deployment_shadow_candidate_only"
    _write(second/d.CAPTURE,f["captures"][0])
    assert d.accept_deployment_shadow(journal,vault,**args)["status"]=="blocked"


@pytest.mark.parametrize("phase",["between_preflight_copy","stage_after_venv"])
def test_installer_rejects_changed_wheel(tmp_path,monkeypatch,phase):
    mod=_installer();root=tmp_path/"root";root.mkdir(mode=0o700);house=tmp_path/"house";house.mkdir(mode=0o700)
    wheel=_fake_wheel(house/"crypto_investment_advisor-test.whl")
    digest=hashlib.sha256(wheel.read_bytes()).hexdigest()
    if phase=="between_preflight_copy":
        real=mod.preflight
        def preflight(*args,**kw):
            out=real(*args,**kw);_fake_wheel(wheel,"different");return out
        monkeypatch.setattr(mod,"preflight",preflight)
        monkeypatch.setattr(mod.subprocess,"run",lambda *a,**k:pytest.fail("install called"))
    else:
        calls=[]
        def run(args,**kw):
            calls.append(args);_fake_wheel(root/"runtime"/"wheelhouse"/wheel.name,"changed")
            assert len(calls)==1
        monkeypatch.setattr(mod.subprocess,"run",run)
    with pytest.raises(ValueError): mod.install(root,wheel,house,digest,apply=True,windows_acl_acknowledged=True)


@pytest.mark.parametrize("link",["hard","dangling"])
def test_doctor_linked_files(tmp_path,link):
    directory=_private(tmp_path);d.initialize(directory,allow_local=True)
    target=tmp_path/"elsewhere"
    try:
        if link=="hard":
            target.write_bytes(b"{}");target.chmod(0o600);os.link(target,directory/d.TRUST)
        else: (directory/d.TRUST).symlink_to(target)
    except OSError: pytest.skip("link unavailable")
    with pytest.raises(ValueError): d.doctor(directory,allow_local=True)


def test_existing_state_store_detects_new_hour_entry(tmp_path):
    from crypto_advisor import scheduler as q
    directory=_dir(tmp_path/"store");store=q.Scheduler(directory,create=True)
    (directory/d.CONFIG).write_text("{}")
    with pytest.raises(ValueError): store.tick()


def test_windows_installer_requires_acl_and_checks_resolved_path(tmp_path,monkeypatch):
    from types import SimpleNamespace
    mod=_installer();seen=[]
    # Simulate the Windows branch without mutating global os.name or pathlib.
    monkeypatch.setattr(mod,"os",SimpleNamespace(name="nt"))
    with pytest.raises(ValueError,match="ACL"):
        mod.preflight(tmp_path,tmp_path/"wheel.whl",tmp_path,"0"*64)
    monkeypatch.setattr(mod,"_windows_drive",lambda p:seen.append(p))
    mod._local_directory(tmp_path)
    assert seen==[tmp_path,tmp_path.resolve()]
