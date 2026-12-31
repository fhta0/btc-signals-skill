"""Offline deterministic research journal, time boundaries, simulation and privacy regressions."""
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
import json
from pathlib import Path
import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"scripts"))
from crypto_advisor.contracts import Origin, timestamp, utc
from crypto_advisor.evidence import EvidenceLedger
from crypto_advisor.shadow import ShadowPlan, ARMS, HOUR, simulate
from crypto_advisor.shadow_demo import fixture_snapshot, shadow_demo
from crypto_advisor.shadow_history import ShadowHistory

D = Decimal


def plan(*, market="SWAP", hours=3, fee="0", slip="0", funding=0):
    start = utc("2026-01-01T00:00:00Z")
    return ShadowPlan("BTC-USDT-SWAP" if market=="SWAP" else "BTC-USDT", market,
                      timestamp(start), timestamp(start+hours*HOUR), fee, slip,
                      funding if market=="SWAP" else 0)


def book(tmp_path, p=None):
    p = p or plan(funding=1)
    clock = [utc(p.start_utc)]
    h = ShadowHistory(tmp_path/"private.sqlite3", p, clock=lambda:clock[0], create=True)
    return p, clock, h


def batch(s):
    return dict.fromkeys(ARMS, s)


def simulate_cases(p, stances, prices, rates=None):
    decisions = dict(zip(p.decision_slots(), [batch(x) if isinstance(x,str) else x for x in stances]))
    bars = {t:{"open":o,"close":c} for t,(o,c) in zip(p.bar_slots(), prices)}
    funding = {t:{"rate":r,"mark":m} for t,(r,m) in zip(p.funding_slots(),rates or [])}
    return simulate(p,decisions,bars,funding)


def populate(h,p,clock, *, stance="long", missing_funding=False):
    for i in range(len(p.bar_slots())+2):
        clock[0] = utc(p.start_utc) + i*HOUR
        slot, prev = timestamp(clock[0]), timestamp(clock[0]-HOUR)
        if prev in p.bar_slots():
            h.archive_bar(prev, open_price="100", close_price="100")
        if slot in p.funding_slots() and not missing_funding:
            h.archive_funding(slot, rate="0", mark="100")
        if slot in p.decision_slots():
            h.archive_evidence(fixture_snapshot(p,slot))
            h.freeze(slot,batch(stance))


def test_journal_roundtrip_settlement_persistent_idempotent(tmp_path):
    p,clock,h=book(tmp_path)
    populate(h,p,clock)
    result=h.settle()
    assert result["status"]=="complete" and result["real_orders"]==result["external_model_calls"]==0
    assert D(result["arms"]["team"]["final_equity"])==1
    count=h.inventory()
    reopened=ShadowHistory(tmp_path/"private.sqlite3",p,clock=lambda:clock[0])
    assert reopened.settle()==result and reopened.inventory()==count and count["evaluation"]==1
    assert reopened.snapshot(p.start_utc).origin==Origin.FIXTURE
    with pytest.raises(ValueError):
        reopened.archive_bar(p.bar_slots()[0],open_price="100",close_price="101")


@pytest.mark.parametrize("bad", [
    {"market":"LIVE"}, {"instrument":"BTC-USDT"}, {"fee_bps":"NaN"}, {"fee_bps":"-1"},
    {"slippage_bps":"1001"}, {"fee_bps":True}, {"funding_hours":0}, {"funding_hours":7},
    {"start_utc":"2026-01-01T00:01:00Z"}, {"end_utc":"2026-03-01T00:00:00Z"},
    {"start_utc":"2026-01-01T00:00:00+01:00"}, {"end_utc":"2026-01-01T01:00:00Z"},
])
def test_plan_rejects_invalid_inputs(bad):
    with pytest.raises(ValueError):
        replace(plan(funding=1),**bad)


def test_archive_no_future_or_backdated_data(tmp_path):
    p,clock,h=book(tmp_path)
    future=p.decision_slots()[1]
    with pytest.raises(ValueError):
        h.archive_evidence(fixture_snapshot(p,future))
    h.archive_evidence(fixture_snapshot(p,p.start_utc))
    with pytest.raises(ValueError):
        h.archive_bar(p.bar_slots()[0],open_price="100",close_price="110")
    with pytest.raises(ValueError):
        h.archive_funding(p.funding_slots()[0],rate="0",mark="100")
    clock[0]+=HOUR
    with pytest.raises(ValueError):
        h.freeze(p.start_utc,batch("long"))  # equality at next open is too late
    with pytest.raises(ValueError):
        h.archive_evidence(fixture_snapshot(p,p.start_utc))
    assert h.inventory()["freeze"]==0


