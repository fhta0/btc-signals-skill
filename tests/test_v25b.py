"""Offline research, exact accounting, durable fencing and privacy regressions."""
from contextlib import closing
from copy import deepcopy
from fractions import Fraction
import json
from pathlib import Path
import sqlite3
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from crypto_advisor import persistent_research as pr
from crypto_advisor import portfolio_fixture as pf
from crypto_advisor import scheduler as q
from crypto_advisor.contracts import canonical, utc
from crypto_advisor.persistent_demo import persistent_demo

START = 1800000000 // (6 * q.HOUR) * (6 * q.HOUR)
HOUR = q.HOUR


class Clock:
    now = START
    def __call__(self):
        return self.now


def config(path, **kw):
    path.mkdir(mode=0o700, exist_ok=True)
    out = path / q.CONFIG_NAME
    out.write_text(json.dumps(kw), encoding="utf-8")
    out.chmod(0o600)
    return path


@pytest.fixture
def state(tmp_path):
    directory = config(tmp_path / "private")
    clock = Clock()
    return directory, clock, pr.ResearchScheduler(directory, create=True, clock=clock)


def account(slot, equity):
    data = pf.fixture_account(slot)
    data.update(funding_cents=0, trading_cents=equity, equity_cents=equity)
    return data


def statement(slot):
    data = pf.fixture_statement(slot)
    data.update(count=0, events=[])
    return data


def test_reconciled_cashflow_and_drawdown():
    prior = None
    records = []
    for i in range(4):
        slot = START + i * HOUR
        prior, risk = pf.reconcile(slot, pf.fixture_account(slot), pf.fixture_statement(slot), prior)
        records.append(risk)
    assert records[0]["reason"] == "anchor_no_prior"
    assert records[0]["net_external_flow_usd"] is None and not records[0]["interval_verified"]
    assert records[1]["net_external_flow_usd"] == "200" and records[1]["nav"] == "1"
    assert records[2]["net_external_flow_usd"] == "0" and records[2]["nav"] == "0.9"
    assert records[2]["drawdown_gate"] == "warning_no_risk_increase"
    assert records[3]["net_external_flow_usd"] == "-200"
    assert prior.nav == Fraction(2, 3)
    assert records[3]["drawdown_gate"] == "breach_no_new_risk"
    assert records[3]["gross_contract_notional_usd"] == "450"
    assert records[3]["gross_contract_notional_over_scope_equity"] == "0.75"
    assert records[3]["spot_value_over_scope_equity"] == "0.333333333333333333"
    assert all(r["risk_increase_authorized"] is False for r in records)


@pytest.mark.parametrize("equity, gate", [
    (91_000, "within_band_other_checks_required"), (90_000, "warning_no_risk_increase"),
    (85_001, "warning_no_risk_increase"), (85_000, "critical_no_new_risk"),
    (80_001, "critical_no_new_risk"), (80_000, "breach_no_new_risk"),
])
def test_exact_drawdown_thresholds(equity, gate):
    prior, _ = pf.reconcile(START, account(START, 100_000), statement(START))
    slot = START + HOUR
    chain, r = pf.reconcile(slot, account(slot, equity), statement(slot), prior)
    assert chain.nav == Fraction(equity, 100_000)
    assert r["drawdown_gate"] == gate


@pytest.mark.parametrize("case, reason", [("gap", "missing_hour"), ("incomplete", "incomplete_account"),
                                           ("unknown_flow", "unverified_cashflow"), ("invalid_adjusted", "invalid_adjusted_equity")])
