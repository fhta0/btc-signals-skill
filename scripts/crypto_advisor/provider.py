"""Explicitly opt-in OpenAI Responses adapter. No credentials from environment.

Only a reserved, bound request may cross the fixed HTTPS endpoint. This is a
trusted local Python interface, not a general-purpose HTTP or model tool.
"""
from __future__ import annotations

import asyncio
import json
import re
import time
from threading import Lock
from math import isfinite

from .agents import (CircuitOpenError, RunPolicy, StageReply, StageRequest, INSTRUCTIONS,
                     MAX_REQUEST_BYTES, PROMPT_VERSION, _coverage, _claims_for_gate)
from .agent_schema import Stage, response_schema, validated_response, MAX_REPLY_BYTES
from .contracts import Kind, Market, Origin, Status, ToolEnvelope, canonical
from .evidence import EvidenceLedger, publication_gate
from .provider_budget import PersistentBudget, request_fingerprint

_MAX_PROVIDER_BYTES = 262144
_ENDPOINT = "https://api.openai.com"


class CircuitBreaker:
    """Process-local consecutive failures, cooldown, one in-flight call/probe."""
    def __init__(self, *, failures=3, cooldown_seconds=3600, clock=time.monotonic):
        if (type(failures) is not int or not 1 <= failures <= 10 or
                type(cooldown_seconds) is not int or not 1 <= cooldown_seconds <= 86400 or not callable(clock)):
            raise ValueError("Invalid breaker configuration")
        self._threshold, self._cooldown, self._clock = failures, cooldown_seconds, clock
        self._failures, self._until, self._busy = 0, None, False
        self._lock = Lock()

    def available(self):
        with self._lock:
            return not self._busy and (self._until is None or self._clock() >= self._until)

    def enter(self):
        with self._lock:
            if self._busy or (self._until is not None and self._clock() < self._until):
                raise CircuitOpenError("Provider circuit open")
            self._busy = True

    def abort(self):
        """Release a local preflight without changing provider health/cooldown."""
        with self._lock:
            self._busy = False

    def finish(self, success):
        with self._lock:
            if success:
                self._failures, self._until = 0, None
            else:
                self._failures += 1
                if self._failures >= self._threshold:
                    self._until = self._clock() + self._cooldown
            self._busy = False


class _CallDeadline:
    """One monotonic deadline, shared by caller and worker; cancel queued I/O.

    The transport cutoff includes preflight work and leaves 10% for cleanup.
    No lock is held over blocking work or network I/O.
    """
    def __init__(self, seconds, *, absolute=None, started=None):
        started = time.monotonic() if started is None else started
        self._deadline = min(started + seconds, absolute) if absolute is not None else started + seconds
        self._transport_deadline = started + (self._deadline - started) * 0.9
        self._lock = Lock()
        self._cancelled = False
        self._task = None
        self._attempted = False

    def _left(self, transport=True):
        end = self._transport_deadline if transport else self._deadline
        return 0 if self._cancelled else end - time.monotonic()

    def remaining(self, *, transport=True):
        with self._lock:
            left = self._left(transport)
            if left <= 0:
                raise TimeoutError("Provider timeout")
            return left

    def bind(self):
        with self._lock:
            if self._left() <= 0:
                raise TimeoutError("Provider timeout")
            self._task = (asyncio.get_running_loop(), asyncio.current_task())

    def unbind(self):
        with self._lock:
            self._task = None

    def cancel(self):
        with self._lock:
            self._cancelled = True
            task = self._task
        if task is not None:
            loop, active = task
            try:
                loop.call_soon_threadsafe(active.cancel)
            except RuntimeError:  # worker loop already closed
                pass

    def admit(self):
        """Recheck the cutoff at every transport admission, including generation."""
        with self._lock:
            if self._left() <= 0:
                raise TimeoutError("Provider timeout")
            self._attempted = True

    def finish(self, breaker, success):
        # Linearize breaker outcome against cancellation. A late response
        # cannot turn a failed/expired half-open probe into a success.
        with self._lock:
            on_time = self._left() > 0
            if self._attempted:
                breaker.finish(success and on_time)
            else:
                breaker.abort()
            return on_time


def _provider_schema(stage):
    """Conservative strict subset; full original validation remains local."""
    def project(rule):
        result = {k: v for k, v in rule.items()
                  if k in ("type", "enum", "required", "additionalProperties")}
        if "properties" in rule:
            result["properties"] = {name: project(child) for name, child in rule["properties"].items()}
        if "items" in rule:
            result["items"] = project(rule["items"])
        return result
    return project(response_schema(stage))


def _unique(items):
    result = {}
    for k, v in items:
        if k in result:
            raise ValueError("Duplicate provider key")
        result[k] = v
    return result


def _reject_constant(_):
    raise ValueError("Invalid JSON constant")


