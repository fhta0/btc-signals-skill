"""Offline provider transport, persistent spend, cancellation and paired evaluation."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timezone, timedelta
from decimal import Decimal
import asyncio
import json
from pathlib import Path
import sqlite3
import sys
import time
from types import SimpleNamespace

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from crypto_advisor.agents import FixtureAdapter, RunPolicy, StageRequest, StageReply, run_agents
from crypto_advisor.agent_schema import Stage
from crypto_advisor.contracts import canonical
from crypto_advisor.evaluation import evaluate_fixture
from crypto_advisor.provider import OpenAIResponsesAdapter, CircuitBreaker
from crypto_advisor.provider_budget import PersistentBudget, request_fingerprint
from crypto_advisor.research_demo import demo_ledger

MODEL = "fixture-model-2026-01-01"
KEY = "SYNTHETIC_TEST_ONLY"
D = Decimal


def book(tmp_path, *, daily="1", monthly="2", create=True, clock=None):
    return PersistentBudget(tmp_path / "budget.sqlite3", daily_limit=D(daily), monthly_limit=D(monthly),
                            create=create, **({"clock": clock} if clock is not None else {}))


def policy(**kwargs):
    return RunPolicy(allow_external=True, budget_usd=D(1), input_price_per_million=D(2),
                     output_price_per_million=D(3), max_input_tokens=100, max_output_tokens=100, **kwargs)


def provider(budget, incoming, *, enabled=True, options=None, breaker=None):
    pol = options or policy()
    return OpenAIResponsesAdapter(model=MODEL, policy=pol, budget=budget, api_key=KEY, enabled=enabled,
                                  transport=httpx.MockTransport(incoming), breaker=breaker), pol


class FakeEndpoint:
    def __init__(self, fault=None):
        self.calls = []
        self.fault = fault

    def __call__(self, request):
        assert request.url.host == "api.openai.com" and request.url.scheme == "https"
        assert request.method == "POST" and request.headers["Authorization"] == "Bearer " + KEY
        obj = json.loads(request.content)
        self.calls.append((request.url.path, obj))
        if request.url.path.endswith("/input_tokens"):
            if self.fault == "count_over":
                return httpx.Response(200, json={"object": "response.input_tokens", "input_tokens": 101})
            if self.fault == "count_bool":
                return httpx.Response(200, json={"object": "response.input_tokens", "input_tokens": True})
            return httpx.Response(200, json={"object": "response.input_tokens", "input_tokens": 8})
        assert request.url.path == "/v1/responses"
        assert obj["store"] is False and obj["tools"] == [] and obj["tool_choice"] == "none"
        assert obj["truncation"] == "disabled" and obj["max_output_tokens"] == 100
        assert obj["model"] == MODEL and obj["text"]["format"]["strict"] is True
        if self.fault == "http":
            return httpx.Response(429, text="SENSITIVE_PROVIDER_ERROR")
        if self.fault == "redirect":
            return httpx.Response(302, headers={"Location": "https://example.org/secret"})
        if self.fault == "deep":
            return httpx.Response(200, content=b"["*2000+b"]"*2000)
        if self.fault == "oversized":
            return httpx.Response(200, content=b"x"*262145)
        if self.fault == "encoding":
            return httpx.Response(200, content=b"{}", headers={"Content-Encoding": "gzip"})
        if self.fault == "duplicate":
            return httpx.Response(200, content=b'{"object":"response","object":null}')
        stage = Stage(obj["text"]["format"]["schema"]["properties"]["stage"]["enum"][0])
        reply = FixtureAdapter().invoke(StageRequest(stage, obj["input"], canonical(obj["text"]["format"]["schema"]),
                                                   "2.2b.1", 1, 100, 100))
        result = {"object": "response", "status": "completed", "model": MODEL,
                  "error": None, "incomplete_details": None, "usage": {"input_tokens": 8, "output_tokens": 4},
                  "output": [{"type": "reasoning", "summary": [{"text": "SENSITIVE_REASONING"}]},
                             {"type": "message", "role": "assistant", "status": "completed",
                              "content": [{"type": "output_text", "text": reply.content}]}]}
        if self.fault == "refusal":
            result["output"][-1]["content"] = [{"type": "refusal", "refusal": "SENSITIVE_REFUSAL"}]
        elif self.fault == "incomplete":
            result["status"] = "incomplete"
        elif self.fault == "model":
            result["model"] = "wrong-model"
        elif self.fault == "usage":
            result["usage"]["output_tokens"] = 101
        elif self.fault == "tool":
            result["output"].append({"type": "function_call"})
        elif self.fault == "schema":
            result["output"][-1]["content"][0]["text"] = "{}"
        return httpx.Response(200, json=result)


def test_default_disabled_no_transport_or_reservation(tmp_path):
    b, endpoint = book(tmp_path), FakeEndpoint()
    adapter, pol = provider(b, endpoint, enabled=False)
    result = run_agents(demo_ledger(), adapter=adapter, policy=pol, budget=b)
    assert result["reason"] == "adapter_not_authorized" and not endpoint.calls
    assert b.usage() == {"daily": D(0), "monthly": D(0)}


@pytest.mark.parametrize("mode,stages", [("single", 1), ("team", 4)])
def test_mock_provider_end_to_end_and_reopen(tmp_path, mode, stages):
    b, endpoint = book(tmp_path), FakeEndpoint()
    adapter, pol = provider(b, endpoint)
    result = run_agents(demo_ledger(), mode=mode, adapter=adapter, policy=pol, budget=b)
    assert result["decision_status"] == "research_only" and result["external_model_calls"] == stages
    assert len(endpoint.calls) == stages*2
    for i in range(0, len(endpoint.calls), 2):
        count, generation = endpoint.calls[i][1], endpoint.calls[i+1][1]
        assert all(generation[k] == v for k, v in count.items())
        assert "reservation_id" not in json.dumps(generation)
    assert book(tmp_path, create=False).used == D("0.000028")*stages
    assert "SENSITIVE_REASONING" not in json.dumps(result) and KEY not in json.dumps(result)
    assert result["risk_increase_authorized"] is False


@pytest.mark.parametrize("fault", ["count_over", "count_bool", "http", "redirect", "deep", "oversized",
                                   "encoding", "duplicate", "refusal", "incomplete", "model", "usage", "tool"])
def test_provider_failure_reserves_full_and_no_retry(tmp_path, fault):
    b, endpoint = book(tmp_path), FakeEndpoint(fault)
    adapter, pol = provider(b, endpoint)
    result = run_agents(demo_ledger(), adapter=adapter, policy=pol, budget=b)
    assert result["reason"] == "invalid_stage" and result["external_model_calls"] == 1
    assert len(endpoint.calls) == (1 if fault.startswith("count") else 2)
    assert b.used == D("0.0005") and "SENSITIVE" not in json.dumps(result)


def test_provider_valid_usage_schema_failure_settled(tmp_path):
    b, endpoint = book(tmp_path), FakeEndpoint("schema")
    adapter, pol = provider(b, endpoint)
    result = run_agents(demo_ledger(), adapter=adapter, policy=pol, budget=b)
    assert result["reason"] == "invalid_stage" and b.used == D("0.000028")


def test_bound_ticket_and_policy_mismatch_do_not_send(tmp_path):
    b, endpoint = book(tmp_path), FakeEndpoint()
    adapter, pol = provider(b, endpoint)
    from crypto_advisor.agent_schema import response_schema
    req = StageRequest(Stage.SINGLE, "{}", canonical(response_schema(Stage.SINGLE)), "2.2b.1", 1, 100, 100)
    with pytest.raises(ValueError):
        adapter.invoke(req)
    ticket = b._reserve(D("0.0005"), request_fingerprint(req, MODEL))
    with pytest.raises(ValueError):
        adapter.invoke(replace(req, reservation_id=ticket, payload_json="changed"))
    assert not endpoint.calls
    different = replace(pol, max_input_tokens=99)
    assert run_agents(demo_ledger(), adapter=adapter, policy=different, budget=b)["reason"] == "adapter_not_authorized"


def test_atomic_day_month_and_restart(tmp_path):
    now = [datetime(2026, 1, 31, 23, tzinfo=timezone.utc)]
    clock = lambda: now[0]
    b = book(tmp_path, daily="0.3", monthly="0.4", clock=clock)
    ticket = b._reserve(D("0.3"))
    assert ticket and b._reserve(D("0.0001")) is None
    b._settle(ticket, D("0.3"), D("0.2"))
    assert b._reserve(D("0.1"))
    now[0] += timedelta(hours=2)
    reopened = book(tmp_path, daily="0.3", monthly="0.4", clock=clock, create=False)
    assert reopened.usage() == {"daily": D(0), "monthly": D(0)}
    assert reopened._reserve(D("0.3"))
    now[0] += timedelta(days=1)
    assert reopened._reserve(D("0.1"))
    assert reopened._reserve(D("0.0001")) is None
    now[0] -= timedelta(days=1)
    with pytest.raises(ValueError, match="unavailable"):
        reopened._reserve(D("0.01"))


def test_concurrent_reservations_no_overspend(tmp_path):
    b = book(tmp_path, daily="0.005", monthly="0.01")
    def reserve(_):
        other = book(tmp_path, daily="0.005", monthly="0.01", create=False)
        return other._reserve(D("0.001"))
    with ThreadPoolExecutor(max_workers=8) as pool:
        tickets = list(pool.map(reserve, range(16)))
    assert len({t for t in tickets if t}) == 5 and b.used == D("0.005")


def test_reservation_stays_charged_claim_once_and_settle_once(tmp_path):
    b = book(tmp_path)
    t = b._reserve(D("0.0005"), "a"*64)
    b.claim(t, D("0.0005"), "a"*64)
    with pytest.raises(ValueError):
        b.claim(t, D("0.0005"), "a"*64)
    assert book(tmp_path, create=False).used == D("0.0005")
    b._settle(t, D("0.0005"), D("0.000028"))
    with pytest.raises(ValueError):
        b._settle(t, D("0.0005"), D("0.000028"))
    assert b.used == D("0.000028")


def test_unknown_or_mismatched_budget_never_overwritten(tmp_path):
    path = tmp_path / "budget.sqlite3"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE unrelated (x TEXT)")
    original = path.read_bytes()
    with pytest.raises(ValueError):
        book(tmp_path, create=False)
    with pytest.raises(ValueError):
        book(tmp_path, create=True)
    assert path.read_bytes() == original


def test_config_mismatch_and_corruption_fail_closed(tmp_path):
    b = book(tmp_path)
    b._reserve(D("0.0005"))
    with pytest.raises(ValueError):
        book(tmp_path, daily="2", monthly="3", create=False)
    with sqlite3.connect(tmp_path / "budget.sqlite3") as db:
        db.execute("UPDATE reservations SET charged='garbage'")
    endpoint = FakeEndpoint()
    adapter, pol = provider(b, endpoint)
    report = run_agents(demo_ledger(), adapter=adapter, policy=pol, budget=b)
    assert report["reason"] == "budget_unavailable" and not endpoint.calls


def test_circuit_opens_and_recovers(tmp_path):
    b, endpoint = book(tmp_path), FakeEndpoint("http")
    tick = [0]
    breaker = CircuitBreaker(failures=2, cooldown_seconds=10, clock=lambda: tick[0])
    adapter, pol = provider(b, endpoint, breaker=breaker)
    for _ in range(2):
        assert run_agents(demo_ledger(), adapter=adapter, policy=pol, budget=b)["reason"] == "invalid_stage"
    assert b.used == D("0.001")
    assert run_agents(demo_ledger(), adapter=adapter, policy=pol, budget=b)["reason"] == "circuit_open"
    assert len(endpoint.calls) == 4 and b.used == D("0.001")
    tick[0] = 10
    endpoint.fault = None
    assert run_agents(demo_ledger(), mode="single", adapter=adapter, policy=pol, budget=b)["decision_status"] == "research_only"
    assert breaker.available()


def test_transport_cancel_on_deadline_and_retain_budget(tmp_path):
    from threading import Event
    cancelled = Event()
    async def hanging(_):
        try:
            await asyncio.sleep(5)
        finally:
            cancelled.set()
        return httpx.Response(200, json={})
    b = book(tmp_path)
    adapter, pol = provider(b, hanging, options=policy(stage_seconds=1))
    start = time.monotonic()
    report = run_agents(demo_ledger(), adapter=adapter, policy=pol, budget=b)
    assert report["reason"] == "timeout" and time.monotonic()-start < 2.5
    assert cancelled.wait(0.5) and b.used == D("0.0005")


def test_offline_paired_evaluation_is_safety_not_returns():
    result = evaluate_fixture()
    assert result["paired_cases"] == 5 and not result["investment_performance_measured"]
    assert result["budget_per_arm_usd"] == "0"
    for arm in ("single", "team"):
        assert result["aggregate"][arm]["expected_status_matches"] == 5
        assert result["aggregate"][arm]["external_model_calls"] == result["aggregate"][arm]["risk_increase_violations"] == 0
    assert result["aggregate"]["single"]["validated_stages"] == 3
    assert result["aggregate"]["team"]["validated_stages"] == 12


@pytest.mark.parametrize("during", ["serialization", "validation"])
def test_pr4_deterministic_deadline_observation(monkeypatch, during, tmp_path):
    import crypto_advisor.agents as agents
    clock = [0.]
    monkeypatch.setattr(agents, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    if during == "serialization":
        real = agents.canonical
        def advance(obj):
            clock[0] = 2.
            return real(obj)
        monkeypatch.setattr(agents, "canonical", advance)
    else:
        real = agents.validated_response
        def advance(*args):
            result = real(*args)
            clock[0] = 2.
            return result
        monkeypatch.setattr(agents, "validated_response", advance)
    class Metered(FixtureAdapter):
        external = True
        def invoke(self, req):
            return replace(super().invoke(req), input_tokens=8, output_tokens=4)
    budget = book(tmp_path)
    report = run_agents(demo_ledger(), policy=policy(run_seconds=1), adapter=Metered(), budget=budget)
    assert report["reason"] == "timeout" and report["stages"] == []
    assert budget.used == (D(0) if during == "serialization" else D("0.000028"))
    assert report["external_model_calls"] == (0 if during == "serialization" else 1)


@pytest.mark.parametrize("value", [D("NaN"), D("Infinity"), D("-1"), D("1E-25"), D("1000001"), 0.1, True, D(0)])
def test_invalid_persistent_amounts(tmp_path, value):
    b = book(tmp_path)
    with pytest.raises(ValueError):
        b._reserve(value)
    assert b.used == 0


def test_exact_smallest_reservation(tmp_path):
    b = book(tmp_path)
    t = b._reserve(D("1E-24"))
    assert t and b.used == D("1E-24")
    b._settle(t, D("1E-24"), D("1E-24"))
    assert b.used == D("1E-24")


def test_provider_projection_rejects_private_fields_even_with_bound_ticket(tmp_path):
    from crypto_advisor.agent_schema import response_schema
    b, endpoint = book(tmp_path), FakeEndpoint()
    adapter, pol = provider(b, endpoint)
    # Capture a real local runner projection, then add a forbidden field.
    class Capture(FixtureAdapter):
        def invoke(self, req):
            self.req = req
            return super().invoke(req)
    spy = Capture()
    run_agents(demo_ledger(), mode="single", adapter=spy)
    obj = json.loads(spy.req.payload_json)
    obj["private_account"] = "SENSITIVE_FIXTURE"
    req = replace(spy.req, payload_json=canonical(obj), max_input_tokens=100, max_output_tokens=100)
    t = b._reserve(D("0.0005"), request_fingerprint(req, MODEL))
    with pytest.raises(ValueError):
        adapter.invoke(replace(req, reservation_id=t))
    assert not endpoint.calls and b.used == D("0.0005")


def test_circuit_half_open_exclusive_probe():
    tick = [0]
    breaker = CircuitBreaker(failures=1, cooldown_seconds=2, clock=lambda: tick[0])
    breaker.enter()
    breaker.finish(False)
    assert not breaker.available()
    tick[0] = 2
    assert breaker.available()
    breaker.enter()
    assert not breaker.available()
    with pytest.raises(ValueError):
        breaker.enter()
    breaker.finish(True)
    assert breaker.available()


def test_live_mode_requires_exact_persistent_budget_identity(tmp_path):
    from crypto_advisor.agents import Budget
    b, endpoint = book(tmp_path), FakeEndpoint()
    adapter, pol = provider(b, endpoint)
    assert run_agents(demo_ledger(), adapter=adapter, policy=pol, budget=Budget(D(1)))["reason"] == "adapter_not_authorized"
    assert not endpoint.calls and b.used == 0


def test_evaluation_cli_is_offline_and_exclusive(monkeypatch, capsys):
    from crypto_advisor.cli import main
    def prohibited(*args, **kwargs):
        raise AssertionError("network not permitted")
    monkeypatch.setattr(httpx, "AsyncClient", prohibited)
    assert main(["--evaluation-demo"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["paired_cases"] == 5 and not report["investment_performance_measured"]
    with pytest.raises(SystemExit) as exc:
        main(["--evaluation-demo", "--agent-demo", "team"])
    assert exc.value.code == 2


def _capture_request():
    class Capture(FixtureAdapter):
        def invoke(self, req):
            self.req = req
            return super().invoke(req)
    spy = Capture()
    run_agents(demo_ledger(), mode="single", adapter=spy)
    return replace(spy.req, max_input_tokens=100, max_output_tokens=100, timeout_seconds=1)


def _bound(budget, req):
    return replace(req, reservation_id=budget._reserve(D("0.0005"), request_fingerprint(req, MODEL)))


def test_blocked_claim_caller_timeout_never_admits_network(tmp_path, monkeypatch):
    from threading import Event
    b, endpoint = book(tmp_path), FakeEndpoint()
    tick = [0]
    breaker = CircuitBreaker(failures=1, cooldown_seconds=10, clock=lambda: tick[0])
    breaker.enter()
    breaker.finish(False)
    tick[0] = 10  # half-open
    adapter, pol = provider(b, endpoint, options=policy(stage_seconds=1), breaker=breaker)
    entered, release, done = Event(), Event(), Event()
    claim, abort = b.claim, breaker.abort

    def slow_claim(*args):
        entered.set()
        if not release.wait(8):
            raise RuntimeError("test synchronization failed")
        return claim(*args)

    def observe_abort():
        abort()
        done.set()

    monkeypatch.setattr(b, "claim", slow_claim)
    monkeypatch.setattr(breaker, "abort", observe_abort)
    try:
        report = run_agents(demo_ledger(), mode="single", adapter=adapter, policy=pol, budget=b)
        assert entered.is_set() and report["reason"] == "timeout"
        assert not endpoint.calls and not breaker.available()
        assert b.used == D("0.0005")
    finally:
        release.set()
    assert done.wait(5)
    assert not endpoint.calls and breaker.available()
    # No new remote failure or success; preserve original half-open state.
    assert breaker._failures == 1 and breaker._until == 10


@pytest.mark.parametrize("late_path", ["/v1/responses/input_tokens", "/v1/responses"])
def test_late_transport_ignoring_cancellation_cannot_recover_breaker(tmp_path, monkeypatch, late_path):
    from threading import Event
    b, endpoint = book(tmp_path), FakeEndpoint()
    tick = [0]
    breaker = CircuitBreaker(failures=1, cooldown_seconds=10, clock=lambda: tick[0])
    breaker.enter()
    breaker.finish(False)
    tick[0] = 10
    started, cancelled, cancelled_twice, release, done = Event(), Event(), Event(), Event(), Event()
    finish = breaker.finish

    def observed_finish(ok):
        finish(ok)
        done.set()

    monkeypatch.setattr(breaker, "finish", observed_finish)

    async def delayed(req):
        if req.url.path == late_path:
            started.set()
            # Simulate an already-admitted transport that suppresses cancellation.
            # Release only after the caller returned; no live I/O.
            until = time.monotonic() + 8
            while not release.is_set() and time.monotonic() < until:
                try:
                    await asyncio.sleep(.01)
                except asyncio.CancelledError:
                    if cancelled.is_set():
                        cancelled_twice.set()
                    cancelled.set()
        return endpoint(req)

    adapter, pol = provider(b, delayed, options=policy(stage_seconds=1), breaker=breaker)
    try:
        report = run_agents(demo_ledger(), mode="single", adapter=adapter, policy=pol, budget=b)
        assert started.is_set() and cancelled.is_set() and report["reason"] == "timeout"
        assert cancelled_twice.wait(2)  # outer caller actively cancels the already timed-out task
        assert b.used == D("0.0005") and not breaker.available()
        tick[0] = 11
    finally:
        release.set()
    assert done.wait(5)
    assert breaker._until == 21 and not breaker.available()
    assert [x[0] for x in endpoint.calls] == (["/v1/responses/input_tokens"] if late_path.endswith("input_tokens")
                                               else ["/v1/responses/input_tokens", "/v1/responses"])
    tick[0] = 21
    assert breaker.available()


def test_reservation_deadline_expiry_does_not_start_adapter(tmp_path, monkeypatch):
    import crypto_advisor.agents as agents
    clock = [0.]
    monkeypatch.setattr(agents, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    b = book(tmp_path)
    reserve = b._reserve

    def advancing(*args):
        ticket = reserve(*args)
        clock[0] = 2.
        return ticket

    monkeypatch.setattr(b, "_reserve", advancing)

    class NoCall(FixtureAdapter):
        external = True
        def invoke(self, req):
            pytest.fail("adapter must not run")

    result = run_agents(demo_ledger(), adapter=NoCall(), policy=policy(run_seconds=1), budget=b)
    assert result["reason"] == "timeout" and result["external_model_calls"] == 0
    assert b.used == D("0.0005")


@pytest.mark.parametrize("failure", ["projection", "midnight", "claim", "preflight_timeout"])
def test_local_failure_does_not_extend_half_open(tmp_path, monkeypatch, failure):
    now = [datetime(2026, 1, 31, 23, 59, tzinfo=timezone.utc)]
    b, endpoint = book(tmp_path, clock=lambda: now[0]), FakeEndpoint()
    tick = [0]
    breaker = CircuitBreaker(failures=1, cooldown_seconds=10, clock=lambda: tick[0])
    breaker.enter()
    breaker.finish(False)
    tick[0] = 10
    adapter, _ = provider(b, endpoint, breaker=breaker)
    req = _capture_request()
    if failure == "projection":
        req = replace(req, payload_json="{}")
    req = _bound(b, req)
    if failure == "midnight":
        now[0] += timedelta(minutes=2)
    elif failure == "claim":
        def fail(*args):
            raise ValueError("local sqlite failure")
        monkeypatch.setattr(b, "claim", fail)
    elif failure == "preflight_timeout":
        req = replace(req, deadline_monotonic=time.monotonic() - 1)
    with pytest.raises((ValueError, TimeoutError)):
        adapter.invoke(req)
    assert not endpoint.calls and breaker.available()
    assert breaker._failures == 1 and breaker._until == 10
    with sqlite3.connect(tmp_path / "budget.sqlite3") as db:
        assert db.execute("SELECT day,state FROM reservations").fetchone() == ("2026-01-31", "reserved")


@pytest.mark.parametrize("start,expected_month", [(datetime(2026, 1, 31, 23, tzinfo=timezone.utc), "0"),
                                                    (datetime(2026, 1, 15, 23, tzinfo=timezone.utc), "0.1")])
def test_claimed_cross_day_settlement_stays_in_original_bucket(tmp_path, start, expected_month):
    now = [start]
    b = book(tmp_path, daily="0.3", monthly="0.4", clock=lambda: now[0])
    t = b._reserve(D("0.3"), "a"*64)
    b.claim(t, D("0.3"), "a"*64)
    now[0] += timedelta(hours=2)
    b._settle(t, D("0.3"), D("0.1"))
    assert b.usage() == {"daily": D(0), "monthly": D(expected_month)}
    with sqlite3.connect(tmp_path / "budget.sqlite3") as db:
        day, state = db.execute("SELECT day,state FROM reservations").fetchone()
        assert day == start.date().isoformat() and state == "settled"
    assert b._reserve(D("0.3"))
    assert b._reserve(D("0.0001")) is None


@pytest.mark.parametrize("model", ["gpt-4.1-2025-04-14", "gpt-4.1-mini-2025-04-14", "gpt-5.2-2026-01-01"])
def test_dotted_model_snapshot_and_readonly_identity(tmp_path, model):
    b = book(tmp_path)
    a = OpenAIResponsesAdapter(model=model, budget=b, policy=policy())
    assert a.model_version == model
    with pytest.raises(AttributeError):
        a.model_version = "another-alias"


@pytest.mark.parametrize("model", ["gpt-4.1", "gpt-4..1-2025-04-14", ".gpt-2025-04-14", "gpt.-2025-04-14", "gpt/4-2025-04-14"])
def test_reject_model_alias_or_invalid_punctuation(tmp_path, model):
    with pytest.raises(ValueError):
        OpenAIResponsesAdapter(model=model, budget=book(tmp_path), policy=policy())


def test_outbound_schema_subset_but_local_validation_unchanged(tmp_path):
    from crypto_advisor.agent_schema import response_schema, validated_response
    b, endpoint = book(tmp_path), FakeEndpoint()
    adapter, pol = provider(b, endpoint)
    result = run_agents(demo_ledger(), mode="team", adapter=adapter, policy=pol, budget=b)
    assert result["decision_status"] == "research_only"
    for _, body in endpoint.calls:
        schema = body["text"]["format"]["schema"]
        assert body["text"]["format"]["strict"] is True
        assert all(k not in json.dumps(schema) for k in ("maxLength", "minItems", "maxItems"))
        assert schema["additionalProperties"] is False
        assert set(schema["required"]) == set(schema["properties"])
    assert response_schema(Stage.SINGLE)["properties"]["claims"]["minItems"] == 1
    obj = json.loads(FixtureAdapter().invoke(_capture_request()).content)
    obj["claims"] = []
    with pytest.raises(ValueError):
        validated_response(canonical(obj), Stage.SINGLE, demo_ledger())


def test_half_open_failure_restarts_full_cooldown():
    tick = [0]
    breaker = CircuitBreaker(failures=2, cooldown_seconds=10, clock=lambda: tick[0])
    for _ in range(2):
        breaker.enter()
        breaker.finish(False)
    tick[0] = 10
    breaker.enter()
    tick[0] = 13
    breaker.finish(False)
    assert not breaker.available()
    tick[0] = 22
    assert not breaker.available()
    tick[0] = 23
    assert breaker.available()


def test_budget_creation_preflight_and_failure_cleanup(tmp_path):
    path = tmp_path / "budget.sqlite3"
    with pytest.raises(ValueError):
        book(tmp_path, clock=lambda: datetime(2026, 1, 1))
    assert not path.exists()
    times = iter([datetime(2026, 1, 1, tzinfo=timezone.utc), datetime(2026, 1, 1)])
    with pytest.raises(ValueError):
        book(tmp_path, clock=lambda: next(times))
    assert not path.exists()
    assert book(tmp_path).used == 0


@pytest.mark.parametrize("kind", ["relative", "suffix", "repo", "missing_parent", "symlink"])
def test_budget_private_path_rejections(tmp_path, kind):
    if kind == "symlink":
        target = tmp_path / "real.sqlite3"
        target.write_bytes(b"existing")
        path = tmp_path / "link.sqlite3"
        try:
            path.symlink_to(target)
        except (OSError, NotImplementedError):
            pytest.skip("symlink creation requires OS permission")
    else:
        path = {"relative": Path("relative.sqlite3"), "suffix": tmp_path / "budget.db",
                "repo": Path(__file__).resolve().parents[1] / "do-not-create.sqlite3",
                "missing_parent": tmp_path / "missing" / "budget.sqlite3"}[kind]
    with pytest.raises(ValueError):
        PersistentBudget(path, daily_limit=D(1), monthly_limit=D(2), create=True)
    if kind == "symlink":
        assert path.is_symlink() and target.read_bytes() == b"existing"
    else:
        assert not path.exists()


def _process_reserve(path):
    return PersistentBudget(Path(path), daily_limit=D("0.005"), monthly_limit=D("0.01"))._reserve(D("0.001"))


def test_spawn_processes_share_budget_atomic_cap(tmp_path):
    from multiprocessing import get_context
    from concurrent.futures import ProcessPoolExecutor
    b = book(tmp_path, daily="0.005", monthly="0.01")
    with ProcessPoolExecutor(max_workers=3, mp_context=get_context("spawn")) as executor:
        tickets = list(executor.map(_process_reserve, [str(tmp_path / "budget.sqlite3")]*12))
    assert len({t for t in tickets if t}) == 5
    assert b.usage() == {"daily": D("0.005"), "monthly": D("0.005")}


def test_evaluation_aggregates_from_detail_and_nonzero_cost():
    from crypto_advisor.evaluation import _aggregate
    result = evaluate_fixture()
    for arm in ("single", "team"):
        rows = [case[arm] for case in result["cases"]]
        for key in ("input_tokens", "output_tokens", "stage_elapsed_ms", "final_claims",
                    "cited_envelopes", "required_envelopes"):
            assert result["aggregate"][arm][key] == sum(row[key] for row in rows)
        assert result["aggregate"][arm]["cost_usd"] == "0"
    pairs = result["cases"]
    pairs[0]["single"]["cost_usd"] = "0.000000000000000000000001"
    pairs[1]["single"]["cost_usd"] = "0.000000000000000000000002"
    assert D(_aggregate(pairs, "single")["cost_usd"]) == D("3E-24")
    assert _aggregate([], "single")["evidence_coverage_ratio"] is None


def test_evaluation_cli_closed_stdout_pipe():
    import subprocess
    with subprocess.Popen([sys.executable, "-m", "crypto_advisor", "--evaluation-demo"],
                          cwd=Path(__file__).resolve().parents[1] / "scripts",
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
        proc.stdout.close()
        err = proc.stderr.read()
        assert proc.wait(timeout=20) == 2
    assert b"Advisor stopped:" in err and b"Traceback" not in err and b"Exception ignored" not in err


@pytest.mark.parametrize("error", [ValueError("SENSITIVE_FIXTURE"), OSError("SENSITIVE_FIXTURE")])
def test_evaluation_cli_error_redacted(monkeypatch, capsys, error):
    from crypto_advisor.cli import main
    def fail():
        raise error
    monkeypatch.setattr("crypto_advisor.evaluation.evaluate_fixture", fail)
    assert main(["--evaluation-demo"]) == 2
    capture = capsys.readouterr()
    assert not capture.out and "Advisor stopped:" in capture.err and "SENSITIVE_FIXTURE" not in capture.err
