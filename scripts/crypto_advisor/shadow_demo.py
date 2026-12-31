"""Explicitly scripted synthetic historical replay; no inference or empirical returns."""
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from .contracts import Kind, Market, Origin, FRAME_SECONDS, envelope, utc, timestamp
from .evidence import EvidenceLedger
from .shadow import ShadowPlan, HOUR, ARMS
from .shadow_history import ShadowHistory


def fixture_snapshot(plan, cutoff, *, missing=False):
    """Fabricated numeric observations known at the synthetic cutoff only."""
    when = utc(cutoff)
    market = Market(plan.market)
    items = []
    for kind in Kind:
        if missing and kind == Kind.TICKER:
            continue
        if kind in FRAME_SECONDS:
            seconds = FRAME_SECONDS[kind]
            observed = when - timedelta(seconds=int(when.timestamp()) % seconds)
            values = {"close": "100", "rsi": "50", "macd_histogram": "0"}
        elif kind == Kind.FUNDING:
            observed = when
            values = {"funding_rate": "0.0001", "funding_interval_seconds": str((plan.funding_hours or 8)*3600)}
        elif kind == Kind.OPEN_INTEREST:
            observed = when
            values = {"oi_contracts": "1000", "oi_base": "10", "oi_usd": "1000", "oi_change_contracts": None}
        else:
            observed = when
            values = {"last": "100", "volume_24h": "100", "volume_currency_24h": "10000"}
        items.append(envelope(kind, plan.instrument, market, Origin.FIXTURE, when, observed, values))
    return EvidenceLedger.seal("fixture-"+when.strftime("%Y%m%d%H"), when, Origin.FIXTURE, items)


def shadow_demo():
    plan = ShadowPlan("BTC-USDT-SWAP", "SWAP", "2026-01-01T00:00:00Z", "2026-01-01T05:00:00Z",
                      "10", "5", 2)
    clock = [utc(plan.start_utc)]
    # Scripted, not real model/strategy outputs. Purpose: exercise simulator arithmetic.
    script = [("long", "long", "short"), ("abstain", "flat", "short"),
              ("short", "abstain", "long"), ("flat", "long", "abstain")]
    prices = [("100","105"), ("105","95"), ("95","90"), ("90","110"), ("110","110")]
    with TemporaryDirectory(prefix="advisor-shadow-fixture-") as tmp:
        with ShadowHistory(Path(tmp)/"fixture.sqlite3", plan, clock=lambda:clock[0], create=True) as history:
            decisions, bars, funding = plan.decision_slots(), plan.bar_slots(), plan.funding_slots()
            for i in range(7):
                clock[0] = utc(plan.start_utc)+i*HOUR
                slot = timestamp(clock[0])
                prev = timestamp(clock[0]-HOUR)
                if prev in bars:
                    op, end = prices[bars.index(prev)]
                    history.archive_bar(prev, open_price=op, close_price=end)
                if slot in funding:
                    history.archive_funding(slot, rate="0.001", mark=prices[bars.index(slot)][0])
                if slot in decisions:
                    history.archive_evidence(fixture_snapshot(plan, slot))
                    history.freeze(slot, dict(zip(ARMS, script[decisions.index(slot)])))
            result = history.settle()
            result["journal"] = history.inventory()
            result["scripted_stances"] = True
    return result
