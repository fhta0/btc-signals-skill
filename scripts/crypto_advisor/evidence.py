"""Immutable run-scoped public/fixture Evidence Ledger and claim validation."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal, localcontext
import hashlib
from itertools import combinations, islice
import re

from .contracts import (FAILURE_LIMITATIONS, Kind, Market, Origin, Status, ToolEnvelope,
                        canonical, metric_not_applicable, numeric, timestamp, utc)


@dataclass(frozen=True, slots=True)
class Evidence:
    evidence_id: str
    envelope: ToolEnvelope
    run_id: str | None = None

    def __post_init__(self):
        if (not isinstance(self.envelope, ToolEnvelope)
                or not isinstance(self.run_id, str)
                or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", self.run_id)
                or not isinstance(self.evidence_id, str)
                or self.evidence_id != _id(self.run_id, self.envelope)):
            raise ValueError("Evidence must be bound to a valid run and content hash")

    def as_dict(self) -> dict:
        return {"evidence_id": self.evidence_id, "content_hash": self.envelope.content_hash,
                "trust_level": "synthetic" if self.envelope.origin == Origin.FIXTURE else "exchange_reported",
                **self.envelope.to_dict()}


@dataclass(frozen=True, slots=True)
class Claim:
    evidence_id: str
    field: str
    value: str
    unit: str
    as_of_utc: str
    instrument: str
    market_type: Market


@dataclass(frozen=True, slots=True)
class EvidenceLedger:
    """No model write API; only Python constructs a sealed tuple for each run.

    This phase has no private-evidence ingestion or external projection permission.
    """
    run_id: str
    cutoff_utc: str
    origin: Origin
    entries: tuple[Evidence, ...]

    def __post_init__(self):
        if not isinstance(self.run_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", self.run_id):
            raise ValueError("Use an opaque non-identifying run ID")
        if timestamp(self.cutoff_utc) != self.cutoff_utc or not isinstance(self.origin, Origin):
            raise ValueError("Invalid ledger metadata")
        if type(self.entries) is not tuple or len(self.entries) > 64:
            raise ValueError("Immutable bounded ledger required")
        seen = set()
        for entry in self.entries:
            if not isinstance(entry, Evidence) or not isinstance(entry.envelope, ToolEnvelope):
                raise ValueError("Invalid evidence")
            item = entry.envelope
            if item.cutoff_utc != self.cutoff_utc or item.origin != self.origin:
                raise ValueError("Mixed cutoff or fixture/live origin")
            if entry.run_id != self.run_id or entry.evidence_id != _id(self.run_id, item) or entry.evidence_id in seen:
                raise ValueError("Invalid or duplicate evidence ID")
            seen.add(entry.evidence_id)

    @classmethod
    def seal(cls, run_id, cutoff, origin, items):
        if not isinstance(run_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", run_id):
            raise ValueError("Use an opaque non-identifying run ID")
        bounded = tuple(islice(items, 65))
        if len(bounded) > 64 or not all(isinstance(e, ToolEnvelope) for e in bounded):
            raise ValueError("Invalid or oversized evidence collection")
        return cls(run_id, timestamp(cutoff), origin, tuple(Evidence(_id(run_id, e), e, run_id) for e in bounded))

    def public_view(self) -> tuple[dict, ...]:
        """Fresh allowlisted copies; no account data, raw responses or free text."""
        return tuple(entry.as_dict() for entry in self.entries)

    def verify_claim(self, claim: Claim) -> bool:
        if not isinstance(claim, Claim) or not isinstance(claim.market_type, Market):
            return False
        if not all(isinstance(v, str) for v in (claim.evidence_id, claim.field, claim.value,
                                                claim.unit, claim.as_of_utc, claim.instrument)):
            return False
        for entry in self.entries:
            item = entry.envelope
            if entry.evidence_id != claim.evidence_id:
                continue
            payload = item.to_dict()
            return (item.status == Status.OK and not FAILURE_LIMITATIONS.intersection(item.limitations)
                    and item.as_of_utc == claim.as_of_utc
                    and item.instrument == claim.instrument and item.market_type == claim.market_type
                    and claim.field in payload["payload"] and payload["payload"][claim.field] is not None
                    and payload["payload"][claim.field] == claim.value
                    and payload["units"][claim.field] == claim.unit)
        return False


def _id(run_id: str, item: ToolEnvelope) -> str:
    return hashlib.sha256(canonical([run_id, item.content_hash]).encode("ascii")).hexdigest()


def compare_open_interest(prior: Evidence, current: Evidence) -> dict:
    """Comparable exchange OI change only; no historical interpolation or cross-unit math."""
    unavailable = {"status": "unavailable", "change_contracts": None, "window_seconds": None}
    if not isinstance(prior, Evidence) or not isinstance(current, Evidence):
        return unavailable
    # Check run-bound IDs again at this boundary; a bare/forged Evidence is not usable.
    try:
        prior.__post_init__()
        current.__post_init__()
    except (ValueError, TypeError, AttributeError):
        return unavailable
    a, b = prior.envelope, current.envelope
    if (a.kind != Kind.OPEN_INTEREST or b.kind != Kind.OPEN_INTEREST
            or a.instrument != b.instrument or a.market_type != b.market_type
            or a.origin != b.origin or a.status != Status.OK or b.status != Status.OK):
        return unavailable
    window = utc(b.as_of_utc) - utc(a.as_of_utc)
    if not timedelta(0) < window <= timedelta(hours=2) or utc(a.cutoff_utc) > utc(b.cutoff_utc):
        return unavailable
    with localcontext() as ctx:
        ctx.prec = 160
        change = numeric(Decimal(dict(b.values)["oi_contracts"]) - Decimal(dict(a.values)["oi_contracts"]))
    if change is None:
        return unavailable
    return {"status": "ok", "change_contracts": change, "unit": "contracts",
            "window_seconds": window.total_seconds(), "from_evidence_id": prior.evidence_id,
            "to_evidence_id": current.evidence_id, "instrument": b.instrument}


def publication_gate(ledger: EvidenceLedger, claims: tuple[Claim, ...]) -> str:
    """Contract validation only: never authorize incremental risk or trading in V2.2a."""
    if not isinstance(ledger, EvidenceLedger) or not isinstance(claims, tuple) or not claims or len(claims) > 256:
        return "wait_for_data"
    if not all(ledger.verify_claim(claim) for claim in claims):
        return "wait_for_data"
    # Only genuine spot derivative non-applicability is exempt from completeness.
    for entry in ledger.entries:
        item = entry.envelope
        failures = FAILURE_LIMITATIONS.intersection(item.limitations)
        exempt = (metric_not_applicable(item.kind, item.market_type)
                  and item.status == Status.UNAVAILABLE and failures == {"not_applicable"})
        if not exempt and (item.status != Status.OK or failures):
            return "wait_for_data"
    from .data_quality import comparable_tickers, compare_prices
    tickers = [entry.envelope for entry in ledger.entries if entry.envelope.kind == Kind.TICKER]
    if any(compare_prices(a, b)["status"] != "within_offline_threshold"
           for a, b in combinations(tickers, 2) if comparable_tickers(a, b)):
        return "wait_for_data"
    return "research_only"
