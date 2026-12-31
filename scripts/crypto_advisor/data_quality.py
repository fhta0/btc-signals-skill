"""Offline comparison of comparable market observations (proposed RFC thresholds)."""
from decimal import Decimal, localcontext
from datetime import timedelta

from .contracts import Kind, Market, Status, ToolEnvelope, utc


def comparable_tickers(left: ToolEnvelope, right: ToolEnvelope) -> bool:
    """Identify a required comparison independently of quality/time/origin."""
    if (not isinstance(left, ToolEnvelope) or not isinstance(right, ToolEnvelope)
            or left.kind != Kind.TICKER or right.kind != Kind.TICKER):
        return False
    if left.market_type == right.market_type:
        return left.instrument == right.instrument
    spot, swap = (left, right) if left.market_type == Market.SPOT else (right, left)
    return (spot.market_type == Market.SPOT and swap.market_type == Market.SWAP
            and swap.instrument == spot.instrument + "-SWAP")


def compare_prices(left: ToolEnvelope, right: ToolEnvelope) -> dict:
    """Compare same-market ticker prices or compute explicit spot/swap basis.

    Unrelated instruments and observations that cannot be compared are distinct
    from an in-scope pair outside the permitted sample window. No price correction.
    """
    unknown = {"status": "unavailable", "difference_fraction": None, "kind": None}
    if not comparable_tickers(left, right):
        return unknown
    if left.status != Status.OK or right.status != Status.OK or left.origin != right.origin:
        return unknown
    same = left.market_type == right.market_type
    kind = "same_market_price_difference" if same else "spot_swap_basis"
    hashes = {"left_hash": left.content_hash, "right_hash": right.content_hash}
    if abs(utc(left.as_of_utc) - utc(right.as_of_utc)) > timedelta(seconds=60):
        return {"status": "window_exceeded", "difference_fraction": None, "kind": kind, **hashes}
    if not same:
        first, second = (left, right) if left.market_type == Market.SPOT else (right, left)
        threshold = Decimal("0.02")
    else:
        first, second = left, right
        threshold = Decimal("0.005")
    a, b = Decimal(dict(first.values)["last"]), Decimal(dict(second.values)["last"])
    with localcontext() as ctx:
        ctx.prec = 160
        # Compare absolute numerator directly to the exact threshold product.
        # The displayed quotient may be rounded, but the gate never relies on it.
        denominator = min(a, b) if same else a
        difference = b - a
        conflict = abs(difference) > threshold * denominator
        ratio = (abs(difference) if same else difference) / denominator
        return {"status": "conflict" if conflict else "within_offline_threshold",
                "difference_fraction": format(ratio, "f"), "kind": kind,
                "threshold_fraction": str(threshold), **hashes}