def test_cannot_backfill_after_outcome_or_clock_rollback(tmp_path):
    p,clock,h=book(tmp_path)
    h.archive_evidence(fixture_snapshot(p,p.start_utc))
    clock[0]+=2*HOUR
    h.archive_bar(p.bar_slots()[0],open_price="100",close_price="130")
    clock[0]-=2*HOUR
    with pytest.raises(ValueError):
        h.freeze(p.start_utc,batch("long"))
    with pytest.raises(ValueError):
        h.snapshot(p.start_utc)
    with pytest.raises(ValueError):
        h.settle()
    with pytest.raises(ValueError):
        h.inventory()
    clock[0]+=2*HOUR
    assert h.inventory()["freeze"]==0


def test_freeze_requires_prior_snapshot_and_no_overwrite(tmp_path):
    p,clock,h=book(tmp_path)
    with pytest.raises(ValueError):
        h.freeze(p.start_utc,batch("long"))
    h.archive_evidence(fixture_snapshot(p,p.start_utc))
    h.freeze(p.start_utc,batch("long"))
    with pytest.raises(ValueError):
        h.freeze(p.start_utc,batch("short"))
    with pytest.raises(ValueError):
        h.archive_evidence(fixture_snapshot(p,p.start_utc))
    assert h.inventory()["freeze"]==1


def test_missing_evidence_forces_all_arms_abstain(tmp_path):
    p,clock,h=book(tmp_path)
    h.archive_evidence(fixture_snapshot(p,p.start_utc,missing=True))
    for arms in (batch("long"),{"rules":"abstain","single":"flat","team":"abstain"}):
        with pytest.raises(ValueError):
            h.freeze(p.start_utc,arms)
    h.freeze(p.start_utc,batch("abstain"))
    assert h.inventory()["freeze"]==1


def test_fixture_origin_and_scope_gate(tmp_path):
    p,clock,h=book(tmp_path)
    with pytest.raises(ValueError):
        h.archive_evidence(EvidenceLedger.seal("public",p.start_utc,Origin.PUBLIC,[]))
    other=replace(p,instrument="ETH-USDT-SWAP")
    with pytest.raises(ValueError):
        h.archive_evidence(fixture_snapshot(other,p.start_utc))


@pytest.mark.parametrize("stances", [{"rules":"long"}, {"rules":"buy","single":"long","team":"flat"},
                                      {"rules":True,"single":"long","team":"flat"},
                                      {"rules":"long","single":"long","team":"flat","secret":"x"}])
def test_invalid_arm_batches(tmp_path,stances):
    p,clock,h=book(tmp_path)
    h.archive_evidence(fixture_snapshot(p,p.start_utc))
    with pytest.raises(ValueError):
        h.freeze(p.start_utc,stances)
    assert h.inventory()["freeze"]==0


def test_incomplete_no_metrics_no_settlement(tmp_path):
    p,clock,h=book(tmp_path)
    populate(h,p,clock,missing_funding=True)
    r=h.settle()
    assert r["status"]=="incomplete" and r["arms"] is None and r["benchmarks"] is None
    assert r["missing"]=={"decisions":0,"bars":0,"funding":len(p.funding_slots())}
    assert h.inventory()["evaluation"]==0
    for t in p.funding_slots():
        h.archive_funding(t,rate="0",mark="100")
    assert h.settle()["status"]=="complete"


@pytest.mark.parametrize("bad", ["0","-1","Infinity","NaN","10000000000000",True,100.0])
def test_price_rejects_invalid_exact_decimal(tmp_path,bad):
    p,clock,h=book(tmp_path)
    clock[0]+=2*HOUR
    with pytest.raises(ValueError):
        h.archive_bar(p.bar_slots()[0],open_price=bad,close_price="100")


def test_no_funding_on_spot_and_off_schedule_rejected(tmp_path):
    p,clock,h=book(tmp_path,plan(market="SPOT"))
    clock[0]+=2*HOUR
    with pytest.raises(ValueError):
        h.archive_funding(p.bar_slots()[0],rate="0",mark="100")


