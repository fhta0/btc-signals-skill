"""Bounded, provider-neutral V2.2b runner; only validated public/fixture data.
No account, arbitrary tools, external SDK, credential lookup, persistence or orders.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from decimal import Decimal, localcontext
from queue import Queue, Empty
from threading import Lock, Thread
import time
from typing import Protocol
import re

from .agent_schema import MAX_CLAIMS, Stage, SCHEMA_VERSION, response_schema, validated_response
from .contracts import Kind, Market, Origin, Status, canonical
from .evidence import EvidenceLedger, publication_gate

MAX_REQUEST_BYTES = 262144
MAX_TOKEN_CAP = 65536
PROMPT_VERSION = "2.2b.1"
PIPELINE = (Stage.RESEARCH, Stage.BLIND, Stage.CRITIQUE, Stage.DECISION)
INSTRUCTIONS = {
    Stage.RESEARCH: "Propose a testable market regime hypothesis and cite observed evidence. Identify a counterargument.",
    Stage.BLIND: "Independently challenge market hypotheses using only current evidence; no research conclusion is available.",
    Stage.CRITIQUE: "Compare the independent research and blind challenge; mark unresolved conflicts or missing evidence.",
    Stage.DECISION: "Compare bull/base/bear regimes and a simulation-only stance; abstain if unresolved. Unknown account prohibits risk increase.",
    Stage.SINGLE: "Independent baseline: propose a regime, review counterarguments and scenarios, abstain if unresolved.",
}


@dataclass(frozen=True, slots=True)
class StageRequest:
    stage: Stage
    payload_json: str
    schema_json: str
    prompt_version: str
    timeout_seconds: float
    max_input_tokens: int
    max_output_tokens: int
    reservation_id: str | None = None
    deadline_monotonic: float | None = None


@dataclass(frozen=True, slots=True)
class StageReply:
    content: str
    input_tokens: int
    output_tokens: int


class CircuitOpenError(ValueError):
    """Provider circuit has rejected this call."""


class AgentAdapter(Protocol):
    model_version: str
    external: bool

    def invoke(self, request: StageRequest) -> StageReply: ...


def _money(value):
    return type(value) is Decimal and value.is_finite() and Decimal(0) <= value <= Decimal("1000000") and (
        value.is_zero() or value.as_tuple().exponent >= -18)


@dataclass(frozen=True, slots=True)
class RunPolicy:
    """Explicit configuration only; zero budget defaults and no private-summary option."""
    allow_external: bool = False
    budget_usd: Decimal = Decimal(0)
    input_price_per_million: Decimal | None = None
    output_price_per_million: Decimal | None = None
    max_input_tokens: int = 16384
    max_output_tokens: int = 4096
    stage_seconds: int = 30
    run_seconds: int = 120

    def __post_init__(self):
        if (type(self.allow_external) is not bool or not _money(self.budget_usd)
                or any(type(v) is not int or not 1 <= v <= cap for v, cap in (
                    (self.max_input_tokens, MAX_TOKEN_CAP), (self.max_output_tokens, MAX_TOKEN_CAP),
                    (self.stage_seconds, 30), (self.run_seconds, 120)))):
            raise ValueError("Invalid run policy")
        if self.allow_external:
            if (self.budget_usd <= 0 or not _money(self.input_price_per_million)
                    or not _money(self.output_price_per_million)
                    or (self.input_price_per_million == 0 and self.output_price_per_million == 0)):
                raise ValueError("Explicit positive budget and at least one positive known price required")
        elif self.budget_usd != 0 or self.input_price_per_million is not None or self.output_price_per_million is not None:
            raise ValueError("External policy disabled")

    def cost(self, input_tokens, output_tokens):
        with localcontext() as ctx:
            ctx.prec = 60
            return (input_tokens * self.input_price_per_million +
                    output_tokens * self.output_price_per_million) / Decimal(1000000)


class Budget:
    """Shared in-process hard ceiling. Unknown/failed usage retains full reservation.

    A private persistent daily/monthly budget is a later deployment prerequisite.
    Only trusted adapters that honor the request caps are eligible.
    """
    def __init__(self, limit: Decimal = Decimal(0)):
        if not _money(limit):
            raise ValueError("Invalid budget")
        self._limit = limit
        self._used = Decimal(0)
        self._lock = Lock()

    @property
    def limit(self):
        return self._limit

    @property
    def used(self):
        with self._lock:
            return self._used

    def _reserve(self, amount):
        if type(amount) is not Decimal or not amount.is_finite() or amount <= 0:
            raise ValueError("Invalid reservation")
        with self._lock, localcontext() as ctx:
            ctx.prec = 60
            if self._used + amount > self._limit:
                return False
            self._used += amount
            return True

    def _settle(self, reserved, actual):
        if not Decimal(0) <= actual <= reserved:
            raise ValueError("Invalid settlement")
        with self._lock, localcontext() as ctx:
            ctx.prec = 60
            self._used -= reserved - actual


class FixtureAdapter:
    """Deterministic local mock using evidence only, not a real LLM."""
    model_version = "fixture-agent-v1"
    external = False

    def invoke(self, request):
        import json
        view = json.loads(request.payload_json)
        claims = []
        for e in view["evidence"]:
            if e["status"] == "ok":
                for field, value in e["payload"].items():
                    if value is not None:
                        claims.append(dict(evidence_id=e["evidence_id"], field=field, value=value,
                                           unit=e["units"][field], as_of_utc=e["as_of_utc"],
                                           instrument=e["instrument"], market_type=e["market_type"]))
                        break
        result = {"stage": request.stage.value, "claims": claims[:MAX_CLAIMS],
                  "thesis": "range_bound", "challenge": "costs_unverified",
                  "support_claim_indexes": [0], "contrary_claim_indexes": []}
        if request.stage == Stage.BLIND:
            result.update(thesis="trend_reversal", challenge="alternative_regime", contrary_claim_indexes=[1])
        if request.stage == Stage.CRITIQUE:
            result.update(unresolved=True)
        if request.stage in (Stage.DECISION, Stage.SINGLE):
            result.update(stance="abstain", scenarios={"bull": "trend_continuation", "base": "range_bound",
                          "bear": "trend_reversal"}, horizon_hours=4, invalidation="refresh_data",
                          confidence="uncertain", unresolved=True)
        return StageReply(canonical(result), 0, 0)


def _bounded_call(adapter, request):
    """Bound caller wait; never retry or continue after timeout.

    Trusted adapters must also enforce transport cancellation/deadlines. A daemon
    worker cannot forcibly terminate arbitrary Python; timeout retains reservation.
    """
    q = Queue(maxsize=1)
    control = None
    if getattr(adapter, "external", False):
        from .provider import OpenAIResponsesAdapter, _CallDeadline
        if isinstance(adapter, OpenAIResponsesAdapter):
            # Start the clock before worker scheduling, not inside the HTTP call.
            control = _CallDeadline(request.timeout_seconds, absolute=request.deadline_monotonic)

    def invoke():
        try:
            q.put(("ok", adapter._invoke_with_deadline(request, control) if control is not None
                   else adapter.invoke(request)))
        except TimeoutError:
            q.put(("timeout", None))
        except CircuitOpenError:
            q.put(("circuit", None))
        except BaseException:
            q.put(("error", None))

    worker = Thread(target=invoke, daemon=True)
    worker.start()
    try:
        status, reply = q.get(timeout=control.remaining(transport=False) if control is not None
                              else request.timeout_seconds)
        if control is not None:
            control.remaining(transport=False)
    except (Empty, TimeoutError):
        if control is not None:
            control.cancel()
        raise TimeoutError("Stage timeout") from None
    if status == "timeout":
        raise TimeoutError("Stage timeout") from None
    if status == "circuit":
        raise CircuitOpenError("Provider circuit open") from None
    if status != "ok":
        raise ValueError("Adapter failed") from None
    return reply


def _coverage(ledger):
    # Missing whole envelopes cannot bypass the V2.2a per-entry quality gate.
    scopes = {}
    for e in ledger.entries:
        item = e.envelope
        scopes.setdefault((item.instrument, item.market_type), set()).add(item.kind)
    # The final schema requires a claim for every usable envelope. Refuse an
    # impossible run before any adapter call, even though the ledger accepts 64.
    return (bool(scopes) and len(scopes) <= 4 and all(kinds == set(Kind) for kinds in scopes.values())
            and sum(e.envelope.status == Status.OK for e in ledger.entries) <= MAX_CLAIMS)


def _claims_for_gate(ledger):
    from .evidence import Claim
    return tuple(Claim(e.evidence_id, k, v, e.envelope.to_dict()["units"][k],
                       e.envelope.as_of_utc, e.envelope.instrument, e.envelope.market_type)
                 for e in ledger.entries if e.envelope.status == Status.OK
                 for k, v in e.envelope.values if v is not None)


def run_agents(ledger: EvidenceLedger, *, mode="team", adapter: AgentAdapter | None = None,
               policy: RunPolicy | None = None, budget: Budget | None = None) -> dict:
    """Single baseline or fixed four stages. Return only validated, bounded summaries."""
    if type(mode) is not str or mode not in ("single", "team"):
        raise ValueError("Invalid research mode")
    if type(ledger) is not EvidenceLedger:
        raise ValueError("Expected sealed EvidenceLedger")
    adapter = FixtureAdapter() if adapter is None else adapter
    policy = RunPolicy() if policy is None else policy
    persistent = False
    if budget is not None and type(budget) is not Budget:
        from .provider_budget import PersistentBudget
        if type(budget) is not PersistentBudget:
            raise ValueError("Invalid budget")
        persistent = True
    if type(policy) is not RunPolicy:
        raise ValueError("Invalid policy")
    version = getattr(adapter, "model_version", None)
    external = getattr(adapter, "external", None)
    if (type(version) is not str or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,80}", version)
            or type(external) is not bool or not callable(getattr(adapter, "invoke", None))):
        raise ValueError("Invalid adapter identity or invoke method")
    # All report status/safety fields are authored by Python, never the model.
    report = {"schema_version": SCHEMA_VERSION, "prompt_version": PROMPT_VERSION,
              "run_id": None, "cutoff_utc": None, "origin": None,
              "mode": mode, "model_version": version, "decision_status": "wait_for_data",
              "risk_state": "unknown_account", "risk_increase_authorized": False,
              "shadow_stance": "abstain", "allowed_options": ["wait"],
              "stages": [], "reason": "data_gate",
              "external_model_calls": 0, "input_tokens": 0, "output_tokens": 0, "reserved_cost_usd": "0"}
    try:
        ledger.__post_init__()
        for e in ledger.entries:
            e.envelope.__post_init__()
        # Only validated metadata may enter the public report.
        report.update(run_id=ledger.run_id, cutoff_utc=ledger.cutoff_utc, origin=ledger.origin.value)
        if not _coverage(ledger) or publication_gate(ledger, _claims_for_gate(ledger)) != "research_only":
            return report
    except (ValueError, TypeError, AttributeError, KeyError, OverflowError):
        return report
    if (external and (not policy.allow_external or budget is None or budget.limit <= 0)
            or not external and ledger.origin != Origin.FIXTURE):
        report["reason"] = "adapter_not_authorized"
        return report
    if not external and policy.allow_external:
        report["reason"] = "adapter_not_authorized"
        return report
    real_provider = False
    if external:
        from .provider import OpenAIResponsesAdapter
        real_provider = isinstance(adapter, OpenAIResponsesAdapter)
        if real_provider and (not persistent or not adapter.authorized(policy, budget)):
            report["reason"] = "adapter_not_authorized"
            return report
    stages = (Stage.SINGLE,) if mode == "single" else PIPELINE
    outputs = {}
    start = time.monotonic()
    charged = Decimal(0)
    for stage in stages:
        remaining = policy.run_seconds - (time.monotonic() - start)
        if remaining <= 0:
            report["reason"] = "timeout"
            break
        # Blind challenge never receives research, even indirectly through a summary.
        previous = {s.value: outputs[s] for s in PIPELINE if s in outputs} if stage in (
            Stage.CRITIQUE, Stage.DECISION) else {}
        payload = canonical({"run_id": ledger.run_id, "cutoff_utc": ledger.cutoff_utc,
                             "origin": ledger.origin.value, "evidence": ledger.public_view(),
                             "prior": previous, "risk_state": "unknown_account",
                             "allowed_tools": [], "instructions": INSTRUCTIONS[stage] + " Use only sealed evidence. No orders or private data."})
        schema = canonical(response_schema(stage))
        if len(payload.encode("ascii")) + len(schema.encode("ascii")) > MAX_REQUEST_BYTES:
            report["reason"] = "request_limit"
            break
        # Serialization also consumes the total run deadline. Recompute before
        # reserving or invoking an adapter; no work starts after expiration.
        remaining = policy.run_seconds - (time.monotonic() - start)
        if remaining <= 0:
            report["reason"] = "timeout"
            break
        reservation, ticket = Decimal(0), None
        request = StageRequest(stage, payload, schema, PROMPT_VERSION, min(policy.stage_seconds, remaining),
                               policy.max_input_tokens, policy.max_output_tokens)
        if external:
            if real_provider and not adapter.available():
                report["reason"] = "circuit_open"
                break
            reservation = policy.cost(policy.max_input_tokens, policy.max_output_tokens)
            try:
                with localcontext() as ctx:
                    ctx.prec = 60
                    if charged + reservation > policy.budget_usd:
                        report["reason"] = "budget_limit"
                        break
                    if persistent:
                        from .provider_budget import request_fingerprint
                        ticket = budget._reserve(reservation, request_fingerprint(request, version))
                    else:
                        ticket = budget._reserve(reservation)
                    if not ticket:
                        report["reason"] = "budget_limit"
                        break
                    charged += reservation
            except ValueError:
                report["reason"] = "budget_unavailable"
                break
            remaining = policy.run_seconds - (time.monotonic() - start)
            if remaining <= 0:
                report["reason"] = "timeout"
                break  # durable reservation retained; no new call
            request = replace(request, timeout_seconds=min(policy.stage_seconds, remaining),
                              reservation_id=ticket if persistent else None)
            report["external_model_calls"] += 1
        before = time.monotonic()
        if real_provider:
            request = replace(request, deadline_monotonic=min(start + policy.run_seconds,
                                                               before + request.timeout_seconds))
        try:
            reply = _bounded_call(adapter, request)
            if time.monotonic() - before > request.timeout_seconds or time.monotonic() - start > policy.run_seconds:
                raise TimeoutError("Deadline exceeded")
            if (type(reply) is not StageReply or type(reply.content) is not str or type(reply.input_tokens) is not int or
                    type(reply.output_tokens) is not int or not 0 <= reply.input_tokens <= policy.max_input_tokens
                    or not 0 <= reply.output_tokens <= policy.max_output_tokens
                    or (external and (not reply.input_tokens or not reply.output_tokens))
                    or (not external and (reply.input_tokens or reply.output_tokens))):
                raise ValueError("Invalid usage")
            # Valid metering can settle even when schema is later rejected.
            if external:
                actual = policy.cost(reply.input_tokens, reply.output_tokens)
                if persistent:
                    budget._settle(ticket, reservation, actual)
                else:
                    budget._settle(reservation, actual)
                with localcontext() as ctx:
                    ctx.prec = 60
                    charged -= reservation - actual
            report["input_tokens"] += reply.input_tokens
            report["output_tokens"] += reply.output_tokens
            obj, claims = validated_response(reply.content, stage, ledger)
            if publication_gate(ledger, claims) != "research_only":
                raise ValueError("Final gate rejected")
            # Every supplied scope must be cited in the final stage.
            if stage in (Stage.SINGLE, Stage.DECISION):
                required = {e.evidence_id for e in ledger.entries if e.envelope.status == Status.OK}
                if not required <= {c.evidence_id for c in claims}:
                    raise ValueError("Incomplete coverage")
            if time.monotonic() - start > policy.run_seconds:
                raise TimeoutError("Deadline exceeded")
            outputs[stage] = obj
            report["stages"].append({"stage": stage.value, "status": "validated", "output": obj,
                                     "elapsed_ms": int((time.monotonic() - before) * 1000)})
        except CircuitOpenError:
            report["reason"] = "circuit_open"
            break
        except TimeoutError:
            report["reason"] = "timeout"
            break
        except (ValueError, TypeError, AttributeError, KeyError, RecursionError, UnicodeError):
            report["reason"] = "invalid_stage"
            break
    else:
        final = outputs[stages[-1]]
        report["decision_status"] = "research_only"
        report["allowed_options"] = ["wait", "market_research"]
        report["reason"] = "unknown_account"
        # Simulation-only discrete result; public observations never produce direction.
        if (ledger.origin == Origin.FIXTURE and not final["unresolved"]
                and not outputs.get(Stage.CRITIQUE, {}).get("unresolved", False)
                and len({(e.envelope.instrument, e.envelope.market_type) for e in ledger.entries}) == 1):
            stance = final["stance"]
            if stance == "short" and ledger.entries[0].envelope.market_type == Market.SPOT:
                stance = "flat"
            report["shadow_stance"] = stance
    # Publish only Python-permitted simulation stance; hide rejected direction
    # even in otherwise validated stage outputs.
    for item in report["stages"]:
        if "stance" in item.get("output", {}):
            item["output"]["stance"] = report["shadow_stance"]
    report["reserved_cost_usd"] = format(charged, "f")
    if report["decision_status"] != "research_only":
        # Do not publish a truncated model's partial directional content.
        report["stages"] = [{"stage": s["stage"], "status": s["status"],
                             "elapsed_ms": s["elapsed_ms"]} for s in report["stages"]]
    return report