def _decode(raw):
    obj = json.loads(raw, object_pairs_hook=_unique, parse_constant=_reject_constant)
    if type(obj) is not dict:
        raise ValueError("Invalid provider response")
    return obj


def _validate_projection(request):
    """Reconstruct the sealed allowlisted public view, even at the transport boundary."""
    if (request.prompt_version != PROMPT_VERSION or type(request.payload_json) is not str
            or len(request.payload_json) + len(request.schema_json) > MAX_REQUEST_BYTES):
        raise ValueError("Invalid projection")
    view = _decode(request.payload_json)
    if set(view) != {"run_id", "cutoff_utc", "origin", "evidence", "prior", "risk_state",
                     "allowed_tools", "instructions"}:
        raise ValueError("Invalid projection fields")
    if view["risk_state"] != "unknown_account" or view["allowed_tools"] != [] or (
            view["instructions"] != INSTRUCTIONS[request.stage] + " Use only sealed evidence. No orders or private data."):
        raise ValueError("Invalid projection policy")
    if type(view["evidence"]) is not list or len(view["evidence"]) > 64:
        raise ValueError("Invalid evidence")
    items = []
    for e in view["evidence"]:
        items.append(ToolEnvelope(Kind(e["kind"]), e["instrument"], Market(e["market_type"]),
                     Origin(e["origin"]), Status(e["status"]), e["as_of_utc"], e["cutoff_utc"],
                     tuple(sorted(e["payload"].items())), tuple(e["limitations"])))
    ledger = EvidenceLedger.seal(view["run_id"], view["cutoff_utc"], Origin(view["origin"]), items)
    if (canonical(ledger.public_view()) != canonical(view["evidence"]) or view["cutoff_utc"] != ledger.cutoff_utc
            or not _coverage(ledger) or publication_gate(ledger, _claims_for_gate(ledger)) != "research_only"):
        raise ValueError("Invalid evidence projection")
    required = {Stage.CRITIQUE: (Stage.RESEARCH, Stage.BLIND),
                Stage.DECISION: (Stage.RESEARCH, Stage.BLIND, Stage.CRITIQUE)}.get(request.stage, ())
    if type(view["prior"]) is not dict or set(view["prior"]) != {s.value for s in required}:
        raise ValueError("Invalid prior-stage projection")
    for stage in required:
        validated_response(canonical(view["prior"][stage.value]), stage, ledger)