def test_corruption_and_unknown_existing_db_fail_closed(tmp_path):
    p,clock,h=book(tmp_path)
    path=tmp_path/"private.sqlite3"
    with pytest.raises(ValueError):
        ShadowHistory(path,p,clock=lambda:clock[0],create=True)
    with pytest.raises(ValueError):
        ShadowHistory(path,replace(p,fee_bps="1"),clock=lambda:clock[0])
    with sqlite3.connect(path) as db:
        db.execute("UPDATE journal SET payload='{}'")
    with pytest.raises(ValueError):
        h.inventory()


def test_hash_chain_detects_deleted_or_reordered_event(tmp_path):
    p,clock,h=book(tmp_path)
    h.archive_evidence(fixture_snapshot(p,p.start_utc))
    h.freeze(p.start_utc,batch("long"))
    with sqlite3.connect(tmp_path/"private.sqlite3") as db:
        db.execute("DELETE FROM journal WHERE kind='evidence'")
    with pytest.raises(ValueError):
        h.settle()


def test_parallel_freeze_only_one_winner(tmp_path):
    p,clock,h=book(tmp_path)
    h.archive_evidence(fixture_snapshot(p,p.start_utc))
    def freeze(s):
        try:
            other=ShadowHistory(tmp_path/"private.sqlite3",p,clock=lambda:clock[0])
            other.freeze(p.start_utc,batch(s))
            return True
        except ValueError:
            return False
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert sum(pool.map(freeze,["long","short","flat","abstain"]))==1
    assert h.inventory()["freeze"]==1


@pytest.mark.parametrize("kind", ["relative","suffix","repo","missing_parent","existing","symlink","late_plan"])
def test_private_path_creation_constraints(tmp_path,kind):
    p=plan(funding=1)
    clock=utc(p.start_utc)
    if kind=="symlink":
        original=tmp_path/"old.sqlite3"
        original.write_bytes(b"untouched")
        path=tmp_path/"link.sqlite3"
        try:
            path.symlink_to(original)
        except (OSError,NotImplementedError):
            pytest.skip("OS symlink privilege unavailable")
    else:
        path={"relative":Path("x.sqlite3"),"suffix":tmp_path/"x.db","repo":Path(__file__).resolve().parents[1]/"shadow-do-not-create.sqlite3",
              "missing_parent":tmp_path/"missing"/"x.sqlite3","existing":tmp_path/"old.sqlite3","late_plan":tmp_path/"late.sqlite3"}[kind]
        if kind=="existing":
            path.write_bytes(b"untouched")
        if kind=="late_plan":
            clock+=HOUR
    with pytest.raises(ValueError):
        ShadowHistory(path,p,clock=lambda:clock,create=True)
    if kind in ("existing","symlink"):
        assert path.read_bytes()==b"untouched"
    else:
        assert not path.exists()


def test_long_next_open_cost_and_funding_arithmetic():
    p=plan(hours=2,fee="10",slip="20",funding=1)
    r=simulate_cases(p,["long"],[("100","110"),("110","999")],[("0.01","100"),("0.01","110")])
    a=r["arms"]["team"]
    assert [x["time_utc"] for x in a["fills"]]==list(p.bar_slots())
    assert [D(x["fill"]) for x in a["fills"]]==[D("100.2"),D("109.78")]
    assert D(a["funding"][0]["paid"])==0 and D(a["funding_paid"])==D("0.00275")
    assert D(a["fee_cost"])==D("0.00052495") and D(a["slippage_cost"])==D("0.00105")
    assert D(a["final_equity"])==D("1.02067505")
    assert all(x["mark"]!="999" for x in a["equity_marks"])  # no post-close mark


def test_short_signed_funding_and_costs():
    p=plan(hours=2,fee="10",slip="20",funding=1)
    r=simulate_cases(p,["short"],[("100","90"),("90","90")],[("0.01","100"),("0.01","90")])
    a=r["arms"]["single"]
    assert D(a["funding_paid"])==D("-0.00225")
    assert [D(x["fill"]) for x in a["fills"]]==[D("99.8"),D("90.18")]
    assert D(a["final_equity"])==D("1.02582505")


