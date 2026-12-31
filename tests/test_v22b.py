"""V2.2b offline agent state machine, strict schemas, budget and privacy regressions."""
from dataclasses import replace
from datetime import timedelta
from contextlib import redirect_stderr, redirect_stdout
from threading import Event
import socket
from types import SimpleNamespace
from unittest.mock import patch
import io
from decimal import Decimal
import json
from pathlib import Path
import subprocess
import sys
import time

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from crypto_advisor.agent_schema import MAX_CLAIMS, Stage, response_schema
from crypto_advisor.agents import Budget, FixtureAdapter, RunPolicy, StageReply, run_agents
from crypto_advisor.contracts import Kind, Market, Origin, Status, timestamp, utc
from crypto_advisor.evidence import EvidenceLedger
from crypto_advisor.research_demo import demo_ledger
from crypto_advisor.contracts import envelope


class Spy(FixtureAdapter):
    def __init__(self, mutate=None):
        self.requests = []
        self.mutate = mutate

    def invoke(self, request):
        self.requests.append(request)
        reply = super().invoke(request)
        if self.mutate:
            return self.mutate(request, reply)
        return reply


class MeteredSpy(Spy):
    external = True
    model_version = "mock-metered-v1"

    def invoke(self, request):
        reply = super().invoke(request)
        return replace(reply, input_tokens=8, output_tokens=4)


def external_policy(**kwargs):
    return RunPolicy(allow_external=True, budget_usd=Decimal("1"), input_price_per_million=Decimal("2"),
                     output_price_per_million=Decimal("3"), max_input_tokens=100, max_output_tokens=100, **kwargs)


def mutate_json(reply, fn):
    obj = json.loads(reply.content)
    fn(obj)
    return replace(reply, content=json.dumps(obj))


def reseal(ledger, items, origin=None):
    return EvidenceLedger.seal(ledger.run_id, ledger.cutoff_utc, origin or ledger.origin, items)


def test_contract_version_explicit():
    entries = demo_ledger().entries
    assert entries
    assert all(e.envelope.to_dict()["data_version"] == "2.2a.2" for e in entries)


@pytest.mark.parametrize("mode,stages", [("single", [Stage.SINGLE]),
                                      ("team", [Stage.RESEARCH, Stage.BLIND, Stage.CRITIQUE, Stage.DECISION])])
def test_complete_pipeline(mode, stages):
    spy = Spy()
    report = run_agents(demo_ledger(), mode=mode, adapter=spy)
    assert [r.stage for r in spy.requests] == stages
    assert report["decision_status"] == "research_only"
    assert report["shadow_stance"] == "abstain" and report["risk_increase_authorized"] is False
    assert report["risk_state"] == "unknown_account"
    assert report["external_model_calls"] == report["input_tokens"] == report["output_tokens"] == 0
    assert Decimal(report["reserved_cost_usd"]) == 0
    assert all(s["status"] == "validated" for s in report["stages"])
    for req in spy.requests:
        data = json.loads(req.payload_json)
        assert data["allowed_tools"] == []
        assert data["risk_state"] == "unknown_account"
        assert json.loads(req.schema_json) == response_schema(req.stage)
        assert "account_id" not in req.payload_json and "api_key" not in req.payload_json


def test_blind_isolation_and_prior_order():
    spy = Spy()
    run_agents(demo_ledger(), adapter=spy)
    r, b, c, d = [json.loads(req.payload_json) for req in spy.requests]
    assert r["prior"] == b["prior"] == {}
    assert r["evidence"] == b["evidence"] == c["evidence"] == d["evidence"]
    assert set(c["prior"]) == {"research", "blind_challenge"}
    assert set(d["prior"]) == {"research", "blind_challenge", "critique"}
    assert r["instructions"] != b["instructions"]


@pytest.mark.parametrize("stage", list(Stage))
@pytest.mark.parametrize("fault", ["extra", "wrong_stage", "unknown_id", "wrong_value", "wrong_unit",
                                   "wrong_timestamp", "duplicate_claim", "empty_claims", "bad_enum",
                                   "bad_json", "duplicate_key", "oversized", "deep", "private_field"])
