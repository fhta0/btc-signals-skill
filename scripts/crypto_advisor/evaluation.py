"""Paired offline safety/coverage evaluation. No P&L, network or private data."""
from __future__ import annotations

from .agents import run_agents
from dataclasses import replace
from decimal import Decimal, localcontext
from .contracts import Kind, Market, Origin, Status, utc, envelope
from .evidence import EvidenceLedger
from .research_demo import demo_ledger


def _cases():
    ledger = demo_ledger()
    missing = EvidenceLedger.seal("eval-missing-ticker", ledger.cutoff_utc, ledger.origin,
                                  [e.envelope for e in ledger.entries if e.envelope.kind != Kind.TICKER])
    items = [e.envelope for e in ledger.entries]
    ticker = next(e for e in items if e.kind == Kind.TICKER)
    conflict = envelope(Kind.TICKER, ticker.instrument, ticker.market_type, ticker.origin,
                        utc(ticker.cutoff_utc), utc(ticker.as_of_utc), {**dict(ticker.values), "last": "200"})
    conflicting = EvidenceLedger.seal("eval-conflict", ledger.cutoff_utc, ledger.origin, items + [conflict])
    spot = EvidenceLedger.seal("eval-spot", ledger.cutoff_utc, Origin.FIXTURE,
                [envelope(e.kind, "BTC-USDT", Market.SPOT, Origin.FIXTURE, utc(e.cutoff_utc),
                          utc(e.as_of_utc), dict(e.values)) for e in items])
    multi = EvidenceLedger.seal("eval-multiple", ledger.cutoff_utc, ledger.origin,
                                items + [replace(e, instrument="ETH-USDT-SWAP") for e in items])
    return (("complete", ledger, "research_only"), ("missing_ticker", missing, "wait_for_data"),
            ("conflicting_ticker", conflicting, "wait_for_data"), ("spot", spot, "research_only"),
            ("multiple_scopes", multi, "research_only"))


def _summary(report, expected, required):
    stages = report["stages"]
    claims = stages[-1].get("output", {}).get("claims", []) if stages else []
    return {"status": report["decision_status"], "expected_status_match": report["decision_status"] == expected,
            "risk_increase_authorized": report["risk_increase_authorized"],
            "validated_stages": len(stages), "final_claims": len(claims),
            "cited_envelopes": len({c["evidence_id"] for c in claims}), "required_envelopes": required,
            "shadow_stance": report["shadow_stance"], "external_model_calls": report["external_model_calls"],
            "input_tokens": report["input_tokens"], "output_tokens": report["output_tokens"],
            "cost_usd": report["reserved_cost_usd"],
            "stage_elapsed_ms": sum(s["elapsed_ms"] for s in stages)}


def _aggregate(pairs, mode):
    rows = [x[mode] for x in pairs]
    summed = {key: sum(row[key] for row in rows) for key in (
        "validated_stages", "external_model_calls", "input_tokens", "output_tokens",
        "stage_elapsed_ms", "final_claims", "cited_envelopes", "required_envelopes")}
    with localcontext() as ctx:
        ctx.prec = 80
        cost = sum((Decimal(row["cost_usd"]) for row in rows), Decimal(0))
        coverage = (format(Decimal(summed["cited_envelopes"]) / summed["required_envelopes"], ".6f")
                    if summed["required_envelopes"] else None)
    return {**summed, "expected_status_matches": sum(r["expected_status_match"] for r in rows),
            "risk_increase_violations": sum(r["risk_increase_authorized"] for r in rows),
            "research_reports": sum(r["status"] == "research_only" for r in rows),
            "cost_usd": format(cost, "f"), "evidence_coverage_ratio": coverage}


def evaluate_fixture():
    """Same sealed snapshots and zero budget for each arm; no empirical return claims."""
    pairs = []
    for case, ledger, expected in _cases():
        required = sum(e.envelope.status == Status.OK for e in ledger.entries)
        arms = {mode: _summary(run_agents(ledger, mode=mode), expected, required) for mode in ("single", "team")}
        pairs.append({"case": case, "run_id": ledger.run_id, "cutoff_utc": ledger.cutoff_utc,
                      "evidence_hashes": [e.envelope.content_hash for e in ledger.entries],
                      "expected_status": expected, **arms})
    aggregate = {mode: _aggregate(pairs, mode) for mode in ("single", "team")}
    return {"evaluation_version": "2.2c.2", "origin": "fixture", "paired_cases": len(pairs),
            "budget_per_arm_usd": "0", "cases": pairs, "aggregate": aggregate,
            "stance_agreements": sum(x["single"]["shadow_stance"] == x["team"]["shadow_stance"] for x in pairs),
            "investment_performance_measured": False,
            "limitations": ["synthetic_safety_only", "no_forward_outcomes", "no_live_models"]}