def test_unknown_breaks_chain_and_does_not_reanchor(case, reason):
    prior, _ = pf.reconcile(START, account(START, 100_000), statement(START))
    slot = START + HOUR * (2 if case == "gap" else 1)
    a, f = account(slot, 100_000), statement(slot)
    if case == "incomplete":
        a.update(complete=False, funding_cents=None, trading_cents=None, equity_cents=None, spot_cents=None, positions=None)
    elif case == "unknown_flow":
        f["complete"] = False
    elif case == "invalid_adjusted":
        f.update(count=1, events=[{"sequence": 1, "at": slot, "kind": "deposit", "from": "external", "to": "funding", "cents": 100_000}])
    broken, r = pf.reconcile(slot, a, f, prior)
    assert r["reason"] == reason and r["nav"] is None
    assert r["drawdown_gate"] == "unknown_no_new_risk"
    slot += HOUR
    _, next_r = pf.reconcile(slot, account(slot, 100_000), statement(slot), broken)
    assert next_r["nav"] is None and next_r["reason"] == "broken_history"


@pytest.mark.parametrize("change", [{"origin":"real"}, {"scope":"other"}, {"valuation_slot": START + HOUR},
    {"equity_cents": True}, {"equity_cents": 1}, {"trading_cents": float("nan")}, {"funding_cents":-1},
    {"equity_cents": 0}, {"positions": [{"side":"net","notional_cents":1}]}, {"positions": [{"side":"long","notional_cents":-1}]},
    {"positions": [] , "complete":False}, {"complete":1}, {"api_key":"SYNTHETIC_PRIVATE_SENTINEL"}])
def test_account_ingress_rejects(change):
    a = pf.fixture_account(START)
    a.update(change)
    with pytest.raises(ValueError):
        pf.verify_account(a, START)


@pytest.mark.parametrize("change", [{"origin":"public"}, {"scope":"real"}, {"start":START-1}, {"end":START+HOUR+1},
    {"complete":1}, {"count":2}, {"count":True}, {"events":[]}, {"api_key":"SYNTHETIC_PRIVATE_SENTINEL"}])
def test_statement_ingress_rejects(change):
    slot = START + HOUR
    f = pf.fixture_statement(slot)
    f.update(change)
    with pytest.raises(ValueError):
        pf.verify_statement(f, slot)


@pytest.mark.parametrize("change", [{"sequence":2}, {"sequence":True}, {"at": START}, {"kind":"fee"},
    {"from":"trading"}, {"to":"external"}, {"cents": 0}, {"cents": True}, {"cents": -1}, {"ccy":"BTC"}])
def test_event_ingress_rejects(change):
    slot = START + HOUR
    f = pf.fixture_statement(slot)
    f["events"][0].update(change)
    with pytest.raises(ValueError):
        pf.verify_statement(f, slot)


def test_duplicate_flow_and_partial_nonzero_not_verified():
    slot = START + HOUR
    f = pf.fixture_statement(slot)
    f["complete"] = False
    assert pf.verify_statement(f, slot) is None
    f["events"].append(deepcopy(f["events"][0]))
    f["count"] = 2
    with pytest.raises(ValueError):
        pf.verify_statement(f, slot)


def test_recovery_and_peak():
    chain = None
    for i, eq in enumerate((100_000, 80_000, 120_000)):
        slot = START + i * HOUR
        chain, r = pf.reconcile(slot, account(slot, eq), statement(slot), chain)
    assert chain.nav == Fraction(6,5) and chain.peak == chain.nav
    assert r["drawdown_fraction"] == "0" and r["max_drawdown_fraction"] == "0.2"


def test_time_aligned_market_fixture():
    for hours in range(4):
        ledger = pr.fixture_ledger(START + hours * HOUR)
        for e in ledger.entries:
            assert e.envelope.origin.value == "fixture"
            assert utc(e.envelope.as_of_utc) <= utc(ledger.cutoff_utc)
            if e.envelope.kind.value == "candle_4h":
                assert int(utc(e.envelope.as_of_utc).timestamp()) % (4 * HOUR) == 0
    with pytest.raises(ValueError):
        pr.fixture_ledger(START + 1)


