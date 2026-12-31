"""Read-only adapters. Explicit public GET only; all normalizers are offline."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json

from .contracts import (Kind, Market, Origin, SOURCES, ToolEnvelope,
                        envelope, epoch_ms, instrument, utc)

_FRAME_MAP = {"15m": Kind.CANDLE_15M, "1h": Kind.CANDLE_1H, "4h": Kind.CANDLE_4H}
_CONTEXT = (Kind.FUNDING, Kind.OPEN_INTEREST, Kind.TICKER)


def get_market_snapshot(result: dict, inst: str, market: Market, cutoff: datetime,
                        *, origin: Origin = Origin.FIXTURE) -> tuple[ToolEnvelope, ...]:
    """Adapt the existing advisor.market.analyze result without calling it or the network."""
    instrument(inst, market)
    cutoff = utc(cutoff)
    try:
        valid = (result["instrument"] == inst and result["market_type"] == market.value
                 and result["source"] == "OKX public confirmed candles"
                 and utc(result["as_of_utc"]) <= cutoff and isinstance(result["frames"], dict)
                 and isinstance(result["errors"], dict) and type(result["complete"]) is bool)
    except (ValueError, TypeError, KeyError, AttributeError):
        valid = False
    items = []
    for frame, kind in _FRAME_MAP.items():
        observed, values = None, {}
        limits = {"heuristic_not_probability"}
        if valid:
            if frame in result["errors"]:
                # The upstream adapter does not return a frame for failed periods.
                limits.add("upstream_unavailable")
            else:
                try:
                    data = result["frames"][frame]
                    if data["candle_confirmed"] is not True:
                        limits.add("unconfirmed_bar")
                    else:
                        observed = utc(data["bar_end_utc"])
                        if utc(data["timestamp"]) != observed:
                            raise ValueError("Conflicting timestamps")
                        indicators = data["indicators"]
                        macd = indicators.get("macd")
                        values = {"close": indicators.get("current_price"), "rsi": indicators.get("rsi"),
                                  "macd_histogram": macd.get("histogram") if isinstance(macd, dict) else None}
                        if result["complete"] is not True or result["errors"]:
                            limits.add("incomplete_input")
                except (ValueError, TypeError, KeyError, AttributeError):
                    observed, values = None, {}
        items.append(envelope(kind, inst, market, origin, cutoff, observed, values, limits))
    return tuple(items)


def _row(response, inst: str, market: Market, kind: Kind) -> dict:
    if not isinstance(response, dict) or response.get("code") != "0":
        raise ValueError("Upstream unavailable")
    rows = response.get("data")
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
        raise ValueError("Expected one exact instrument record")
    row = rows[0]
    if row.get("instId") != inst:
        raise ValueError("Unexpected instrument")
    if kind in (Kind.OPEN_INTEREST, Kind.TICKER) and row.get("instType") != market.value:
        raise ValueError("Unexpected market")
    if kind == Kind.FUNDING and row.get("instType", market.value) != market.value:
        raise ValueError("Unexpected market")
    return row


def get_derivatives_context(responses: dict[Kind, dict], inst: str, market: Market, cutoff: datetime,
                            *, origin: Origin = Origin.FIXTURE) -> tuple[ToolEnvelope, ...]:
    """Normalize funding, OI and rolling volume; absent or malformed observations stay null."""
    instrument(inst, market)
    cutoff = utc(cutoff)
    items = []
    for kind in _CONTEXT:
        observed, values, limits = None, {}, set()
        if kind in (Kind.FUNDING, Kind.OPEN_INTEREST) and market == Market.SPOT:
            limits.add("not_applicable")
        else:
            try:
                row = _row(responses[kind], inst, market, kind)
                observed = epoch_ms(row.get("ts"))
                if kind == Kind.FUNDING:
                    limits.add("funding_schedule_may_change")
                    values["funding_rate"] = row.get("fundingRate")
                    try:
                        start, end = epoch_ms(row.get("fundingTime")), epoch_ms(row.get("nextFundingTime"))
                        delta_ms = int(row["nextFundingTime"]) - int(row["fundingTime"])
                        if (observed <= start <= observed + timedelta(hours=24)
                                and end > start and 0 < delta_ms <= 86_400_000
                                and delta_ms % 1000 == 0):
                            values["funding_interval_seconds"] = delta_ms // 1000
                    except (ValueError, TypeError, OverflowError):
                        pass
                elif kind == Kind.OPEN_INTEREST:
                    values = {"oi_contracts": row.get("oi"), "oi_base": row.get("oiCcy"),
                              "oi_usd": row.get("oiUsd"), "oi_change_contracts": None}
                    limits.add("no_comparable_prior_oi")
                else:
                    values = {"last": row.get("last"), "volume_24h": row.get("vol24h"),
                              "volume_currency_24h": row.get("volCcy24h")}
            except (ValueError, TypeError, KeyError, OverflowError, AttributeError):
                limits.add("upstream_unavailable")
                observed, values = None, {}
        items.append(envelope(kind, inst, market, origin, cutoff, observed, values, limits))
    return tuple(items)


def fetch_public_context(inst: str, market: Market, *, cutoff: datetime | None = None,
                         transport=None) -> tuple[ToolEnvelope, ...]:
    """Explicit opt-in public fetch; no redirects, authentication, arbitrary URL or retries.

    Dependency injection is for tests. A supplied cutoff is strict: later data is rejected.
    The three requests are bounded by per-operation HTTP timeouts and response byte caps.
    """
    instrument(inst, market)
    if cutoff is not None:
        cutoff = utc(cutoff)
    import httpx
    responses = {}
    with httpx.Client(base_url="https://www.okx.com", timeout=8.0, follow_redirects=False,
                      trust_env=False, transport=transport,
                      headers={"Accept-Encoding": "identity"}) as client:
        for kind in _CONTEXT:
            if market == Market.SPOT and kind != Kind.TICKER:
                continue
            params = {"instId": inst}
            if kind == Kind.OPEN_INTEREST:
                params["instType"] = market.value
            try:
                with client.stream("GET", SOURCES[kind], params=params) as reply:
                    reply.raise_for_status()
                    if reply.headers.get("Content-Encoding", "identity").strip().lower() != "identity":
                        raise ValueError("Unexpected content encoding")
                    data = bytearray()
                    for chunk in reply.iter_bytes(chunk_size=8192):
                        data.extend(chunk)
                        if len(data) > 65536:
                            raise ValueError("Oversized response")
                    responses[kind] = json.loads(data)
            except (httpx.HTTPError, ValueError, OSError, RecursionError):
                # Do not expose remote body, error string, request headers or exception.
                continue
    return get_derivatives_context(responses, inst, market, cutoff or datetime.now(timezone.utc),
                                   origin=Origin.PUBLIC if transport is None else Origin.FIXTURE)