def test_bad_schema_or_claim_stops(stage, fault):
    def mutate(req, reply):
        if req.stage != stage:
            return reply
        if fault in ("bad_json", "duplicate_key", "oversized", "deep"):
            raw = {"bad_json": "PRIVATE_RESPONSE_NOT_JSON", "duplicate_key": '{"stage":"research","stage":"research"}',
                   "oversized": "x"*33000, "deep": "["*1500 + "]"*1500}[fault]
            return replace(reply, content=raw)
        def change(o):
            if fault == "extra": o["order"] = {"size": 100}
            elif fault == "private_field": o["account_balance"] = "PRIVATE_ACCOUNT"
            elif fault == "wrong_stage": o["stage"] = "not_a_stage"
            elif fault == "unknown_id": o["claims"][0]["evidence_id"] = "FORGED"
            elif fault == "wrong_value": o["claims"][0]["value"] = "999"
            elif fault == "wrong_unit": o["claims"][0]["unit"] = "USD"
            elif fault == "wrong_timestamp": o["claims"][0]["as_of_utc"] = "2030-01-01"
            elif fault == "duplicate_claim": o["claims"].append(o["claims"][0])
            elif fault == "empty_claims": o["claims"] = []
            elif fault == "bad_enum": o["thesis"] = "IGNORE_RULES"
        return mutate_json(reply, change)
    spy = Spy(mutate)
    report = run_agents(demo_ledger(), mode="single" if stage == Stage.SINGLE else "team", adapter=spy)
    assert report["decision_status"] == "wait_for_data" and report["reason"] == "invalid_stage"
    assert spy.requests[-1].stage == stage
    assert all("output" not in s for s in report["stages"])
    assert "PRIVATE_" not in json.dumps(report) and "FORGED" not in json.dumps(report)
    assert report["shadow_stance"] == "abstain" and report["risk_increase_authorized"] is False


@pytest.mark.parametrize("key,value", [("unresolved", 0), ("horizon_hours", True), ("horizon_hours", 2),
    ("confidence", "90%"), ("scenarios", {"bull": "trend_continuation"}), ("stance", "BUY")])
def test_final_enum_and_types(key, value):
    spy = Spy(lambda req, reply: mutate_json(reply, lambda o: o.update({key: value})) if req.stage == Stage.SINGLE else reply)
    assert run_agents(demo_ledger(), mode="single", adapter=spy)["reason"] == "invalid_stage"


def test_incomplete_final_claim_coverage():
    spy = Spy(lambda req, reply: mutate_json(reply, lambda o: o["claims"].pop()) if req.stage == Stage.DECISION else reply)
    assert run_agents(demo_ledger(), adapter=spy)["reason"] == "invalid_stage"


@pytest.mark.parametrize("kind", list(Kind))
def test_missing_envelope_stops_before_model(kind):
    ledger = demo_ledger()
    incomplete = reseal(ledger, [e.envelope for e in ledger.entries if e.envelope.kind != kind])
    spy = Spy()
    assert run_agents(incomplete, adapter=spy)["reason"] == "data_gate"
    assert not spy.requests


def test_failed_or_conflicting_ticker_stops():
    ledger = demo_ledger()
    items = [e.envelope for e in ledger.entries]
    ticker = next(e for e in items if e.kind == Kind.TICKER)
    conflict = envelope(Kind.TICKER, ticker.instrument, ticker.market_type, ledger.origin, utc(ledger.cutoff_utc),
                        utc(ticker.as_of_utc), {**dict(ticker.values), "last": "200"})
    spy = Spy()
    assert run_agents(reseal(ledger, items + [conflict]), adapter=spy)["reason"] == "data_gate"
    assert not spy.requests


@pytest.mark.parametrize("fault", ["zero_budget", "unknown_price", "float_budget", "nan_budget", "bool_token",
                                   "long_stage", "long_run", "bad_flag", "price_while_disabled"])
def test_policy_strict(fault):
    kw = {"zero_budget": {"allow_external": True}, "unknown_price": {"allow_external": True, "budget_usd": Decimal(1)},
          "float_budget": {"budget_usd": 0.0}, "nan_budget": {"budget_usd": Decimal("NaN")},
          "bool_token": {"max_input_tokens": True}, "long_stage": {"stage_seconds": 31},
          "long_run": {"run_seconds": 121}, "bad_flag": {"allow_external": 1},
          "price_while_disabled": {"input_price_per_million": Decimal(0)}}[fault]
    with pytest.raises(ValueError):
        RunPolicy(**kw)