def test_atomic_success_reopen_and_dedup(state):
    directory, clock, s = state
    first = s.run_once()
    assert first["total_records"] == 1 and first["jobs"]["succeeded"] == 1
    assert pr.ResearchScheduler(directory, clock=clock).run_once() == first
    clock.now += HOUR
    second = s.run_once()
    assert second["total_records"] == 2
    assert second["latest"]["portfolio"]["nav"] == "1"
    assert s.history(limit=1)["records"] == [second["latest"]]
    assert s.history()["records"][0]["digest"] != second["latest"]["digest"]
    assert str(directory) not in canonical(second)


def test_atomic_rollback_after_research_insert(state, monkeypatch):
    directory, clock, s = state
    s.tick()
    claim = s.claim()
    original = s._finish
    def fail(*args):
        if args[-1] == "succeeded":
            raise RuntimeError("SYNTHETIC_PRIVATE_SENTINEL")
        return original(*args)
    monkeypatch.setattr(s, "_finish", fail)
    with pytest.raises(RuntimeError):
        s.complete(claim, succeeded=True)
    assert s.history()["total_records"] == 0
    assert s.status()["jobs"]["running"] == 1
    monkeypatch.setattr(s, "_finish", original)
    clock.now += 30
    assert s.claim() is None
    clock.now += 10
    next_claim = s.claim()
    assert next_claim.attempt == 2
    assert not s.complete(claim, succeeded=True)
    assert s.complete(next_claim, succeeded=True)
    assert s.history()["total_records"] == 1
    assert b"SYNTHETIC_PRIVATE_SENTINEL" not in (directory / pr.DB_NAME).read_bytes()


def test_late_during_payload_not_committed(state, monkeypatch):
    _, clock, s = state
    s.tick()
    claim = s.claim()
    actual = pr._payload
    def late(*args):
        data = actual(*args)
        clock.now += 30
        return data
    monkeypatch.setattr(pr, "_payload", late)
    assert not s.complete(claim, succeeded=True)
    assert s.history()["total_records"] == 0


def test_base_success_cannot_bypass_journal(state):
    _, _, s = state
    s.tick()
    claim = s.claim()
    with pytest.raises(ValueError):
        q.Scheduler.complete(s, claim, succeeded=True)
    assert s.history()["total_records"] == 0


@pytest.mark.parametrize("bad", [{"external_model_calls":1}, {"external_model_calls":False},
                                  {"risk_increase_authorized":True}, {"origin":"public"},
                                  {"shadow_stance":"long"}, {"decision_status":"wait_for_data"},
                                  {"reserved_cost_usd":"0.01"}, {"stages":[]}])
def test_agent_safety_predicates_reject(state, monkeypatch, bad):
    directory, _, s = state
    actual = pr.run_agents
    def wrong(*a, **kw):
        result = actual(*a, **kw)
        result.update(bad)
        return result
    monkeypatch.setattr(pr, "run_agents", wrong)
    r = s.run_once()
    assert r["total_records"] == 0 and r["jobs"]["queued"] == 1


def test_model_receives_no_account_data(state, monkeypatch):
    _, _, s = state
    actual = pr.run_agents
    def observe(ledger, **kwargs):
        serialized = canonical(ledger.public_view())
        assert "funding_cents" not in serialized and "equity_cents" not in serialized
        assert set(kwargs) == {"mode", "policy"}
        assert kwargs["policy"].allow_external is False
        return actual(ledger, **kwargs)
    monkeypatch.setattr(pr, "run_agents", observe)
    assert s.run_once()["total_records"] == 1


def test_gap_and_queue_retention_keep_history(tmp_path):
    directory = config(tmp_path / "private", retention_days=1)
    clock = Clock()
    s = pr.ResearchScheduler(directory, create=True, clock=clock)
    s.run_once()
    clock.now += 2 * 86400
    r = s.run_once()
    assert r["jobs"]["succeeded"] == 1 and r["total_records"] == 2
    assert r["latest"]["portfolio"]["reason"] == "missing_hour"
    assert r["latest"]["portfolio"]["nav"] is None
    clock.now += HOUR
    assert s.run_once()["latest"]["portfolio"]["reason"] == "broken_history"


