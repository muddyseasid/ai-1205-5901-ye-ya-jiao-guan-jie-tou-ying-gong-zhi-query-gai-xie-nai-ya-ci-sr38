"""Public contracts for numerically stable coupling scoring and OOD rejection."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class CandidateMatchScore:
    """Scored candidate hydraulic coupling/hose match with calibrated probability.

    ``same_dash`` / ``pressure_ok`` are nullable: ``None`` means the dimension was not
    decidable for this query. They drive the ranking tiers so that, all else equal, a
    same-bore part outranks a cross-bore one and a pressure-adequate part outranks an
    inadequate one without distorting the underlying probability scores.
    """

    candidate_id: str
    raw_logit: float
    probability: float
    rank: int
    metadata: dict[str, Any] = field(default_factory=dict)
    same_dash: bool | None = None
    pressure_ok: bool | None = None
    dash: str | None = None
    working_mpa: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "candidate_id": self.candidate_id,
            "raw_logit": round(self.raw_logit, 4),
            "probability": round(self.probability, 8),
            "rank": self.rank,
            "same_dash": self.same_dash,
            "pressure_ok": self.pressure_ok,
            "dash": self.dash,
            "working_mpa": round(self.working_mpa, 4) if self.working_mpa is not None else None,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class CouplingScoreResult:
    """Output of shifted LogSumExp/Softmax scoring and Helmholtz free-energy OOD check."""

    decision: str
    is_ood: bool
    free_energy: float
    logsumexp: float
    max_logit: float
    probability_sum_decimal: str
    decimal_sum_ok: bool
    ood_reason: str | None
    candidates: tuple[CandidateMatchScore, ...]
    query_dash: str | None = None
    required_mpa: float | None = None
    pressure_edition_id: str | None = None
    pressure_config_hash: str | None = None
    ranking_notes: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "decision": self.decision,
            "is_ood": self.is_ood,
            "free_energy": round(self.free_energy, 6),
            "logsumexp": round(self.logsumexp, 6),
            "max_logit": round(self.max_logit, 4),
            "probability_sum_decimal": self.probability_sum_decimal,
            "decimal_sum_ok": self.decimal_sum_ok,
            "ood_reason": self.ood_reason,
            "query_dash": self.query_dash,
            "required_mpa": round(self.required_mpa, 4) if self.required_mpa is not None else None,
            "pressure_edition_id": self.pressure_edition_id,
            "pressure_config_hash": self.pressure_config_hash,
            "ranking_notes": self.ranking_notes,
            "candidates": [item.to_dict() for item in self.candidates],
        }