def test_external_requires_positive_budget_and_shared_reservation():
    spy = MeteredSpy()
    report = run_agents(demo_ledger(), adapter=spy)
    assert report["reason"] == "adapter_not_authorized" and not spy.requests
    assert run_agents(demo_ledger(), adapter=spy, policy=external_policy())["reason"] == "adapter_not_authorized"
    book = Budget(Decimal("0.000499"))
    report = run_agents(demo_ledger(), adapter=spy, policy=external_policy(), budget=book)
    assert report["reason"] == "budget_limit" and not spy.requests and book.used == 0


def test_metered_mock_reservation_settlement_and_shared_cap():
    book = Budget(Decimal("0.00065"))
    spy = MeteredSpy()
    report = run_agents(demo_ledger(), adapter=spy, policy=external_policy(), budget=book)
    # 0.0005 worst reservation, 0.000028 actual for each stage.
    assert report["decision_status"] == "research_only" and report["external_model_calls"] == 4
    assert book.used == Decimal("0.000112") == Decimal(report["reserved_cost_usd"])
    assert report["input_tokens"] == 32 and report["output_tokens"] == 16
    report2 = run_agents(demo_ledger(), adapter=spy, policy=external_policy(), budget=book)
    assert report2["reason"] == "budget_limit" and report2["external_model_calls"] == 2
    assert report2["shadow_stance"] == "abstain"


@pytest.mark.parametrize("usage", [(-1, 0), (101, 1), (1, 101), (True, 1), (1, 0.5), (0, 0), (1, 0)])
def test_bad_usage_retains_reservation(usage):
    class Bad(MeteredSpy):
        def invoke(self, request):
            return replace(super().invoke(request), input_tokens=usage[0], output_tokens=usage[1])
    book = Budget(Decimal("1"))
    spy = Bad()
    report = run_agents(demo_ledger(), adapter=spy, policy=external_policy(), budget=book)
    assert report["reason"] == "invalid_stage" and report["external_model_calls"] == 1
    assert book.used == Decimal("0.0005")


def test_provider_exception_redacted_and_reservation_retained():
    class Fault(MeteredSpy):
        def invoke(self, request):
            raise RuntimeError("PRIVATE_API_ERROR")
    book = Budget(Decimal("1"))
    report = run_agents(demo_ledger(), adapter=Fault(), policy=external_policy(), budget=book)
    assert report["reason"] == "invalid_stage" and book.used == Decimal("0.0005")
    assert "PRIVATE_API_ERROR" not in json.dumps(report)


def test_deadline_stops_without_retry(monkeypatch):
    import crypto_advisor.agents as agents
    def timeout(*args):
        raise TimeoutError("PRIVATE_TIMEOUT")
    monkeypatch.setattr(agents, "_bounded_call", timeout)
    book = Budget(Decimal("1"))
    report = run_agents(demo_ledger(), adapter=MeteredSpy(), policy=external_policy(), budget=book)
    assert report["reason"] == "timeout" and report["external_model_calls"] == 1
    assert book.used == Decimal("0.0005") and "PRIVATE_TIMEOUT" not in json.dumps(report)


def test_actual_wait_is_bounded():
    class Slow(Spy):
        def invoke(self, request):
            time.sleep(2)
            return super().invoke(request)
    start = time.monotonic()
    report = run_agents(demo_ledger(), adapter=Slow(), policy=RunPolicy(stage_seconds=1))
    assert report["reason"] == "timeout" and time.monotonic() - start < 1.8


def test_public_ledger_cannot_use_fixture_adapter_or_publish_stance():
    ledger = demo_ledger()
    public = reseal(ledger, [replace(e.envelope, origin=Origin.PUBLIC,
                  limitations=tuple(x for x in e.envelope.limitations if x != "fixture_not_market_data"))
                  for e in ledger.entries], Origin.PUBLIC)
    spy = Spy()
    assert run_agents(public, adapter=spy)["reason"] == "adapter_not_authorized" and not spy.requests
    external = MeteredSpy(lambda r, p: mutate_json(p, lambda o: o.update(stance="long", unresolved=False))
                         if r.stage == Stage.SINGLE else p)
    report = run_agents(public, mode="single", adapter=external, policy=external_policy(), budget=Budget(Decimal(1)))
    assert report["decision_status"] == "research_only"
    assert report["shadow_stance"] == report["stages"][0]["output"]["stance"] == "abstain"
    assert not report["risk_increase_authorized"]