def test_capacity_fails_closed(state, monkeypatch):
    _, clock, s = state
    monkeypatch.setattr(pr, "_MAX_RECORDS", 2)
    s.run_once()
    clock.now += HOUR
    assert s.run_once()["capacity_exhausted"]
    clock.now += HOUR
    assert s.run_once()["total_records"] == 2
    assert sum(s.status()["jobs"].values()) == 2
    for n in (0, 25, True):
        with pytest.raises(ValueError):
            s.history(limit=n)


@pytest.mark.parametrize("case", ["semantic_rehash", "missing_record", "wrong_tail", "missing_job", "attempt"])
def test_replay_rejects_tampering(state, case):
    directory, clock, s = state
    s.run_once()
    with closing(sqlite3.connect(directory / pr.DB_NAME)) as db:
        if case == "semantic_rehash":
            slot, recorded, attempt, raw, _ = db.execute("SELECT * FROM research").fetchone()
            obj = json.loads(raw)
            obj["portfolio"]["nav"] = "123"
            raw = canonical(obj)
            digest = pr._hash([pr._ZERO, slot, recorded, attempt, raw])
            db.execute("UPDATE research SET payload=?,digest=?", (raw,digest))
            db.execute("UPDATE research_meta SET tail=?", (digest,))
        elif case == "missing_record":
            db.execute("DELETE FROM research")
            db.execute("UPDATE research_meta SET records=0,tail=?", (pr._ZERO,))
        elif case == "wrong_tail":
            db.execute("UPDATE research_meta SET tail=?", ("a"*64,))
        elif case == "missing_job":
            db.execute("DELETE FROM events")
            db.execute("DELETE FROM jobs")
        else:
            db.execute("UPDATE jobs SET attempts=2")
        db.commit()
    with pytest.raises(ValueError):
        pr.ResearchScheduler(directory, clock=clock)


def test_distinct_stores_and_deny_flags(tmp_path):
    directory = config(tmp_path / "private")
    old = q.Scheduler(directory, create=True, clock=lambda: START)
    old.run_once()
    old_bytes = (directory / q.DB_NAME).read_bytes()
    s = pr.ResearchScheduler(directory, create=True, clock=lambda: START)
    assert s.run_once()["total_records"] == 1
    assert (directory / q.DB_NAME).read_bytes() == old_bytes
    with pytest.raises(FileExistsError):
        pr.ResearchScheduler(directory, create=True, clock=lambda: START)
    for flag in ("allow_account", "allow_paid_model", "allow_email", "allow_trading"):
        d = config(tmp_path / flag, **{flag: True})
        with pytest.raises(ValueError):
            pr.ResearchScheduler(d, create=True)
        assert not (d / pr.DB_NAME).exists()


def test_python_api_path_redaction_and_resolved_git_ancestor(tmp_path, monkeypatch):
    with pytest.raises(ValueError) as err:
        q.Scheduler(tmp_path / "SYNTHETIC_PRIVATE_SENTINEL")
    assert "SYNTHETIC_PRIVATE" not in str(err.value)
    alias = config(tmp_path / "alias")
    checkout = tmp_path / "third-party"
    checkout.mkdir()
    (checkout / ".git").mkdir()
    actual = config(checkout / "private")
    real = Path.resolve
    def resolve(self, *a, **kw):
        return actual if self == alias else real(self, *a, **kw)
    monkeypatch.setattr(Path, "resolve", resolve)
    with pytest.raises(ValueError, match="outside Git checkout"):
        q.Scheduler(alias, create=True)
    assert not (actual / q.DB_NAME).exists() and not (alias / q.DB_NAME).exists()


def test_demo_and_cli_are_offline(monkeypatch, capsys):
    import socket
    def forbidden(*a, **kw):
        pytest.fail("Unexpected socket access")
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)
    monkeypatch.setenv("OKX_API_KEY", "SYNTHETIC_NOT_REAL")
    monkeypatch.setenv("OPENAI_API_KEY", "SYNTHETIC_NOT_REAL")
    assert persistent_demo()["total_records"] == 4
    from crypto_advisor.cli import main
    assert main(["--persistent-research-demo"]) == 0
    assert json.loads(capsys.readouterr().out)["total_records"] == 4


