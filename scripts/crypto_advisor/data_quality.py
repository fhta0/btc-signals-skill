"""Offline comparison of comparable market observations (proposed RFC thresholds)."""
from decimal import Decimal, localcontext
from datetime import timedelta

from .contracts import Kind, Market, Status, ToolEnvelope, utc


def compare_prices(left: ToolEnvelope, right: ToolEnvelope) -> dict:
    """Compare same-market ticker prices or compute explicit spot/swap basis.

    Different bars, markets, origins, timestamps or quote currencies are not
    interchangeable. This does not trigger a recommendation or correct a price.
    """
    unknown = {"status": "unavailable", "difference_fraction": None, "kind": None}
    if (left.kind != Kind.TICKER or right.kind != Kind.TICKER or left.status != Status.OK
            or right.status != Status.OK or left.origin != right.origin
            or abs(utc(left.as_of_utc) - utc(right.as_of_utc)) > timedelta(seconds=60)):
        return unknown
    same = left.instrument == right.instrument and left.market_type == right.market_type
    spot, swap = (left, right) if left.market_type == Market.SPOT else (right, left)
    basis = (spot.market_type == Market.SPOT and swap.market_type == Market.SWAP
             and swap.instrument == spot.instrument + "-SWAP")
    if not same and not basis:
        return unknown
    if basis:
        first, second = spot, swap
        threshold = Decimal("0.02")
        kind = "spot_swap_basis"
    else:
        first, second = left, right
        threshold = Decimal("0.005")
        kind = "same_market_price_difference"
    a, b = Decimal(dict(first.values)["last"]), Decimal(dict(second.values)["last"])
    with localcontext() as ctx:
        ctx.prec = 96
        # Symmetric denominator for source-conflict check; basis uses spot.
        denominator = a if basis else min(a, b)
        ratio = (b - a) / denominator
        if same:
            ratio = abs(ratio)
        return {"status": "conflict" if abs(ratio) > threshold else "within_offline_threshold",
                "difference_fraction": format(ratio, "f"), "kind": kind,
                "threshold_fraction": str(threshold), "left_hash": first.content_hash,
                "right_hash": second.content_hash}
