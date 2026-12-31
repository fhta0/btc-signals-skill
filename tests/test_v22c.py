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