def test_concurrent_supervisors_exactly_one_record(state):
    from concurrent.futures import ThreadPoolExecutor
    directory, clock, s = state
    def worker(_):
        return pr.ResearchScheduler(directory, clock=clock).run_once()
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(worker, range(6)))
    result = s.status()
    assert result["jobs"]["succeeded"] == result["total_records"] == 1


def test_stale_history_is_labeled(state):
    _, clock, s = state
    assert s.run_once()["latest_fresh"] is True
    clock.now += 4501
    result = s.status()
    assert result["latest_fresh"] is False
    assert result["latest"]["slot"] == START and result["risk_increase_authorized"] is False


def test_invalid_ingress_fails_task_without_record(state, monkeypatch):
    _, _, s = state
    monkeypatch.setattr(pr, "fixture_account", lambda slot: {"origin": "real"})
    result = s.run_once()
    assert result["total_records"] == 0 and result["jobs"]["queued"] == 1


def test_clock_rollback_and_wrong_research_scope(state):
    directory, clock, s = state
    s.run_once()
    clock.now -= 1
    with pytest.raises(ValueError):
        s.run_once()
    clock.now = START
    with closing(sqlite3.connect(directory / pr.DB_NAME)) as db:
        db.execute("UPDATE meta SET version='2.5a.1'")
        db.commit()
    with pytest.raises(ValueError):
        pr.ResearchScheduler(directory, clock=clock)


def test_history_byte_capacity(state, monkeypatch):
    _, clock, s = state
    s.run_once()
    monkeypatch.setattr(pr, "_MAX_HISTORY_BYTES", pr._MAX_RECORD_BYTES)
    clock.now += HOUR
    r = s.run_once()
    assert r["capacity_exhausted"] and r["total_records"] == 1


def test_history_cursor(state):
    _, clock, s = state
    s.run_once()
    clock.now += HOUR
    s.run_once()
    page = s.history(limit=1)
    assert page["next_before_slot"] == START + HOUR
    previous = s.history(limit=1, before_slot=page["next_before_slot"])
    assert previous["records"][0]["slot"] == START
    assert previous["next_before_slot"] is None
    for bad in (True, START + 1, -1):
        with pytest.raises(ValueError):
            s.history(before_slot=bad)


def test_two_processes_record_once(state):
    import os
    import subprocess
    directory, clock, s = state
    env = dict(os.environ, PYTHONPATH=str(Path(pr.__file__).resolve().parents[1]))
    code = ("import sys; from crypto_advisor.persistent_research import ResearchScheduler;"
            "ResearchScheduler(sys.argv[1],clock=lambda:int(sys.argv[2])).run_once()")
    children = [subprocess.Popen([sys.executable, "-c", code, str(directory), str(clock.now)],
                                 env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE) for _ in range(2)]
    try:
        for child in children:
            _, errors = child.communicate(timeout=30)
            assert child.returncode == 0, errors
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
                child.communicate()
    assert s.status()["total_records"] == s.status()["jobs"]["succeeded"] == 1


@pytest.mark.parametrize("equity", [0, -100])
@pytest.mark.parametrize("initial", [True, False])
def test_nonpositive_equity_is_a_recorded_break(equity, initial):
    prior = None
    slot = START
    if not initial:
        prior, _ = pf.reconcile(slot, account(slot, 100_000), statement(slot))
        slot += HOUR
    broken, report = pf.reconcile(slot, account(slot, equity), statement(slot), prior)
    assert report["account_complete"] and report["reason"] == "nonpositive_equity"
    assert report["nav"] is None and report["gross_contract_notional_over_scope_equity"] is None
    assert report["spot_value_over_scope_equity"] is None
    assert report["risk_increase_authorized"] is False
    slot += HOUR
    _, later = pf.reconcile(slot, account(slot, 100_000), statement(slot), broken)
    assert later["reason"] == "broken_history" and later["nav"] is None


