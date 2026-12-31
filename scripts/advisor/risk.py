"""Deterministic risk math: no orders, no estimated unstated equity."""
from decimal import Decimal, InvalidOperation


def dec(v):
    try:
        x = Decimal(str(v))
        return x if x.is_finite() else None
    except (InvalidOperation, ValueError):
        return None


def text(x):
    return format(x, "f") if x is not None else None


def review(snapshot, nav=None, peak=None):
    # NAV and peak must use same cash-flow-adjusted units and scope; not raw balance.
    n, p = dec(nav), dec(peak)
    dd = None if n is None or p is None or p <= 0 or n < 0 or n > p else (p - n) / p
    valuation = snapshot.get("valuation") or {}
    equity = dec(valuation.get("requested_scope_total"))
    positions = (snapshot.get("derivatives") or {}).get("positions")
    gross = None
    if isinstance(positions, list) and (snapshot.get("derivatives") or {}).get("complete") is True and all(isinstance(r,dict) for r in positions):
        values = [dec(r.get("notionalUsd")) for r in positions]
        if all(x is not None for x in values):
            gross = sum((abs(x) for x in values), Decimal(0))
    ratio = None if equity is None or equity <= 0 or gross is None else gross / equity
    missing = (not snapshot.get("complete") or not (snapshot.get("derivatives") or {}).get("complete")
               or equity is None or equity <= 0 or gross is None)
    if dd is None or missing:
        gate = "unknown_no_new_risk"
    elif dd >= Decimal("0.20"):
        gate = "breach_no_new_risk"
    elif dd >= Decimal("0.15"):
        gate = "critical_no_new_risk"
    elif dd >= Decimal("0.10"):
        gate = "warning_no_risk_increase"
    else:
        gate = "within_drawdown_band_other_checks_required"
    return {"cashflow_adjusted_drawdown_fraction": text(dd), "drawdown_gate": gate,
            "drawdown_target_fraction": "0.20", "gross_contract_notional_usd": text(gross),
            "gross_contract_notional_over_scope_equity": text(ratio),
            "scope_equity_usd": text(equity),
            "note": "Gross derivatives notional excludes spot and options. Not an account leverage, liquidation, or trade permission measure. NAV/peak must be verified flow-adjusted values."}


