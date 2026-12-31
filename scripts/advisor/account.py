from decimal import Decimal, InvalidOperation
from collections import defaultdict

from .client import OKXError


def number(value):
    if value is None or value == "":
        return None
    try:
        n = Decimal(str(value))
        return n if n.is_finite() else None
    except InvalidOperation:
        return None


def decimal_text(value):
    return format(value, "f") if value is not None else None


def one(rows):
    if len(rows) != 1:
        raise OKXError("Expected a single account snapshot.")
    return rows[0]


def spot(rows):
    account = one(rows)
    details = account.get("details")
    if not isinstance(details, list) or any(not isinstance(r, dict) for r in details):
        raise OKXError("Missing trading account balance details.")
    fields = ("ccy", "spotBal", "cashBal", "availBal", "eq", "eqUsd", "liab",
              "spotUpl", "spotUplRatio", "openAvgPx", "uTime")
    return {
        "source": "OKX unified trading account; spotBal is spot balance when provided.",
        "note": "cashBal/eq are not pure spot balances; collateral and P&L may overlap. Empty means unavailable.",
        "timestamp_ms": account.get("uTime"),
        "assets": [{k: r.get(k) for k in fields} for r in details],
    }


def funding(rows):
    return {"assets": [{k: r.get(k) for k in ("ccy", "bal", "availBal", "frozenBal")} for r in rows]}


def contracts(rows):
    fields = ("instType", "instId", "posSide", "pos", "ccy", "mgnMode", "lever",
              "avgPx", "markPx", "liqPx", "notionalUsd", "upl", "uplRatio", "uTime")
    return [{k: r.get(k) for k in fields} for r in rows
            if r.get("instType") in ("SWAP", "FUTURES") and
            (number(r.get("pos")) is None or number(r.get("pos")) != 0)]


def pnl(rows):
    items = contracts(rows)
    excluded = defaultdict(int)
    for r in rows:
        if r.get("instType") not in ("SWAP", "FUTURES") and number(r.get("pos")) != 0:
            kind=r.get("instType")
            excluded[kind if kind in ("MARGIN","OPTION","SPOT") else "UNKNOWN"] += 1
    totals = defaultdict(Decimal)
    missing = []
    for r in items:
        amount = number(r.get("upl"))
        currency = r.get("ccy")
        if amount is None or not currency:
            missing.append(r.get("instId"))
        else:
            totals[currency] += amount
    return {
        "pnl_by_margin_currency": {k: decimal_text(v) for k, v in sorted(totals.items())},
        "positions": items,
        "missing_pnl_positions": missing,
        "complete": not missing and not excluded and all(number(r.get("pos")) is not None and number(r.get("notionalUsd")) is not None for r in items),
        "excluded_position_types": dict(sorted(excluded.items())),
        "note": "Mark-price unrealized contract P&L only, not realized P&L. Different currencies are never summed.",
    }


def summary(rows):
    r = one(rows)
    details = r.get("details")
    if not isinstance(details, dict):
        raise OKXError("Missing account valuation details.")
    funding_value, trading_value = number(details.get("funding")), number(details.get("trading"))
    return {
        "currency": "USD",
        "timestamp_ms": r.get("ts"),
        "funding_value": decimal_text(funding_value),
        "trading_value": decimal_text(trading_value),
        "requested_scope_total": decimal_text(funding_value + trading_value)
        if funding_value is not None and trading_value is not None else None,
        "all_accounts_total": decimal_text(number(r.get("totalBal"))),
        "account_breakdown": {k: decimal_text(number(v)) for k, v in details.items()},
        "note": "OKX valuation; trading includes spot and contracts. Do not add positions' notional or P&L again. All accounts total may include Earn or other accounts.",
    }
