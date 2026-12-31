"""V2.3 deterministic historical fixture simulation. Never sends a trade or model request."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import timedelta
from decimal import Decimal, localcontext
from .contracts import Market, instrument, timestamp, utc, numeric

D = Decimal
HOUR = timedelta(hours=1)
ARMS = ("rules", "single", "team")
STANCES = frozenset(("long", "flat", "short", "abstain"))
VERSION = "2.3.2"
TARGET = D("0.25")
INITIAL = D(1)
HOLD = timedelta(hours=24)


def hour(value):
    t = utc(value)
    if t.minute or t.second or t.microsecond:
        raise ValueError("Expected UTC hourly boundary")
    return timestamp(t)


def amount(value, *, low, high):
    # Never coerce floats, bools or unbounded decimal strings.
    if type(value) not in (str, Decimal):
        raise ValueError("Expected exact decimal")
    canonical = numeric(value)
    if canonical is None or not D(low) <= D(canonical) <= D(high):
        raise ValueError("Invalid decimal range")
    return canonical


def price(value):
    return amount(value, low="0.000000000001", high="1000000000000")


@dataclass(frozen=True, slots=True)
class ShadowPlan:
    """One instrument, hourly shared research window, immutable cost assumptions."""
    instrument: str
    market: str
    start_utc: str
    end_utc: str
    fee_bps: str
    slippage_bps: str
    funding_hours: int = 0
    origin: str = "fixture"

    def __post_init__(self):
        try:
            if type(self.origin) is not str or self.origin not in ("fixture", "public_replay"):
                raise ValueError("Explicit offline origin required")
            market = Market(self.market)
            if type(self.market) is not str:
                raise ValueError("Use market string")
            instrument(self.instrument, market)
            start, end = hour(self.start_utc), hour(self.end_utc)
            if not 2 * HOUR <= utc(end) - utc(start) <= 744 * HOUR:
                raise ValueError("Expected 2–744 hour window")
            if type(self.funding_hours) is not int or (
                    market == Market.SPOT and self.funding_hours != 0) or (
                    market == Market.SWAP and self.funding_hours not in (1, 2, 3, 4, 6, 8, 12, 24)):
                raise ValueError("Explicit fixed funding schedule required for SWAP")
            object.__setattr__(self, "start_utc", start)
            object.__setattr__(self, "end_utc", end)
            object.__setattr__(self, "fee_bps", amount(self.fee_bps, low="0", high="1000"))
            object.__setattr__(self, "slippage_bps", amount(self.slippage_bps, low="0", high="1000"))
        except (TypeError, AttributeError, OverflowError):
            raise ValueError("Invalid experiment plan") from None

    def decision_slots(self):
        start, end = utc(self.start_utc), utc(self.end_utc)
        return tuple(timestamp(start + i * HOUR) for i in range(int((end-start)/HOUR)-1))

    def bar_slots(self):
        return tuple(timestamp(utc(t)+HOUR) for t in self.decision_slots()) + (self.end_utc,)

    def funding_slots(self):
        return tuple(t for t in self.bar_slots() if self.funding_hours and
                     utc(t).hour % self.funding_hours == 0)


def fmt(value):
    return format(value if value != 0 else D(0), "f")


class _Account:
    """Virtual signed base exposure; SWAP uses linear mark-to-market equivalence."""
    def __init__(self, plan):
        self.cash, self.qty, self.peak, self.drawdown = INITIAL, D(0), INITIAL, D(0)
        self.fees = self.slippage = self.funding_paid = D(0)
        self.fee, self.slip = D(plan.fee_bps)/10000, D(plan.slippage_bps)/10000
        self.market = plan.market
        self.fills, self.marks, self.funding = [], [], []
        self.expiry = None

    def mark(self, t, phase, p):
        equity = self.cash + self.qty*p
        if equity <= 0:
            raise ValueError("Nonpositive synthetic equity; liquidation not modeled")
        self.peak = max(self.peak, equity)
        self.drawdown = max(self.drawdown, (self.peak-equity)/self.peak)
        self.marks.append({"time_utc": t, "phase": phase, "mark": fmt(p),
                           "equity": fmt(equity), "base_units": fmt(self.qty),
                           "cash_equivalent": fmt(self.cash)})
        return equity

    def apply_funding(self, t, rate, mark):
        # The position carried into the boundary pays/receives funding before any trade.
        self.mark(t, "before_funding", mark)
        paid = self.qty * mark * rate
        self.cash -= paid
        self.funding_paid += paid
        self.funding.append({"time_utc": t, "rate": fmt(rate), "mark": fmt(mark),
                             "base_units_before_trade": fmt(self.qty), "paid": fmt(paid)})
        self.mark(t, "after_funding", mark)

    def trade(self, t, mid, target, reason):
        delta = target - self.qty
        if not delta:
            return
        fill = mid*(1+self.slip if delta > 0 else 1-self.slip)
        fee = abs(delta)*fill*self.fee
        slip = abs(delta)*abs(fill-mid)
        self.cash -= delta*fill + fee
        if self.market == "SPOT" and (target < 0 or self.cash < 0):
            raise ValueError("Infeasible spot simulation")
        self.qty = target
        self.fees += fee
        self.slippage += slip
        self.fills.append({"time_utc": t, "reason": reason, "delta_base": fmt(delta),
                           "mid": fmt(mid), "fill": fmt(fill), "fee": fmt(fee),
                           "slippage_cost": fmt(slip), "position_after": fmt(target)})

    def result(self):
        final = D(self.marks[-1]["equity"])
        # Fixed hourly observations: start at initial capital, then use
        # post-open marks after the first opening boundary (including final exit).
        opens = [D(m["equity"]) for m in self.marks if m["phase"] == "after_open_trade"]
        equity = [INITIAL] + opens[1:]
        returns = [b/a-1 for a,b in zip(equity,equity[1:])]
        sharpe = None
        if len(returns) >= 2 and len(set(returns)) > 1:
            mean = sum(returns, D(0))/len(returns)
            var = sum(((r-mean)**2 for r in returns), D(0))/(len(returns)-1)
            std = var.sqrt()
            # Suppress Decimal division/accumulation noise, not economically
            # meaningful variance. Returns within this numerical floor are
            # indistinguishable at our chosen reporting precision.
            if std > D("1e-30") * max(D(1), abs(mean)):
                sharpe = fmt(mean/std)
        return {"initial_equity": "1", "final_equity": fmt(final), "net_return_fraction": fmt(final-1),
                "max_drawdown_fraction": fmt(self.drawdown), "drawdown_over_20pct": self.drawdown > D("0.20"),
                "hourly_return_count": len(returns), "hourly_sharpe_zero_rf_nonannualized": sharpe,
                "gross_price_pnl": fmt(final-1+self.fees+self.slippage+self.funding_paid),
                "return_over_observed_drawdown": fmt((final-1)/self.drawdown) if self.drawdown else None,
                "fee_cost": fmt(self.fees),
                "slippage_cost": fmt(self.slippage), "funding_paid": fmt(self.funding_paid),
                "trade_and_funding_cost": fmt(self.fees+self.slippage+self.funding_paid),
                "model_cost_usd": "0", "fills": self.fills, "funding": self.funding,
                "equity_marks": self.marks}


def simulate(plan, decisions, bars, funding):
    """Only complete common grid may produce metrics; do not silently fill missing data."""
    if type(plan) is not ShadowPlan:
        raise ValueError("Expected sealed plan")
    slots, opens, settlements = plan.decision_slots(), plan.bar_slots(), plan.funding_slots()
    missing = {"decisions": len(set(slots)-decisions.keys()),
               "bars": len(set(opens)-bars.keys()),
               "funding": len(set(settlements)-funding.keys())}
    if (set(decisions)-set(slots) or set(bars)-set(opens) or set(funding)-set(settlements)):
        raise ValueError("Unexpected time slot")
    base = {"version": VERSION, "origin": plan.origin, "historical_replay_only": True,
            "investment_performance_measured": False,
            "actual_model_comparison": False, "external_model_calls": 0, "real_orders": 0,
            "decision_slots": len(slots), "missing": missing, "plan": asdict(plan),
            "drawdown_reference_fraction": "0.20"}
    if any(missing.values()):
        return {**base, "status": "incomplete", "arms": None, "benchmarks": None}
    for t, batch in decisions.items():
        if type(batch) is not dict or set(batch) != set(ARMS) or any(type(s) is not str or s not in STANCES for s in batch.values()):
            raise ValueError("Invalid stance batch")
    for t, bar in bars.items():
        if type(bar) is not dict or set(bar) != {"open", "close"}:
            raise ValueError("Invalid bar")
        price(bar["open"])
        price(bar["close"])
    for t, item in funding.items():
        if type(item) is not dict or set(item) != {"rate", "mark"}:
            raise ValueError("Invalid funding")
        amount(item["rate"], low="-1", high="1")
        price(item["mark"])
    with localcontext() as ctx:
        ctx.prec = 60
        accounts = {arm: _Account(plan) for arm in (*ARMS, "cash", "buy_hold")}
        for index, t in enumerate(opens):
            bar = bars[t]
            p = D(bar["open"])
            final = t == plan.end_utc
            for arm, acc in accounts.items():
                acc.mark(t, "before_open_trade", p)
                if t in funding:
                    item = funding[t]
                    acc.apply_funding(t, D(item["rate"]), D(item["mark"]))
                if final:
                    acc.trade(t, p, D(0), "window_end")
                elif arm == "buy_hold" and index == 0:
                    acc.trade(t, p, TARGET/p, "benchmark_entry")
                elif arm in ARMS:
                    stance = decisions[slots[index]][arm]
                    if plan.market == "SPOT" and stance == "short":
                        stance = "flat"
                    if stance == "abstain":
                        if acc.expiry is not None and utc(t) >= acc.expiry:
                            acc.trade(t, p, D(0), "expired")
                            acc.expiry = None
                    else:
                        desired = {"long": TARGET, "short": -TARGET, "flat": D(0)}[stance]/p
                        acc.trade(t, p, desired, "rebalance")
                        acc.expiry = utc(t)+HOLD if desired else None
                acc.mark(t, "after_open_trade", p)
                if not final:
                    acc.mark(timestamp(utc(t)+HOUR), "bar_close", D(bar["close"]))
        arms = {}
        for arm in ARMS:
            report = accounts[arm].result()
            report["non_abstain_decisions"] = sum(decisions[t][arm] != "abstain" for t in slots)
            report["decision_coverage_fraction"] = fmt(D(report["non_abstain_decisions"])/len(slots))
            arms[arm] = report
        benchmarks = {arm: accounts[arm].result() for arm in ("cash", "buy_hold")}
        paired = {}
        for a, b in (("single", "rules"), ("team", "rules"), ("team", "single")):
            paired[f"{a}_minus_{b}"] = {
                "net_return_difference": fmt(D(arms[a]["net_return_fraction"])-D(arms[b]["net_return_fraction"])),
                "max_drawdown_difference": fmt(D(arms[a]["max_drawdown_fraction"])-D(arms[b]["max_drawdown_fraction"]))}
        for arm, report in arms.items():
            report["net_return_minus_buy_hold"] = fmt(D(report["net_return_fraction"])-D(benchmarks["buy_hold"]["net_return_fraction"]))
        return {**base, "status": "complete", "arms": arms, "paired_comparisons": paired,
                "benchmarks": benchmarks,
                "limitations": ["synthetic_only" if plan.origin == "fixture" else "caller_supplied_historical_public_replay",
                                "no_intrabar_drawdown", "no_liquidation_or_margin_model",
                                "fixed_cash_equivalent_notional", "historical_inputs_not_proof_of_forward_blindness"]}