def test_nonpositive_equity_persisted(state, monkeypatch):
    _, clock, s = state
    real = pr.fixture_account
    monkeypatch.setattr(pr, "fixture_account", lambda slot: account(slot, 0) if slot == START else real(slot))
    assert s.run_once()["latest"]["portfolio"]["reason"] == "nonpositive_equity"
    clock.now += HOUR
    assert s.run_once()["latest"]["portfolio"]["reason"] == "broken_history"


def test_first_incomplete_account_never_reanchors():
    a = account(START, 100_000)
    a.update(complete=False, funding_cents=None, trading_cents=None, equity_cents=None,
             spot_cents=None, positions=None)
    broken, r = pf.reconcile(START, a, statement(START))
    assert r["reason"] == "incomplete_account"
    slot = START + HOUR
    _, r = pf.reconcile(slot, account(slot, 100_000), statement(slot), broken)
    assert r["reason"] == "broken_history" and r["nav"] is None


@pytest.mark.parametrize("nav,equity", [(Fraction(1, 10**18), 1), (Fraction(10**18), 3)])
def test_nav_bounds_break(nav, equity):
    prior = pf.Chain(START, 2, nav, nav, Fraction(0))
    slot = START + HOUR
    broken, r = pf.reconcile(slot, account(slot, equity), statement(slot), prior)
    assert r["reason"] == "nav_bounds" and r["nav"] is None
    slot += HOUR
    _, r = pf.reconcile(slot, account(slot, 100), statement(slot), broken)
    assert r["reason"] == "broken_history"


@pytest.mark.parametrize("equity,flow", [(90_000, -50_000), (85_000, 500_000), (90_000, 500_000)])
def test_pure_flow_does_not_change_nav_or_drawdown(equity, flow):
    prior, _ = pf.reconcile(START, account(START, 100_000), statement(START))
    slot = START + HOUR
    prior, before = pf.reconcile(slot, account(slot, equity), statement(slot), prior)
    slot += HOUR
    f = statement(slot)
    f.update(count=1, events=[{"sequence": 1, "at": slot,
        "kind": "deposit" if flow > 0 else "withdrawal",
        "from": "external" if flow > 0 else "trading",
        "to": "funding" if flow > 0 else "external", "cents": abs(flow)}])
    _, after = pf.reconcile(slot, account(slot, equity + flow), f, prior)
    for k in ("nav", "drawdown_fraction", "max_drawdown_fraction", "drawdown_gate"):
        assert before[k] == after[k]


def test_exact_single_rounding():
    scale = 10**18
    midpoint = Fraction(5, 2 * scale)
    tiny = Fraction(1, 10**100)
    assert pf._display(midpoint) == "0.000000000000000002"
    assert pf._display(midpoint + tiny) == "0.000000000000000003"
    assert pf._display(midpoint - tiny) == "0.000000000000000002"
    assert pf._display(-midpoint - tiny) == "-0.000000000000000003"
    assert pf._display(-tiny) == "0"


def test_read_only_archive_and_idle_tick_do_not_write(state, monkeypatch):
    import os
    directory, clock, s = state
    s.run_once()
    clock.now += HOUR
    s.tick()
    s.claim()  # deliberately leave running job; history must not expire it
    path = directory / pr.DB_NAME
    before = path.read_bytes()
    clock.now += 40 * 86400
    actual = sqlite3.connect
    def read_only(database, *args, **kwargs):
        assert database.endswith("?mode=ro")
        return actual(database, *args, **kwargs)
    monkeypatch.setattr(sqlite3, "connect", read_only)
    if os.name == "posix":
        path.chmod(0o400)
        directory.chmod(0o500)
    try:
        archived = pr.ResearchScheduler(directory, clock=clock)
        assert archived.history()["total_records"] == 1
        assert archived.status()["jobs"]["running"] == 1
        assert not archived.status()["latest_fresh"]
        clock.now = START - HOUR
        assert archived.history()["total_records"] == 1
        assert path.read_bytes() == before
    finally:
        if os.name == "posix":
            directory.chmod(0o700)
            path.chmod(0o600)