def test_spot_short_maps_flat_cash_baseline_and_drawdown():
    p=plan(market="SPOT",hours=2)
    result=simulate_cases(p,[{"rules":"long","single":"short","team":"abstain"}],[("100","10"),("100","100")])
    a=result["arms"]["rules"]
    assert D(a["max_drawdown_fraction"])==D("0.225") and a["drawdown_over_20pct"]
    assert D(a["final_equity"])==1
    assert result["arms"]["single"]["fills"]==result["arms"]["team"]["fills"]==[]
    assert D(result["benchmarks"]["cash"]["final_equity"])==1
    assert D(result["benchmarks"]["buy_hold"]["max_drawdown_fraction"])==D("0.225")


def test_abstain_holds_until_24h_then_exits_at_open():
    p=plan(market="SPOT",hours=27)
    r=simulate_cases(p,["long"]+["abstain"]*25,[("100","100")]*27)
    a=r["arms"]["team"]
    assert [x["reason"] for x in a["fills"]]==["rebalance","expired"]
    assert a["fills"][1]["time_utc"]==timestamp(utc(p.bar_slots()[0])+24*HOUR)
    assert a["non_abstain_decisions"]==1


def test_insolvent_swap_refuses_false_performance():
    p=plan(hours=2,funding=1)
    with pytest.raises(ValueError,match="Nonpositive"):
        simulate_cases(p,["short"],[("100","1000"),("1000","1000")],[("0","100"),("0","1000")])


def test_demo_deterministic_no_network_and_zero_real_ops(monkeypatch):
    import httpx
    def forbidden(*args,**kwargs):
        raise AssertionError("network forbidden")
    monkeypatch.setattr(httpx,"Client",forbidden)
    monkeypatch.setattr(httpx,"AsyncClient",forbidden)
    a,b=shadow_demo(),shadow_demo()
    assert a==b and a["status"]=="complete" and a["scripted_stances"]
    assert not a["investment_performance_measured"] and not a["actual_model_comparison"]
    assert a["external_model_calls"]==a["real_orders"]==0
    assert all(v["model_cost_usd"]=="0" for v in a["arms"].values())


def test_shadow_cli_exclusive_and_valid_json(capsys):
    from crypto_advisor.cli import main
    assert main(["--shadow-demo"])==0
    result=json.loads(capsys.readouterr().out)
    assert result["status"]=="complete"
    with pytest.raises(SystemExit):
        main(["--shadow-demo","--evaluation-demo"])


@pytest.mark.parametrize("error",[ValueError("PRIVATE_TEST"),OSError("PRIVATE_TEST")])
def test_cli_redacts_failure(monkeypatch,capsys,error):
    from crypto_advisor.cli import main
    def fail(): raise error
    monkeypatch.setattr("crypto_advisor.shadow_demo.shadow_demo",fail)
    assert main(["--shadow-demo"])==2
    result=capsys.readouterr()
    assert not result.out and "PRIVATE_TEST" not in result.err


def test_shadow_closed_stdout_pipe():
    import subprocess
    with subprocess.Popen([sys.executable,"-m","crypto_advisor","--shadow-demo"],
                           cwd=Path(__file__).resolve().parents[1]/"scripts",
                           stdout=subprocess.PIPE,stderr=subprocess.PIPE) as p:
        p.stdout.close()
        err=p.stderr.read()
        assert p.wait(timeout=20)==2
    assert b"Advisor stopped:" in err and b"Traceback" not in err


def test_provenance_manifest_and_prior_decision_retrieval(tmp_path):
    p,clock,h=book(tmp_path)
    populate(h,p,clock)
    record=h.decision_record(p.start_utc)
    assert record["frozen_at_utc"]==p.start_utc and record["stances"]==batch("long")
    assert "bars" not in record and "funding" not in record
    report=h.settle()
    assert report["input_digests"]["freeze"][p.start_utc]==record["digest"]
    assert report["input_digests"]["evidence"][p.start_utc]==record["evidence_digest"]
    assert set(report["paired_comparisons"])=={"single_minus_rules","team_minus_rules","team_minus_single"}
    assert D(report["paired_comparisons"]["team_minus_single"]["net_return_difference"])==0
    assert report["plan"]["instrument"]==p.instrument


