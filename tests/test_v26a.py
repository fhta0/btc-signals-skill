"""Deployment pilot: no transport, no real credentials, no paid calls."""
from copy import deepcopy
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sys
import time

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

@pytest.mark.parametrize("bad",["unsafe_flag","unknown","duplicate","huge"])
def test_config_fail_closed(tmp_path,bad):
    directory=_private(tmp_path);d.initialize(directory,allow_local=True)
    cfg=deepcopy(d.DEFAULT)
    if bad=="unsafe_flag": cfg["allow_trading"]=True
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

def _real(hour,monkeypatch,directory):
    f,trust,keys,anchors,signers=_priced(hour);p=f["package"]
    _live_cfg(directory,monkeypatch)
    p["mode"]["origin"]="okx"
    for k in ("primary","reference","roster"): p[k]["origin"]="okx"
    p["quote_batch"]["origin"]="public_trade"
    for row in p["quote_batch"]["quotes"]: row["origin"]="public_trade"
    _sign_package(p,keys)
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
    house=tmp_path/"wheelhouse";house.mkdir()
    wheel=house/"crypto_investment_advisor-test.whl";wheel.write_bytes(b"fake wheel")
    digest=hashlib.sha256(wheel.read_bytes()).hexdigest()
    with pytest.raises(ValueError): mod.install(root,wheel,house,"0"*64)
    assert mod.install(root,wheel,house,digest)=="preflight_ok"
    assert not (root/"runtime").exists()
    calls=[]
    monkeypatch.setenv("OKX_API_SECRET","SENSITIVE_SENTINEL")
    monkeypatch.setenv("PIP_INDEX_URL","SENSITIVE_SENTINEL")
    monkeypatch.setattr(mod.subprocess,"run",lambda args,**kw:calls.append((args,kw)))
    assert mod.install(root,wheel,house,digest,apply=True)=="installed_offline"
    assert len(calls)==3 and "--no-index" in calls[1][0] and "--only-binary=:all:" in calls[1][0]
    assert all("SENSITIVE_SENTINEL" not in str(kw["env"]) for _,kw in calls)
    with pytest.raises(ValueError): mod.install(root,wheel,house,digest,apply=True)
