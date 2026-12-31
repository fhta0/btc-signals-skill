"""V2.2a typed, public-only evidence contract. No IO or credential access."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from enum import StrEnum
import hashlib
import json
import re


class Status(StrEnum):
    OK = "ok"
    PARTIAL = "partial"
    UNAVAILABLE = "unavailable"
    STALE = "stale"


class Market(StrEnum):
    SPOT = "SPOT"
    SWAP = "SWAP"


class Kind(StrEnum):
    CANDLE_15M = "candle_15m"
    CANDLE_1H = "candle_1h"
    CANDLE_4H = "candle_4h"
    FUNDING = "funding"
    OPEN_INTEREST = "open_interest"
    TICKER = "ticker"


class Origin(StrEnum):
    PUBLIC = "public"
    FIXTURE = "fixture"


VERSION = "2.2a.2"
SOURCES = {
    Kind.CANDLE_15M: "/api/v5/market/candles",
    Kind.CANDLE_1H: "/api/v5/market/candles",
    Kind.CANDLE_4H: "/api/v5/market/candles",
    Kind.FUNDING: "/api/v5/public/funding-rate",
    Kind.OPEN_INTEREST: "/api/v5/public/open-interest",
    Kind.TICKER: "/api/v5/market/ticker",
}
FRAME_SECONDS = {Kind.CANDLE_15M: 900, Kind.CANDLE_1H: 3600, Kind.CANDLE_4H: 14400}
LIMITATIONS = frozenset({
    "missing_or_invalid", "upstream_unavailable", "not_applicable",
    "stale_observation", "future_observation", "unconfirmed_bar",
    "incomplete_input", "no_comparable_prior_oi", "heuristic_not_probability",
    "funding_schedule_may_change", "fixture_not_market_data",
})

FAILURE_LIMITATIONS = frozenset({
    "missing_or_invalid", "upstream_unavailable", "not_applicable",
    "stale_observation", "future_observation", "unconfirmed_bar", "incomplete_input",
})
UNAVAILABLE_LIMITATIONS = frozenset({
    "missing_or_invalid", "upstream_unavailable", "future_observation", "unconfirmed_bar",
})


def metric_not_applicable(kind: Kind, market: Market) -> bool:
    return market == Market.SPOT and kind in (Kind.FUNDING, Kind.OPEN_INTEREST)


def utc(value: str | datetime) -> datetime:
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if not isinstance(value, datetime) or value.utcoffset() != timedelta(0):
        raise ValueError("Explicit UTC timestamp required")
    return value.astimezone(timezone.utc)


def timestamp(value: str | datetime) -> str:
    return utc(value).isoformat(timespec="microseconds")


def epoch_ms(value: object) -> datetime:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{13}", value):
        raise ValueError("Expected exchange Unix milliseconds")
    return datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(milliseconds=int(value))


def instrument(value: str, market: Market) -> str:
    if not isinstance(market, Market):
        raise ValueError("Unsupported market type")
    suffix = "-USDT" if market == Market.SPOT else "-USDT-SWAP"
    if not isinstance(value, str) or not re.fullmatch(r"[A-Z0-9]{1,20}" + suffix, value):
        raise ValueError("Exact BASE-USDT spot or BASE-USDT-SWAP instrument required")
    return value


def numeric(value: object, *, nonnegative=False, positive=False, maximum=None) -> str | None:
    """Reject bools, nonfinite values, oversized inputs and non-decimal data."""
    if type(value) not in (str, int, float, Decimal):
        return None
    try:
        string = str(value)
        if len(string) > 64 or not re.fullmatch(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]{1,3})?", string):
            return None
        n = Decimal(string)
        if not n.is_finite() or abs(n.adjusted()) > 30:
            return None
        if (nonnegative and n < 0) or (positive and n <= 0) or (maximum is not None and n > maximum):
            return None
        if n == 0:
            return "0"
        result = format(n, "f")
        if "." in result:
            result = result.rstrip("0").rstrip(".")
        return result if len(result) <= 64 else None
    except (InvalidOperation, ValueError):
        return None


def fields(kind: Kind, inst: str, market: Market) -> dict[str, str]:
    base = inst.split("-")[0]
    price = f"USDT/{base}"
    if kind in FRAME_SECONDS:
        return {"close": price, "rsi": "index_0_100", "macd_histogram": price}
    if kind == Kind.FUNDING:
        return {"funding_rate": "fraction_per_interval", "funding_interval_seconds": "seconds"}
    if kind == Kind.OPEN_INTEREST:
        return {"oi_contracts": "contracts", "oi_base": base, "oi_usd": "USD", "oi_change_contracts": "contracts"}
    return {"last": price, "volume_24h": base if market == Market.SPOT else "contracts",
            "volume_currency_24h": "USDT" if market == Market.SPOT else base}


def canonical(obj: object) -> str:
    return json.dumps(obj, sort_keys=True, ensure_ascii=True, separators=(",", ":"), allow_nan=False)


@dataclass(frozen=True, slots=True)
class ToolEnvelope:
    """Numeric payloads are immutable tuples; dictionaries are fresh projections."""
    kind: Kind
    instrument: str
    market_type: Market
    origin: Origin
    status: Status
    as_of_utc: str | None
    cutoff_utc: str
    values: tuple[tuple[str, str | None], ...]
    limitations: tuple[str, ...]

    def __post_init__(self):
        if not all(isinstance(v, typ) for v, typ in (
            (self.kind, Kind), (self.market_type, Market), (self.origin, Origin), (self.status, Status)
        )):
            raise ValueError("Invalid typed metadata")
        instrument(self.instrument, self.market_type)
        cutoff = utc(self.cutoff_utc)
        if self.cutoff_utc != timestamp(cutoff):
            raise ValueError("Noncanonical cutoff")
        observed = utc(self.as_of_utc) if self.as_of_utc is not None else None
        if observed is not None and (observed > cutoff or self.as_of_utc != timestamp(observed)):
            raise ValueError("Invalid observation time")
        expected = fields(self.kind, self.instrument, self.market_type)
        if type(self.values) is not tuple or any(type(p) is not tuple or len(p) != 2 for p in self.values):
            raise ValueError("Immutable values required")
        if tuple(key for key, _ in self.values) != tuple(sorted(expected)):
            raise ValueError("Unexpected payload fields")
        for key, val in self.values:
            if val is not None and (not isinstance(val, str) or metric_value(key, val) != val):
                raise ValueError("Invalid numeric payload")
        if type(self.limitations) is not tuple or any(type(v) is not str or v not in LIMITATIONS for v in self.limitations):
            raise ValueError("Unknown limitation")
        if tuple(sorted(set(self.limitations))) != self.limitations:
            raise ValueError("Noncanonical limitations")
        limits = set(self.limitations)
        if (self.origin == Origin.FIXTURE) != ("fixture_not_market_data" in limits):
            raise ValueError("Fixture label must match origin")
        not_applicable = metric_not_applicable(self.kind, self.market_type)
        if ("not_applicable" in limits) != not_applicable:
            raise ValueError("Metric applicability must match market and kind")
        if not_applicable and (self.status != Status.UNAVAILABLE
                               or (limits & FAILURE_LIMITATIONS) != {"not_applicable"}):
            raise ValueError("Inapplicable metric must be unavailable, not failed")
        if self.status == Status.OK and limits & FAILURE_LIMITATIONS:
            raise ValueError("Usable observation cannot carry failure limitations")
        if (self.status == Status.STALE) != ("stale_observation" in limits):
            raise ValueError("Stale limitation must match status")
        if self.status != Status.UNAVAILABLE and limits & UNAVAILABLE_LIMITATIONS:
            raise ValueError("Unavailable reason conflicts with observation status")
        known = [v is not None for _, v in self.values]
        # A single observation cannot establish OI change; derive it separately from two entries.
        if self.kind == Kind.OPEN_INTEREST and dict(self.values)["oi_change_contracts"] is not None:
            raise ValueError("OI change requires two comparable evidence entries")
        required = [v is not None for k, v in self.values if k != "oi_change_contracts"]
        if observed is not None and self.kind in FRAME_SECONDS:
            if observed.microsecond or int(observed.timestamp()) % FRAME_SECONDS[self.kind]:
                raise ValueError("Unaligned candle close")
        stale = observed is not None and cutoff - observed > max_age(self.kind)
        if self.status == Status.UNAVAILABLE:
            if observed is not None or any(known) or not limits & (UNAVAILABLE_LIMITATIONS | {"not_applicable"}):
                raise ValueError("Unavailable data must be null with an applicable failure reason")
        elif observed is None or not any(known):
            raise ValueError("Usable evidence requires actual observation and data")
        elif self.status == Status.STALE:
            if not stale or "stale_observation" not in self.limitations:
                raise ValueError("Invalid stale status")
        elif stale:
            raise ValueError("Stale data marked usable")
        elif self.status == Status.OK and (not all(required) or "incomplete_input" in self.limitations):
            raise ValueError("Incomplete payload marked ok")
        elif self.status == Status.PARTIAL and all(required) and "incomplete_input" not in self.limitations:
            raise ValueError("Unexpected partial status")

    def to_dict(self) -> dict:
        return {"kind": self.kind.value, "status": self.status.value, "as_of_utc": self.as_of_utc,
                "cutoff_utc": self.cutoff_utc, "source": {"provider": "OKX", "url": "https://www.okx.com" + SOURCES[self.kind]},
                "instrument": self.instrument, "market_type": self.market_type.value,
                "origin": self.origin.value, "units": fields(self.kind, self.instrument, self.market_type),
                "data_version": VERSION, "payload": dict(self.values), "limitations": list(self.limitations)}

    @property
    def content_hash(self) -> str:
        return hashlib.sha256(canonical(self.to_dict()).encode("ascii")).hexdigest()


def metric_value(key: str, value: object) -> str | None:
    if key in {"last", "close", "funding_interval_seconds"}:
        result = numeric(value, positive=True, maximum=86400 if key == "funding_interval_seconds" else None)
        if key == "funding_interval_seconds" and result is not None:
            interval = Decimal(result)
            if interval != interval.to_integral_value():
                return None
        return result
    if key == "rsi":
        return numeric(value, nonnegative=True, maximum=100)
    return numeric(value, nonnegative=key not in {"funding_rate", "macd_histogram", "oi_change_contracts"})


def max_age(kind: Kind) -> timedelta:
    # Proposed offline freshness parameters, not approved production limits.
    return timedelta(seconds=FRAME_SECONDS[kind] + 300 if kind in FRAME_SECONDS else 300)


def envelope(kind: Kind, inst: str, market: Market, origin: Origin, cutoff: datetime,
             observed: datetime | None, values: dict, limitations=()) -> ToolEnvelope:
    cutoff = utc(cutoff)
    instrument(inst, market)
    limits = set(limitations)
    if origin == Origin.FIXTURE:
        limits.add("fixture_not_market_data")
    cleaned = {k: metric_value(k, values.get(k)) for k in fields(kind, inst, market)}
    not_applicable = metric_not_applicable(kind, market)
    if not_applicable:
        # A spot derivative metric is absent by definition, not a failed observation.
        limits.add("not_applicable")
        observed = None
    if observed is not None:
        observed = utc(observed)
        if observed > cutoff:
            limits.add("future_observation")
            observed = None
        elif kind in FRAME_SECONDS and (observed.microsecond or int(observed.timestamp()) % FRAME_SECONDS[kind]):
            observed = None
    if kind == Kind.OPEN_INTEREST:
        cleaned["oi_change_contracts"] = None
    if observed is None or not any(v is not None for v in cleaned.values()):
        status = Status.UNAVAILABLE
        cleaned = dict.fromkeys(cleaned)
        observed = None
        if not not_applicable:
            limits.add("missing_or_invalid")
    elif cutoff - observed > max_age(kind):
        status = Status.STALE
        limits.add("stale_observation")
    elif any(v is None for k, v in cleaned.items() if k != "oi_change_contracts") or "incomplete_input" in limits:
        status = Status.PARTIAL
        limits.add("incomplete_input")
    else:
        status = Status.OK
    return ToolEnvelope(kind, inst, market, origin, status, timestamp(observed) if observed else None,
                        timestamp(cutoff), tuple(sorted(cleaned.items())), tuple(sorted(limits)))