def test_unrecognized_sqlite_schema_rejected_without_mutation(tmp_path):
    p,clock,h=book(tmp_path)
    with sqlite3.connect(tmp_path/"private.sqlite3") as db:
        db.execute("CREATE TABLE unrelated(x)")
    with pytest.raises(ValueError):
        h.archive_evidence(fixture_snapshot(p,p.start_utc))
    with sqlite3.connect(tmp_path/"private.sqlite3") as db:
        assert db.execute("SELECT count(*) FROM journal").fetchone()[0]==1


def test_entry_and_exit_price_not_signal_close():
    p=plan(market="SPOT",hours=2)
    result=simulate_cases(p,["long"],[("200","100"),("300","100")])
    fills=result["arms"]["team"]["fills"]
    assert D(fills[0]["mid"])==200 and D(fills[1]["mid"])==300
    assert D(result["arms"]["team"]["net_return_fraction"])==D("0.125")


def test_missing_decision_and_bar_no_partial_metrics(tmp_path):
    p,clock,h=book(tmp_path)
    report=h.settle()
    assert report["status"]=="incomplete" and report["arms"] is None
    assert report["missing"]=={"decisions":2,"bars":3,"funding":3}


def test_zero_drawdown_ratio_undefined_not_infinite():
    p=plan(market="SPOT",hours=2)
    a=simulate_cases(p,["abstain"],[("100","100"),("100","100")])["arms"]["team"]
    assert a["return_over_observed_drawdown"] is None


def test_explicit_public_replay_origin_not_forward_validation(tmp_path):
    from crypto_advisor.contracts import envelope
    p,clock,h=book(tmp_path,replace(plan(market="SPOT",hours=2),origin="public_replay"))
    synthetic=fixture_snapshot(p,p.start_utc)
    with pytest.raises(ValueError):
        h.archive_evidence(synthetic)
    # Public-shaped synthetic test records exercise the interface, not real data.
    items=[envelope(e.envelope.kind,p.instrument,e.envelope.market_type,Origin.PUBLIC,
                    utc(p.start_utc),utc(e.envelope.as_of_utc) if e.envelope.as_of_utc else None,
                    dict(e.envelope.values)) for e in synthetic.entries]
    ledger=EvidenceLedger.seal("example-public",p.start_utc,Origin.PUBLIC,items)
    h.archive_evidence(ledger)
    h.freeze(p.start_utc,batch("long"))
    for t in p.bar_slots():
        clock[0]=utc(t)+HOUR
        h.archive_bar(t,open_price="100",close_price="100")
    result=h.settle()
    assert result["origin"]=="public_replay" and result["historical_replay_only"]
    assert not result["investment_performance_measured"] and not result["actual_model_comparison"]
    assert h.snapshot(p.start_utc).origin==Origin.PUBLIC


@pytest.mark.parametrize("encoding", ["utf-8","cp1252"])
def test_shadow_demo_encoding(encoding):
    import io
    from contextlib import redirect_stdout
    from crypto_advisor.cli import main
    raw=io.BytesIO()
    stream=io.TextIOWrapper(raw,encoding=encoding,errors="strict")
    with redirect_stdout(stream):
        assert main(["--shadow-demo"])==0
    stream.flush()
    result=json.loads(raw.getvalue().decode(encoding))
    assert result["origin"]=="fixture" and result["status"]=="complete"


def test_open_nonexistent_does_not_create_file(tmp_path):
    p=plan(funding=1)
    path=tmp_path/"absent.sqlite3"
    with pytest.raises(ValueError):
        ShadowHistory(path,p,clock=lambda:utc(p.start_utc))
    assert not path.exists()


def test_descriptive_sharpe_and_gross_pnl():
    p=plan(market="SPOT",hours=3)
    result=simulate_cases(p,["long","abstain"],[("100","110"),("110","90"),("90","90")])
    a=result["arms"]["rules"]
    assert a["hourly_return_count"]==2
    r1=D("1.025")-1
    r2=D("0.975")/D("1.025")-1
    mean=(r1+r2)/2
    expected=mean/((r1-mean)**2+(r2-mean)**2).sqrt()
    assert abs(D(a["hourly_sharpe_zero_rf_nonannualized"])-expected)<D("1E-24")
    assert D(a["gross_price_pnl"])==D("-0.025")
    assert result["benchmarks"]["cash"]["hourly_sharpe_zero_rf_nonannualized"] is None