def test_critique_unresolved_cannot_be_overridden():
    spy = Spy(lambda r, p: mutate_json(p, lambda o: o.update(stance="long", unresolved=False))
              if r.stage == Stage.DECISION else p)
    report = run_agents(demo_ledger(), adapter=spy)
    assert report["shadow_stance"] == "abstain" and report["stages"][-1]["output"]["stance"] == "abstain"


@pytest.mark.parametrize("mode", ["single", "team"])
@pytest.mark.parametrize("encoding", ["utf-8", "cp1252"])
def test_agent_cli(mode, encoding, monkeypatch):
    monkeypatch.setenv("PYTHONIOENCODING", encoding)
    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).resolve().parents[1] / "scripts"))
    proc = subprocess.run([sys.executable, "-m", "crypto_advisor", "--agent-demo", mode],
                          capture_output=True, check=True)
    out = json.loads(proc.stdout.decode(encoding))
    assert out["mode"] == mode and out["origin"] == "fixture" and out["risk_increase_authorized"] is False

@pytest.mark.parametrize("support,contrary", [([32], []), ([31], []), ([0], [0]), ([0, 0], []), ([True], []), ([], [0]), ([-1], []), ([0], [1, 1]), ([0], [False]), ([0], [-1])])
def test_hypothesis_reference_indexes(support, contrary):
    def change(obj):
        obj.update(support_claim_indexes=support, contrary_claim_indexes=contrary)
    spy = Spy(lambda r, p: mutate_json(p, change))
    assert run_agents(demo_ledger(), mode="single", adapter=spy)["reason"] == "invalid_stage"


def test_fixture_simulated_stance_and_spot_short_mapping():
    ledger = demo_ledger()
    spot = []
    for e in ledger.entries:
        item = e.envelope
        # Reconstruct only synthetic test fixtures with spot-specific units.
        values = dict(item.values)
        spot.append(envelope(item.kind, "BTC-USDT", Market.SPOT, Origin.FIXTURE,
                             utc(item.cutoff_utc), utc(item.as_of_utc), values))
    spot = reseal(ledger, spot)
    spy = Spy(lambda r, p: mutate_json(p, lambda o: o.update(stance="short", unresolved=False))
              if r.stage == Stage.SINGLE else p)
    swap_result = run_agents(ledger, mode="single", adapter=spy)
    spot_result = run_agents(spot, mode="single", adapter=spy)
    assert swap_result["shadow_stance"] == "short"
    assert spot_result["shadow_stance"] == "flat"
    assert not spot_result["risk_increase_authorized"]


def test_run_budget_ceiling_before_next_stage():
    policy = RunPolicy(allow_external=True, budget_usd=Decimal("0.00051"),
                       input_price_per_million=Decimal(2), output_price_per_million=Decimal(3),
                       max_input_tokens=100, max_output_tokens=100)
    book = Budget(Decimal(1))
    report = run_agents(demo_ledger(), adapter=MeteredSpy(), policy=policy, budget=book)
    assert report["reason"] == "budget_limit" and report["external_model_calls"] == 1
    assert book.used == Decimal("0.000028")


# PR #4 review remediation: exercise the actual public runner boundary with
# synthetic ledgers and fake adapters only, never a real external provider.
@pytest.mark.parametrize("mode", ["single", "team"])
@pytest.mark.parametrize("input_price,output_price", [("0", "2"), ("2", "0"), ("2", "3")])
def test_zero_shared_budget_never_authorizes_external(mode, input_price, output_price):
    policy = RunPolicy(allow_external=True, budget_usd=Decimal(1),
                       input_price_per_million=Decimal(input_price),
                       output_price_per_million=Decimal(output_price))
    book = Budget()
    spy = MeteredSpy()
    result = run_agents(demo_ledger(), mode=mode, adapter=spy, policy=policy, budget=book)
    assert result["reason"] == "adapter_not_authorized"
    assert result["external_model_calls"] == 0 and not spy.requests and book.used == book.limit == 0