class OpenAIResponsesAdapter:
    external = True

    def __init__(self, *, model: str, policy: RunPolicy, budget: PersistentBudget,
                 api_key: str | None = None, enabled: bool = False, transport=None,
                 breaker: CircuitBreaker | None = None):
        if (type(model) is not str or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", model)
                or ".." in model or ".-" in model or "-." in model
                or type(enabled) is not bool or type(policy) is not RunPolicy
                or type(budget) is not PersistentBudget or
                (breaker is not None and type(breaker) is not CircuitBreaker)):
            raise ValueError("Invalid provider configuration")
        # A snapshot rather than a rolling alias is required (actual availability
        # and pricing must be confirmed by the deploying owner).
        if not re.search(r"-\d{4}-\d{2}-\d{2}$", model):
            raise ValueError("Pinned dated model snapshot required")
        if enabled and (not policy.allow_external or type(api_key) is not str
                        or not re.fullmatch(r"[!-~]{1,512}", api_key)):
            raise ValueError("Explicit external policy and key required")
        self._model_version = model
        self._policy, self._budget, self._key = policy, budget, api_key
        self._enabled, self._transport = enabled, transport
        self._breaker = breaker if breaker is not None else CircuitBreaker()

    @property
    def model_version(self):
        return self._model_version

    def authorized(self, policy, budget):
        return self._enabled and policy == self._policy and budget is self._budget and policy.allow_external

    def available(self):
        return self._enabled and self._breaker.available()

    def invoke(self, request: StageRequest):
        return self._invoke_with_deadline(request, None)

    def _invoke_with_deadline(self, request, control):
        started = time.monotonic()
        if not self._enabled or not self._policy.allow_external:
            raise ValueError("External provider disabled")
        if (type(request) is not StageRequest or request.max_input_tokens != self._policy.max_input_tokens
                or request.max_output_tokens != self._policy.max_output_tokens
                or type(request.timeout_seconds) not in (int, float) or not isfinite(request.timeout_seconds)
                or not 0 < request.timeout_seconds <= self._policy.stage_seconds
                or (request.deadline_monotonic is not None and (
                    type(request.deadline_monotonic) not in (int, float) or not isfinite(request.deadline_monotonic)))
                or request.schema_json != canonical(response_schema(request.stage))):
            raise ValueError("Invalid provider request")
        if control is None:
            control = _CallDeadline(request.timeout_seconds, absolute=request.deadline_monotonic, started=started)
        entered = ok = False
        try:
            control.remaining()
            _validate_projection(request)
            control.remaining()
            self._breaker.enter()
            entered = True
            control.remaining()
            self._budget.claim(request.reservation_id,
                               self._policy.cost(request.max_input_tokens, request.max_output_tokens),
                               request_fingerprint(request, self.model_version))
            control.remaining()
            reply = asyncio.run(self._request(request, control))
            control.remaining()
            ok = True
        except (TimeoutError, asyncio.CancelledError):
            raise TimeoutError("Provider timeout") from None
        except CircuitOpenError:
            raise
        except Exception:
            raise ValueError("Provider call failed") from None
        finally:
            if entered:
                on_time = control.finish(self._breaker, ok)
        if not on_time:
            raise TimeoutError("Provider timeout")
        return reply

    async def _request(self, request, control):
        import httpx  # lazy; includes cold import in the shared cutoff
        control.remaining()
        common = {"model": self.model_version, "input": request.payload_json,
                  "instructions": "Use only the supplied sealed research data and exact schema. No tools or orders.",
                  "text": {"format": {"type": "json_schema", "name": "research_stage",
                                      "strict": True, "schema": _provider_schema(request.stage)}}}

        class GuardedTransport(httpx.AsyncBaseTransport):
            def __init__(self, inner):
                self.inner = inner

            async def handle_async_request(self, outgoing):
                control.admit()
                return await self.inner.handle_async_request(outgoing)

            async def __aenter__(self):
                await self.inner.__aenter__()
                return self

            async def __aexit__(self, *args):
                await self.inner.__aexit__(*args)

            async def aclose(self):
                await self.inner.aclose()

        async def post(client, path, body):
            control.remaining()
            async with client.stream("POST", path, json=body) as response:
                response.raise_for_status()
                if response.headers.get("Content-Encoding", "identity").lower().strip() != "identity":
                    raise ValueError("Unexpected encoding")
                data = bytearray()
                async for chunk in response.aiter_bytes(chunk_size=8192):
                    data.extend(chunk)
                    if len(data) > _MAX_PROVIDER_BYTES:
                        raise ValueError("Provider response too large")
                return _decode(data)
        control.bind()
        try:
            left = control.remaining()
            async with asyncio.timeout(left):
                inner = self._transport if self._transport is not None else httpx.AsyncHTTPTransport(
                    trust_env=False, retries=0)
                async with httpx.AsyncClient(base_url=_ENDPOINT, transport=GuardedTransport(inner), trust_env=False,
                        follow_redirects=False, timeout=httpx.Timeout(left),
                        headers={"Authorization": "Bearer " + self._key, "Accept-Encoding": "identity"}) as client:
                    count = await post(client, "/v1/responses/input_tokens", common)
                    control.remaining()
                    tokens = count.get("input_tokens")
                    if count.get("object") != "response.input_tokens" or type(tokens) is not int or not 0 < tokens <= request.max_input_tokens:
                        raise ValueError("Input token cap exceeded or unknown")
                    result = await post(client, "/v1/responses", {**common, "store": False,
                                        "max_output_tokens": request.max_output_tokens, "truncation": "disabled",
                                        "tools": [], "tool_choice": "none"})
            control.remaining()
            return self._parse(result, request)
        except (TimeoutError, httpx.TimeoutException, asyncio.CancelledError):
            raise TimeoutError("Provider timeout") from None
        except (httpx.HTTPError, ValueError, TypeError, KeyError, RecursionError, UnicodeError):
            raise ValueError("Provider call failed") from None
        finally:
            control.unbind()

    def _parse(self, result, request):
        if (result.get("object") != "response" or result.get("status") != "completed"
                or result.get("model") != self.model_version or result.get("error") is not None
                or result.get("incomplete_details") is not None):
            raise ValueError("Incomplete provider result")
        usage = result.get("usage")
        if type(usage) is not dict:
            raise ValueError("Missing usage")
        it, ot = usage.get("input_tokens"), usage.get("output_tokens")
        if (type(it) is not int or type(ot) is not int or not 0 < it <= request.max_input_tokens
                or not 0 < ot <= request.max_output_tokens):
            raise ValueError("Usage exceeds caps")
        output = result.get("output")
        if type(output) is not list:
            raise ValueError("Invalid output")
        text = []
        for item in output:
            if type(item) is not dict:
                raise ValueError("Invalid output item")
            if item.get("type") == "reasoning":
                continue  # never store, print or forward provider reasoning
            if item.get("type") != "message" or item.get("role") != "assistant" or item.get("status") != "completed":
                raise ValueError("Unexpected output item")
            parts = item.get("content")
            if type(parts) is not list:
                raise ValueError("Invalid content")
            for part in parts:
                if type(part) is not dict or part.get("type") != "output_text" or type(part.get("text")) is not str:
                    raise ValueError("Refusal or unsupported content")
                text.append(part["text"])
        if len(text) != 1 or not text[0] or len(text[0].encode("utf-8")) > MAX_REPLY_BYTES:
            raise ValueError("Invalid output text")
        return StageReply(text[0], it, ot)