def test_idle_tick_read_only(state, monkeypatch):
    directory, clock, s = state
    s.run_once()
    clock.now += q.WINDOW
    before = (directory / pr.DB_NAME).read_bytes()
    def forbidden(*a, **kw):
        pytest.fail("Idle tick used write transaction")
    monkeypatch.setattr(s, "_research_tx", forbidden)
    assert s.run_once()["total_records"] == 1
    assert (directory / pr.DB_NAME).read_bytes() == before


def test_research_minimum_lease(tmp_path):
    directory = config(tmp_path / "private", lease_seconds=29)
    with pytest.raises(ValueError):
        pr.ResearchScheduler(directory, create=True)
    assert not (directory / pr.DB_NAME).exists()
    # V2.5a still supports short leases.
    q.Scheduler(directory, create=True)


def test_single_record_capacity_terminal_and_replay(state, monkeypatch):
    directory, clock, s = state
    s.tick()
    claim = s.claim()
    with monkeypatch.context() as m:
        m.setattr(pr, "_MAX_RECORD_BYTES", 10)
        assert s.complete(claim, succeeded=True)
        assert s.status()["jobs"]["failed"] == 1
        assert s.history()["total_records"] == 0
    clock.now += HOUR
    assert s.run_once()["total_records"] == 1
    monkeypatch.setattr(pr, "_MAX_RECORD_BYTES", 10)
    with pytest.raises(ValueError):
        s.history()


def test_capacity_after_claim_is_terminal(state, monkeypatch):
    _, clock, s = state
    s.run_once()
    clock.now += HOUR
    s.tick()
    claim = s.claim()
    monkeypatch.setattr(pr, "_MAX_RECORDS", 1)
    assert s.complete(claim, succeeded=True)
    assert s.status()["jobs"]["failed"] == 1
    assert s.history()["total_records"] == 1


def test_full_ledger_replay_fits_minimum_lease(tmp_path, monkeypatch):
    import time
    directory = config(tmp_path / "private", lease_seconds=pr._MIN_LEASE_SECONDS, retention_days=31)
    clock = Clock()
    s = pr.ResearchScheduler(directory, create=True, clock=clock)
    # Seed genuine canonical rows in one transaction; avoid quadratic setup.
    prior, tail = None, pr._ZERO
    with closing(sqlite3.connect(directory / pr.DB_NAME)) as db:
        for i in range(pr._MAX_RECORDS - 1):
            slot = START + i * HOUR
            prior, data = pr._payload(slot, pr._observe(slot), prior)
            raw = canonical(data)
            tail = pr._hash([tail, slot, slot, 1, raw])
            db.execute("INSERT INTO research VALUES (?,?,?,?,?)", (slot, slot, 1, raw, tail))
            db.execute("INSERT INTO jobs VALUES (?,'succeeded',1,?,NULL,NULL,?,1)", (slot, slot, slot))
        db.execute("UPDATE research_meta SET records=?,tail=?", (pr._MAX_RECORDS - 1, tail))
        clock.now = START + (pr._MAX_RECORDS - 1) * HOUR
        db.execute("UPDATE meta SET last_clock=?", (clock.now,))
        db.commit()
    actual = s._replay
    calls = []
    def traced(*args):
        start = time.monotonic()
        result = actual(*args)
        calls.append(time.monotonic() - start)
        return result
    monkeypatch.setattr(s, "_replay", traced)
    start = time.monotonic()
    s._clock = lambda: clock.now + int(time.monotonic() - start)
    result = s.run_once()
    assert result["total_records"] == pr._MAX_RECORDS and result["capacity_exhausted"]
    assert len(calls) == 3  # admission/claim, completion, read-only status
    assert calls[1] < pr._MIN_LEASE_SECONDS


