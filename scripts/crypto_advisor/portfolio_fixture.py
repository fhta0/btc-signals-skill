"""V2.5b synthetic account input and deterministic financial reconciliation.

All monetary inputs are integer USD cents, never actual account data. No IO.
The verifier checks fixture scope, completeness and boundary semantics, not
exchange authenticity. Cashflow-adjusted NAV uses exact rational arithmetic.
"""
from dataclasses import dataclass
from fractions import Fraction

from .scheduler import HOUR, MAX_TIME

SCOPE = "synthetic_funding_trading_usd"
ORIGIN = "fixture"
_MAX_CENTS = 10**12
_LIMIT = 10**18
_TARGET = Fraction(1, 5)


def _reject():
    raise ValueError("Invalid synthetic portfolio input")


def _fields(obj, names):
    if type(obj) is not dict or set(obj) != set(names.split()):
        _reject()


def _integer(value, low=0, high=_MAX_CENTS):
    if type(value) is not int or not low <= value <= high:
        _reject()
    return value


def _flag(value):
    if type(value) is not bool:
        _reject()
    return value


def _slot(slot):
    _integer(slot, HOUR, MAX_TIME - HOUR)
    if slot % HOUR:
        _reject()
    return slot


def fixture_account(slot):
    """Fixed generated source; no file, secret, URL, account ID, or user input."""
    phase = _slot(slot) // HOUR % 6
    equity = (100_000, 120_000, 108_000, 60_000, 85_000, 100_000)[phase]
    funding = equity // 4
    return {"origin": ORIGIN, "scope": SCOPE, "valuation_slot": slot, "complete": True,
            "funding_cents": funding, "trading_cents": equity - funding,
            "equity_cents": equity, "spot_cents": equity // 3,
            "positions": [{"side": "long", "notional_cents": equity // 2},
                          {"side": "short", "notional_cents": equity // 4}]}


def fixture_statement(slot):
    """One complete synthetic interval, including an internal transfer example."""
    phase = _slot(slot) // HOUR % 6
    spec = {1: ("deposit", "external", "funding", 20_000),
            2: ("internal_transfer", "funding", "trading", 5_000),
            3: ("withdrawal", "trading", "external", 20_000),
            4: ("deposit", "external", "trading", 10_000)}.get(phase)
    events = []
    if spec:
        kind, src, dst, cents = spec
        events.append({"sequence": 1, "at": slot, "kind": kind,
                       "from": src, "to": dst, "cents": cents})
    return {"origin": ORIGIN, "scope": SCOPE, "start": slot - HOUR, "end": slot,
            "complete": True, "count": len(events), "events": events}


def verify_account(account, slot):
    _slot(slot)
    _fields(account, "origin scope valuation_slot complete funding_cents trading_cents equity_cents spot_cents positions")
    if account["origin"] != ORIGIN or account["scope"] != SCOPE or type(account["valuation_slot"]) is not int or account["valuation_slot"] != slot:
        _reject()
    if not _flag(account["complete"]):
        # Explicitly incomplete source: no partial values presented as complete.
        if any(account[k] is not None for k in ("funding_cents", "trading_cents", "equity_cents", "spot_cents", "positions")):
            _reject()
        return None
    funding = _integer(account["funding_cents"])
    trading = _integer(account["trading_cents"], -_MAX_CENTS)
    equity = _integer(account["equity_cents"], -_MAX_CENTS)
    spot = _integer(account["spot_cents"])
    if funding + trading != equity:
        _reject()
    rows = account["positions"]
    if type(rows) is not list or len(rows) > 32:
        _reject()
    gross = 0
    for row in rows:
        _fields(row, "side notional_cents")
        if row["side"] not in ("long", "short"):
            _reject()
        gross += _integer(row["notional_cents"])
    return equity, spot, gross


def verify_statement(statement, slot):
    _slot(slot)
    _fields(statement, "origin scope start end complete count events")
    if (statement["origin"] != ORIGIN or statement["scope"] != SCOPE
            or type(statement["start"]) is not int or type(statement["end"]) is not int
            or statement["start"] != slot - HOUR or statement["end"] != slot):
        _reject()
    covered = _flag(statement["complete"])
    count = _integer(statement["count"], high=32)
    events = statement["events"]
    if type(events) is not list or len(events) != count:
        _reject()
    net = 0
    for i, event in enumerate(events, 1):
        _fields(event, "sequence at kind from to cents")
        if type(event["sequence"]) is not int or event["sequence"] != i:
            _reject()  # duplicate, missing or unordered event
        if type(event["at"]) is not int or event["at"] != slot:
            _reject()  # only verified ending-boundary flows supported
        amount = _integer(event["cents"], low=1)
        src, dst, kind = event["from"], event["to"], event["kind"]
        if kind == "deposit" and src == "external" and dst in ("funding", "trading"):
            net += amount
        elif kind == "withdrawal" and dst == "external" and src in ("funding", "trading"):
            net -= amount
        elif kind == "internal_transfer" and (src, dst) in (("funding", "trading"), ("trading", "funding")):
            pass
        else:
            _reject()
    return net if covered else None


def _display(value):
    if value is None:
        return None
    scale = 10**18
    quotient, remainder = divmod(abs(value.numerator) * scale, value.denominator)
    if 2 * remainder > value.denominator or (2 * remainder == value.denominator and quotient % 2):
        quotient += 1
    whole, fractional = divmod(quotient, scale)
    sign = "-" if value < 0 and quotient else ""
    return sign + f"{whole}.{fractional:018d}".rstrip("0").rstrip(".")


@dataclass(frozen=True, slots=True)
class Chain:
    slot: int
    equity: int | None
    nav: Fraction | None
    peak: Fraction | None
    max_drawdown: Fraction | None

    def __post_init__(self):
        _slot(self.slot)
        if self.equity is not None:
            _integer(self.equity, -_MAX_CENTS)
        if self.nav is None:
            if self.peak is not None or self.max_drawdown is not None:
                _reject()
        elif (self.equity is None or self.equity <= 0
              or type(self.nav) is not Fraction or type(self.peak) is not Fraction
              or type(self.max_drawdown) is not Fraction
              or not Fraction(1, _LIMIT) <= self.nav <= self.peak <= _LIMIT
              or not (self.peak-self.nav)/self.peak <= self.max_drawdown <= 1):
            _reject()


def reconcile(slot, account, statement, prior=None):
    """Replay one exact synthetic interval; unknown breaks the chain permanently."""
    values = verify_account(account, slot)
    flow = verify_statement(statement, slot)
    equity, spot, gross = values if values is not None else (None, None, None)
    if prior is not None and (type(prior) is not Chain or slot <= prior.slot):
        _reject()
    reason = "anchor_no_prior"
    nav = peak = maximum = drawdown = None
    if equity is None:
        reason = "incomplete_account"
    elif equity <= 0:
        reason = "nonpositive_equity"
    elif prior is None:
        # First observation has no proven opening balance; ignore the incoming flow.
        nav = peak = Fraction(1)
        maximum = drawdown = Fraction(0)
    elif slot != prior.slot + HOUR:
        reason = "missing_hour"
    elif prior.nav is None or prior.equity is None:
        reason = "broken_history"
    elif flow is None:
        reason = "unverified_cashflow"
    elif equity - flow <= 0:
        reason = "invalid_adjusted_equity"
    else:
        nav = prior.nav * Fraction(equity - flow, prior.equity)
        if not Fraction(1, _LIMIT) <= nav <= _LIMIT:
            nav = None
            reason = "nav_bounds"
        else:
            peak = max(prior.peak, nav)
            drawdown = (peak - nav) / peak
            maximum = max(prior.max_drawdown, drawdown)
            reason = "verified_fixture_interval"
    gate = "unknown_no_new_risk"
    if reason == "verified_fixture_interval":
        if drawdown >= _TARGET:
            gate = "breach_no_new_risk"
        elif drawdown >= Fraction(15, 100):
            gate = "critical_no_new_risk"
        elif drawdown >= Fraction(1, 10):
            gate = "warning_no_risk_increase"
        else:
            gate = "within_band_other_checks_required"
    report = {"origin": ORIGIN, "scope": SCOPE, "slot": slot, "reason": reason,
              "account_complete": values is not None, "flow_verified": flow is not None,
              "interval_verified": reason == "verified_fixture_interval",
              "equity_usd": _display(Fraction(equity, 100)) if equity is not None else None,
              "net_external_flow_usd": _display(Fraction(flow, 100)) if flow is not None and prior is not None and slot == prior.slot + HOUR else None,
              "nav": _display(nav), "peak": _display(peak),
              "drawdown_fraction": _display(drawdown), "max_drawdown_fraction": _display(maximum),
              "gross_contract_notional_usd": _display(Fraction(gross, 100)) if gross is not None else None,
              "gross_contract_notional_over_scope_equity": _display(Fraction(gross, equity)) if equity is not None and equity > 0 else None,
              "spot_value_over_scope_equity": _display(Fraction(spot, equity)) if equity is not None and equity > 0 else None,
              "drawdown_target_fraction": "0.20", "drawdown_gate": gate,
              "risk_increase_authorized": False}
    return Chain(slot, equity, nav, peak, maximum), report
