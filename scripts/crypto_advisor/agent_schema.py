"""V2.2b closed JSON contracts. No free-text, tools, private inputs or action payloads."""
from __future__ import annotations

import json
from enum import StrEnum

from .contracts import Market
from .evidence import Claim, EvidenceLedger

SCHEMA_VERSION = "2.2b.1"
MAX_REPLY_BYTES = 32768
MAX_CLAIMS = 32


class Stage(StrEnum):
    SINGLE = "single"
    RESEARCH = "research"
    BLIND = "blind_challenge"
    CRITIQUE = "critique"
    DECISION = "decision"


THESIS = ("trend_continuation", "trend_reversal", "range_bound", "insufficient")
CHALLENGE = ("data_gap", "price_conflict", "indicator_disagreement", "funding_risk",
             "costs_unverified", "alternative_regime", "none_identified")
STANCE = ("long", "flat", "short", "abstain")
SCENARIO = ("trend_continuation", "trend_reversal", "range_bound", "insufficient")
CONDITION = ("confirmed_candle_change", "funding_change", "price_conflict", "refresh_data")
CLAIM_KEYS = ("evidence_id", "field", "value", "unit", "as_of_utc", "instrument", "market_type")


def _enum(values):
    return {"type": "string", "enum": list(values)}


def _object(properties):
    return {"type": "object", "properties": properties, "required": list(properties),
            "additionalProperties": False}


def _array(item, minimum=1, maximum=MAX_CLAIMS):
    return {"type": "array", "items": item, "minItems": minimum, "maxItems": maximum}


def response_schema(stage: Stage) -> dict:
    if type(stage) is not Stage:
        raise ValueError("Invalid stage")
    claim = _object({k: {"type": "string", "maxLength": 128} for k in CLAIM_KEYS})
    ref = {"type": "integer", "enum": list(range(MAX_CLAIMS))}
    props = {"stage": _enum((stage.value,)), "claims": _array(claim),
             "support_claim_indexes": _array(ref), "contrary_claim_indexes": _array(ref, minimum=0),
             "thesis": _enum(THESIS), "challenge": _enum(CHALLENGE)}
    if stage == Stage.CRITIQUE:
        props["unresolved"] = {"type": "boolean"}
    if stage in (Stage.SINGLE, Stage.DECISION):
        props.update({"stance": _enum(STANCE),
                      "scenarios": _object({k: _enum(SCENARIO) for k in ("bull", "base", "bear")}),
                      "horizon_hours": {"type": "integer", "enum": [1, 4, 24]},
                      "invalidation": _enum(CONDITION),
                      "confidence": _enum(("low", "uncertain")),
                      "unresolved": {"type": "boolean"}})
    return _object(props)


def _validate(value, schema):
    """Validate every keyword emitted by response_schema; no coercion."""
    kind = schema["type"]
    if kind == "object":
        if type(value) is not dict or set(value) != set(schema["required"]):
            raise ValueError("Invalid object")
        for key, rule in schema["properties"].items():
            _validate(value[key], rule)
    elif kind == "array":
        if type(value) is not list or not schema["minItems"] <= len(value) <= schema["maxItems"]:
            raise ValueError("Invalid array")
        for item in value:
            _validate(item, schema["items"])
    elif kind == "string":
        if type(value) is not str or not value or len(value) > schema.get("maxLength", 128):
            raise ValueError("Invalid string")
    elif kind == "integer":
        if type(value) is not int:
            raise ValueError("Invalid integer")
    elif kind == "boolean":
        if type(value) is not bool:
            raise ValueError("Invalid boolean")
    else:
        raise ValueError("Unknown schema type")
    if "enum" in schema and value not in schema["enum"]:
        raise ValueError("Invalid enum")


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate key")
        result[key] = value
    return result


def _reject_constant(_):
    raise ValueError("Invalid constant")


def validated_response(raw: str, stage: Stage, ledger: EvidenceLedger) -> tuple[dict, tuple[Claim, ...]]:
    if type(raw) is not str or len(raw) > MAX_REPLY_BYTES or len(raw.encode("utf-8")) > MAX_REPLY_BYTES:
        raise ValueError("Invalid response size")
    obj = json.loads(raw, object_pairs_hook=_unique, parse_constant=_reject_constant)
    _validate(obj, response_schema(stage))
    claims = tuple(Claim(**{**c, "market_type": Market(c["market_type"])}) for c in obj["claims"])
    if len(set(claims)) != len(claims) or not all(ledger.verify_claim(c) for c in claims):
        raise ValueError("Invalid claim")
    support = obj["support_claim_indexes"]
    contrary = obj["contrary_claim_indexes"]
    refs = support + contrary
    if len(set(refs)) != len(refs) or any(i >= len(claims) for i in refs):
        raise ValueError("Invalid hypothesis reference")
    return obj, claims