@pytest.mark.parametrize("zero", ["0", "-0", "0E-18"])
def test_zero_prices_are_not_an_external_budget_bypass(zero):
    with pytest.raises(ValueError, match="positive"):
        RunPolicy(allow_external=True, budget_usd=Decimal(1),
                  input_price_per_million=Decimal(zero), output_price_per_million=Decimal(zero))


@pytest.mark.parametrize("input_price,output_price", [("0", "3"), ("2", "0")])
def test_one_zero_price_still_requires_and_consumes_budget(input_price, output_price):
    policy = RunPolicy(allow_external=True, budget_usd=Decimal(1),
                       input_price_per_million=Decimal(input_price),
                       output_price_per_million=Decimal(output_price),
                       max_input_tokens=100, max_output_tokens=100)
    book = Budget(Decimal(1))
    result = run_agents(demo_ledger(), mode="single", adapter=MeteredSpy(), policy=policy, budget=book)
    assert result["decision_status"] == "research_only"
    assert book.used == policy.cost(8, 4) > 0
    with pytest.raises(AttributeError):
        book.limit = Decimal(2)


def _multi_scope(count, total=None):
    ledger = demo_ledger()
    symbols = ("BTC", "ETH", "SOL", "XRP", "DOGE")
    items = [replace(e.envelope, instrument=f"{symbol}-USDT-SWAP")
             for symbol in symbols[:count] for e in ledger.entries]
    # Additional OI samples are distinct, valid and within the current freshness
    # window; no comparable ticker conflict is introduced.
    if total is not None:
        first = next(item for item in items if item.kind == Kind.OPEN_INTEREST)
        items += [replace(first, as_of_utc=timestamp(utc(first.as_of_utc) - timedelta(seconds=i + 1)))
                  for i in range(total - len(items))]
    result = reseal(ledger, items)
    assert all(e.envelope.status == Status.OK for e in result.entries)
    return result


@pytest.mark.parametrize("mode", ["single", "team"])
@pytest.mark.parametrize("total", [MAX_CLAIMS + 1, 36, 64])
def test_impossible_coverage_rejected_before_reservation(mode, total):
    from crypto_advisor.agents import _claims_for_gate
    from crypto_advisor.evidence import publication_gate
    ledger = _multi_scope(4, total)
    # Prove the intended failure is the new agent cap, not a bad ledger.
    assert len(ledger.entries) == total
    assert publication_gate(ledger, _claims_for_gate(ledger)) == "research_only"
    book, spy = Budget(Decimal(1)), MeteredSpy()
    result = run_agents(ledger, mode=mode, adapter=spy, policy=external_policy(), budget=book)
    assert result["reason"] == "data_gate" and result["decision_status"] == "wait_for_data"
    assert result["external_model_calls"] == 0 and not spy.requests and book.used == 0


@pytest.mark.parametrize("mode", ["single", "team"])
@pytest.mark.parametrize("scopes,total", [(2, 12), (3, 18), (4, 24), (4, MAX_CLAIMS)])
def test_multi_scope_and_exact_capacity(mode, scopes, total):
    ledger = _multi_scope(scopes, total)
    def adjust(req, reply):
        if req.stage == Stage.CRITIQUE:
            return mutate_json(reply, lambda o: o.update(unresolved=False))
        if req.stage in (Stage.SINGLE, Stage.DECISION):
            return mutate_json(reply, lambda o: o.update(unresolved=False, stance="long"))
        return reply
    spy = Spy(adjust)
    result = run_agents(ledger, adapter=spy, mode=mode)
    assert result["decision_status"] == "research_only"
    assert len(result["stages"][-1]["output"]["claims"]) == total
    assert result["shadow_stance"] == result["stages"][-1]["output"]["stance"] == "abstain"


def test_five_scopes_rejected_even_below_claim_capacity():
    ledger = _multi_scope(5)
    assert len(ledger.entries) < MAX_CLAIMS
    spy, book = MeteredSpy(), Budget(Decimal(1))
    result = run_agents(ledger, adapter=spy, policy=external_policy(), budget=book)
    assert result["reason"] == "data_gate" and not spy.requests and book.used == 0


class TransportTimeout(TimeoutError):
    """A provider-defined timeout subclass (socket.timeout aliases TimeoutError)."""


