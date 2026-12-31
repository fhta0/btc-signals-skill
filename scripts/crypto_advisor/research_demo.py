"""Deterministic, labeled synthetic end-to-end demonstration (no external IO)."""
from datetime import datetime, timezone

from .contracts import Kind, Market, Origin
from .evidence import EvidenceLedger
from .market_tools import get_derivatives_context, get_market_snapshot
from .model_adapter import ModelPolicy


def demo_ledger() -> EvidenceLedger:
    cutoff = datetime(2026, 1, 1, 12, 1, tzinfo=timezone.utc)
    inst = "BTC-USDT-SWAP"
    close = "2026-01-01T12:00:00+00:00"
    frame = {"candle_confirmed": True, "timestamp": close, "bar_end_utc": close,
             "indicators": {"current_price": 100, "rsi": 50, "macd": {"histogram": 0}}}
    legacy = {"instrument": inst, "market_type": "SWAP", "as_of_utc": close,
              "source": "OKX public confirmed candles", "complete": True, "errors": {},
              "frames": {key: frame for key in ("15m", "1h", "4h")}}
    ts = str(int(datetime(2026, 1, 1, 12, tzinfo=timezone.utc).timestamp() * 1000))
    funding = {"instId": inst, "ts": ts, "fundingRate": "0.0001",
               "fundingTime": str(int(ts) + 4 * 3600000),
               "nextFundingTime": str(int(ts) + 8 * 3600000)}
    oi = {"instId": inst, "instType": "SWAP", "ts": ts, "oi": "1000", "oiCcy": "10", "oiUsd": "1000"}
    ticker = {"instId": inst, "instType": "SWAP", "ts": ts, "last": "100", "vol24h": "100", "volCcy24h": "1"}
    responses = {key: {"code": "0", "data": [row]} for key, row in
                 ((Kind.FUNDING, funding), (Kind.OPEN_INTEREST, oi), (Kind.TICKER, ticker))}
    items = get_market_snapshot(legacy, inst, Market.SWAP, cutoff) + get_derivatives_context(
        responses, inst, Market.SWAP, cutoff)
    return EvidenceLedger.seal("synthetic-demo", cutoff, Origin.FIXTURE, items)


def demo_report() -> dict:
    ledger = demo_ledger()
    result = ModelPolicy().run_fixture(ledger)
    return {"mode": "synthetic_v2_2a", "decision_status": result.decision_status,
            "risk_increase_authorized": False, "external_model_calls": 0, "model_cost_usd": "0",
            "model_version": result.model_version, "run_id": ledger.run_id, "cutoff_utc": ledger.cutoff_utc,
            "evidence": list(ledger.public_view()),
            "claims": [{"evidence_id": c.evidence_id, "field": c.field, "value": c.value,
                        "unit": c.unit, "as_of_utc": c.as_of_utc, "instrument": c.instrument,
                        "market_type": c.market_type.value} for c in result.claims]}
