"""Provider-neutral offline adapter seam; no live provider, prompts or paid calls."""
from dataclasses import dataclass
from decimal import Decimal
from typing import Protocol

from .contracts import Origin
from .evidence import Claim, EvidenceLedger, publication_gate


@dataclass(frozen=True, slots=True)
class ModelResult:
    model_version: str
    decision_status: str
    claims: tuple[Claim, ...]
    input_tokens: int
    output_tokens: int
    cost_usd: Decimal


class ModelAdapter(Protocol):
    """V2.2b implements provider/schema/timeouts/cost reservations after approval."""

    def evaluate(self, ledger: EvidenceLedger) -> ModelResult: ...


class OfflineMockAdapter:
    """Deterministic fixture model: no HTTP, no account, no budget consumption."""

    def evaluate(self, ledger: EvidenceLedger) -> ModelResult:
        if not isinstance(ledger, EvidenceLedger) or ledger.origin != Origin.FIXTURE:
            raise ValueError("Mock adapter accepts labeled fixtures only")
        claims = []
        for e in ledger.entries:
            data = e.envelope.to_dict()
            for field, value in data["payload"].items():
                if value is not None and data["status"] == "ok":
                    claims.append(Claim(e.evidence_id, field, value, data["units"][field],
                                        data["as_of_utc"], e.envelope.instrument, e.envelope.market_type))
        claims = tuple(claims)
        return ModelResult("offline-mock-v1", publication_gate(ledger, claims), claims, 0, 0, Decimal(0))


@dataclass(frozen=True, slots=True)
class ModelPolicy:
    external_budget_usd: Decimal = Decimal(0)
    allow_external_portfolio_summary: bool = False

    def __post_init__(self):
        # Phase A intentionally cannot be activated by configuration or environment.
        if (type(self.external_budget_usd) is not Decimal or not self.external_budget_usd.is_finite()
                or self.external_budget_usd != Decimal(0) or self.allow_external_portfolio_summary is not False):
            raise ValueError("External model and private summary authorization are disabled in V2.2a")

    def run_fixture(self, ledger: EvidenceLedger) -> ModelResult:
        return OfflineMockAdapter().evaluate(ledger)