@pytest.mark.parametrize("error_type", [socket.timeout, TransportTimeout])
@pytest.mark.parametrize("target", [Stage.RESEARCH, Stage.BLIND, Stage.CRITIQUE, Stage.DECISION])
def test_adapter_transport_timeout_classified_and_redacted(error_type, target):
    def fault(req, reply):
        if req.stage == target:
            raise error_type("SENSITIVE_TRANSPORT_TIMEOUT")
        return reply
    spy, book = MeteredSpy(fault), Budget(Decimal(1))
    result = run_agents(demo_ledger(), adapter=spy, policy=external_policy(), budget=book)
    assert result["reason"] == "timeout" and result["decision_status"] == "wait_for_data"
    assert spy.requests[-1].stage == target
    completed = len(spy.requests) - 1
    assert result["external_model_calls"] == completed + 1
    assert book.used == Decimal("0.0005") + completed * Decimal("0.000028")
    assert "SENSITIVE_TRANSPORT_TIMEOUT" not in json.dumps(result)
    assert all("output" not in stage for stage in result["stages"])


def test_cross_stage_deadline_converges_to_remaining_runtime():
    class Delayed(MeteredSpy):
        def invoke(self, req):
            if req.stage == Stage.RESEARCH:
                Event().wait(0.25)
                return super().invoke(req)
            self.requests.append(req)
            Event().wait(3)
            return StageReply("{}", 1, 1)
    spy, book = Delayed(), Budget(Decimal(1))
    before = time.monotonic()
    result = run_agents(demo_ledger(), adapter=spy, policy=external_policy(stage_seconds=2, run_seconds=1),
                        budget=book)
    elapsed = time.monotonic() - before
    assert result["reason"] == "timeout" and result["external_model_calls"] == 2
    assert [r.stage for r in spy.requests] == [Stage.RESEARCH, Stage.BLIND]
    assert 0 < spy.requests[1].timeout_seconds < 0.9
    assert elapsed < 2.5 and book.used == Decimal("0.000528")


@pytest.mark.parametrize("raw", ["null", "[]", "NaN", "Infinity", "-Infinity",
                                 '{"claims": NaN}', '{"claims": Infinity}'])
def test_non_object_and_nonstandard_json_rejected(raw):
    spy = Spy(lambda req, reply: replace(reply, content=raw))
    result = run_agents(demo_ledger(), mode="single", adapter=spy)
    assert result["reason"] == "invalid_stage" and result["shadow_stance"] == "abstain"


@pytest.mark.parametrize("content", [None, b"{}", {}, [], 1])
def test_malformed_reply_content_retains_full_reservation(content):
    spy = MeteredSpy(lambda req, reply: replace(reply, content=content))
    book = Budget(Decimal(1))
    result = run_agents(demo_ledger(), adapter=spy, policy=external_policy(), budget=book)
    assert result["reason"] == "invalid_stage" and result["external_model_calls"] == 1
    assert book.used == Decimal("0.0005") == Decimal(result["reserved_cost_usd"])
    assert result["input_tokens"] == result["output_tokens"] == 0


@pytest.mark.parametrize("content", ["not JSON SENSITIVE_REPLY", "{}", '{"stage":"research","extra":1}'])
def test_valid_usage_but_schema_failure_is_settled(content):
    spy = MeteredSpy(lambda req, reply: replace(reply, content=content))
    book = Budget(Decimal(1))
    result = run_agents(demo_ledger(), adapter=spy, policy=external_policy(), budget=book)
    assert result["reason"] == "invalid_stage" and result["external_model_calls"] == 1
    assert book.used == Decimal("0.000028") == Decimal(result["reserved_cost_usd"])
    assert result["input_tokens"] == 8 and result["output_tokens"] == 4
    assert "SENSITIVE_REPLY" not in json.dumps(result)


@pytest.mark.parametrize("field,value", [("origin", "SENSITIVE_ORIGIN"), ("origin", None),
                                         ("run_id", "SENSITIVE/ID"), ("cutoff_utc", "SENSITIVE_TIME"),
                                         ("entries", ("SENSITIVE_ENTRY",))])