def test_racing_create_native_fileexists_redacted(tmp_path, monkeypatch):
    import errno
    directory = config(tmp_path / "SYNTHETIC_PRIVATE_SENTINEL")
    def race(path, *a, **kw):
        raise FileExistsError(errno.EEXIST, "File exists", str(path))
    monkeypatch.setattr(q.os, "open", race)
    with pytest.raises(FileExistsError) as err:
        pr.ResearchScheduler(directory, create=True)
    assert err.value.filename is None and "SYNTHETIC_PRIVATE" not in str(err.value)


def test_cli_init_tick_history_encoding_and_errors(tmp_path, monkeypatch, capsys):
    import io
    from crypto_advisor.cli import main
    directory = config(tmp_path / "SYNTHETIC_PRIVATE_SENTINEL")
    monkeypatch.setattr(q.time, "time", lambda: START)
    init = ["--persistent-research-init", str(directory)]
    tick = ["--persistent-research-tick", str(directory)]
    history = ["--persistent-research-history", str(directory)]
    assert main(init) == 0
    assert json.loads(capsys.readouterr().out)["total_records"] == 0
    assert main(init) == 2
    assert "SYNTHETIC_PRIVATE" not in capsys.readouterr().err
    assert main(tick) == 0
    assert json.loads(capsys.readouterr().out)["total_records"] == 1
    before = (directory / pr.DB_NAME).read_bytes()
    buffer = io.BytesIO()
    with monkeypatch.context() as m:
        output = io.TextIOWrapper(buffer, encoding="cp1252")
        m.setattr(sys, "stdout", output)
        assert main(history) == 0
        output.flush()
        assert json.loads(buffer.getvalue().decode("cp1252"))["total_records"] == 1
        output.detach()
    assert (directory / pr.DB_NAME).read_bytes() == before
    for error in (BrokenPipeError("SYNTHETIC_PRIVATE_SENTINEL"), RuntimeError("SYNTHETIC_PRIVATE_SENTINEL")):
        def fail(*args):
            raise error
        with monkeypatch.context() as m:
            m.setattr("crypto_advisor.cli.write_json", fail)
            assert main(history) == 2
        assert "SYNTHETIC_PRIVATE" not in capsys.readouterr().err


@pytest.mark.parametrize("bad", [
    (0,Fraction(1),Fraction(1),Fraction(0)),
    (-10,Fraction(1),Fraction(1),Fraction(0)),
    (100,Fraction(1),None,None),
    (100,None,Fraction(1),Fraction(0)),
    (100,Fraction(1),Fraction(1,2),Fraction(0)),
])
def test_chain_constructor_rejects_inconsistent_state(bad):
    with pytest.raises(ValueError):
        pf.Chain(START,*bad)


@pytest.mark.parametrize("claim", [True,False])
def test_window_outside_with_pending_job_maintains(state,claim):
    _,clock,s=state
    s.tick()
    if claim:
        s.claim()
    clock.now+=q.WINDOW
    assert s.run_once()["jobs"]["expired"]==1


def test_rounding_odd_and_cross_integer():
    scale=10**18
    assert pf._display(Fraction(7,2*scale))=="0.000000000000000004"
    assert pf._display(Fraction(-7,2*scale))=="-0.000000000000000004"
    assert pf._display(Fraction(2*scale-1,2*scale))=="1"


def test_rollback_audit_clock_marks_fresh_record_stale(state):
    directory,clock,s=state
    clock.now+=10
    assert s.run_once()["latest_fresh"]
    clock.now-=1
    archived=pr.ResearchScheduler(directory,clock=clock)
    assert not archived.status()["latest_fresh"]


def test_window_outside_with_retention_due(tmp_path):
    directory=config(tmp_path/"private",retention_days=1)
    clock=Clock()
    s=pr.ResearchScheduler(directory,create=True,clock=clock)
    assert s.run_once()["jobs"]["succeeded"]==1
    clock.now+=86400+q.WINDOW
    result=s.run_once()
    assert result["jobs"]["succeeded"]==0 and result["total_records"]==1