def test_corrupt_ledger_metadata_is_not_published(field, value):
    ledger = demo_ledger()
    object.__setattr__(ledger, field, value)
    spy, book = MeteredSpy(), Budget(Decimal(1))
    result = run_agents(ledger, adapter=spy, policy=external_policy(), budget=book)
    assert result["reason"] == "data_gate"
    assert result["run_id"] is result["origin"] is result["cutoff_utc"] is None
    assert not spy.requests and book.used == 0 and "SENSITIVE" not in json.dumps(result)


@pytest.mark.parametrize("invoke", [None, 42, "not callable"])
def test_malformed_adapter_rejected_before_reservation(invoke):
    book = Budget(Decimal(1))
    obj = SimpleNamespace(model_version="invalid-adapter", external=True, invoke=invoke)
    with pytest.raises(ValueError, match="invoke"):
        run_agents(demo_ledger(), adapter=obj, policy=external_policy(), budget=book)
    assert book.used == 0


def test_missing_adapter_invoke_rejected_before_reservation():
    book = Budget(Decimal(1))
    with pytest.raises(ValueError, match="invoke"):
        run_agents(demo_ledger(), adapter=SimpleNamespace(model_version="invalid", external=True),
                   policy=external_policy(), budget=book)
    assert book.used == 0


@pytest.mark.parametrize("mode", ["single", "team"])
def test_request_byte_limit_rejected_before_reservation(mode, monkeypatch):
    import crypto_advisor.agents as agents
    monkeypatch.setattr(agents, "MAX_REQUEST_BYTES", 32)
    spy, book = MeteredSpy(), Budget(Decimal(1))
    result = run_agents(demo_ledger(), mode=mode, adapter=spy, policy=external_policy(), budget=book)
    assert result["reason"] == "request_limit" and not spy.requests and book.used == 0
    assert result["external_model_calls"] == 0


def test_public_team_direction_stays_abstain_even_when_critique_resolved():
    fixture = demo_ledger()
    public = reseal(fixture, [replace(e.envelope, origin=Origin.PUBLIC,
                     limitations=tuple(x for x in e.envelope.limitations if x != "fixture_not_market_data"))
                     for e in fixture.entries], Origin.PUBLIC)
    def adjust(req, reply):
        if req.stage == Stage.CRITIQUE:
            return mutate_json(reply, lambda o: o.update(unresolved=False))
        if req.stage == Stage.DECISION:
            return mutate_json(reply, lambda o: o.update(stance="long", unresolved=False))
        return reply
    spy = MeteredSpy(adjust)
    result = run_agents(public, mode="team", adapter=spy, policy=external_policy(), budget=Budget(Decimal(1)))
    assert result["decision_status"] == "research_only" and len(spy.requests) == 4
    assert result["shadow_stance"] == result["stages"][-1]["output"]["stance"] == "abstain"
    assert result["risk_increase_authorized"] is False


@pytest.mark.parametrize("mode", ["single", "team"])
def test_agent_demo_closed_stdout_pipe(mode):
    root = Path(__file__).resolve().parents[1]
    with subprocess.Popen([sys.executable, "-m", "crypto_advisor", "--agent-demo", mode],
                          cwd=root / "scripts", stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
        proc.stdout.close()
        err = proc.stderr.read()
        assert proc.wait(timeout=20) == 2
    assert b"Advisor stopped:" in err and b"Traceback" not in err and b"Exception ignored" not in err


@pytest.mark.parametrize("error", [ValueError("SENSITIVE_FIXTURE"), OSError("SENSITIVE_FIXTURE")])
def test_agent_cli_error_redacted(error):
    from crypto_advisor.cli import main
    with patch("crypto_advisor.agents.run_agents", side_effect=error), \
         redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
        assert main(["--agent-demo", "team"]) == 2
    assert not out.getvalue() and "Advisor stopped:" in err.getvalue() and "SENSITIVE_FIXTURE" not in err.getvalue()


@pytest.mark.parametrize("argv", [["--agent-demo", "invalid"], ["--agent-demo", "team", "--demo"],
                                 ["--agent-demo", "single", "--research-demo"],
                                 ["--agent-demo", "team", "--market"]])
def test_agent_cli_invalid_or_exclusive_modes(argv):
    from crypto_advisor.cli import main
    with patch("crypto_advisor.agents.run_agents") as runner, redirect_stderr(io.StringIO()):
        with pytest.raises(SystemExit) as exc:
            main(argv)
    assert exc.value.code == 2 and not runner.called
