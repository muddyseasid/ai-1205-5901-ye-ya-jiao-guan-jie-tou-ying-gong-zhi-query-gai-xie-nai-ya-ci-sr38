"""Public service for hydraulic coupling match scoring and free-energy OOD rejection."""

from __future__ import annotations

from typing import Any, Sequence

from hydraulic_hose_query.crimp_syngraph.contracts import RewriteTreeResult
from hydraulic_hose_query.hose_fitting_lexer.contracts import LexerSpanResult

from .contracts import CandidateMatchScore, CouplingScoreResult
from .coupling_scorer import (
    build_coupling_logits,
    compute_free_energy,
    stable_logsumexp_and_softmax,
)

# Ranking tier order (lower is better). A same-bore part always precedes a cross-bore
# part; within the same bore comparison, a pressure-adequate part precedes an inadequate
# one. Undecidable dimensions sit between the two so known-good beats unknown beats bad.
_SAME_TRUE, _SAME_NONE = 0, 2
_OK_TRUE, _OK_NONE = 0, 2


def _normalize_dash(dash: str | None) -> str | None:
    if dash is None:
        return None
    return str(dash).strip().lstrip("-").zfill(2)


class CouplingMatchScorerService:
    """Scores candidate hydraulic fittings via shifted LogSumExp/Softmax with OOD energy guard.

    Ranking is tiered: when catalog candidates differ only by dash size, the same-bore part
    ranks first; when they differ only by pressure rating, the part meeting the required working
    pressure ranks first. Tiered ordering never rewrites the calibrated probabilities, so the
    Softmax distribution still sums to exactly one.
    """

    def __init__(
        self,
        temperature: float = 1.0,
        ood_energy_threshold: float = -1.8,
        probability_sum_tolerance: str = "1e-9",
    ) -> None:
        self._temperature = temperature
        self._ood_energy_threshold = ood_energy_threshold
        self._tolerance = probability_sum_tolerance

    def score_raw_logits(
        self,
        candidate_ids: Sequence[str],
        logits: Sequence[float],
        has_hydraulic_anchor: bool = True,
        ood_energy_threshold: float | None = None,
        candidate_dash: Sequence[str | None] | None = None,
        candidate_mpa: Sequence[float | None] | None = None,
        query_dash: str | None = None,
        required_mpa: float | None = None,
        pressure_edition_id: str | None = None,
        pressure_config_hash: str | None = None,
    ) -> CouplingScoreResult:
        if len(candidate_ids) != len(logits):
            raise ValueError("candidate_ids and logits must have identical length")
        if not candidate_ids:
            raise ValueError("At least one candidate is required for scoring")
        if candidate_dash is not None and len(candidate_dash) != len(candidate_ids):
            raise ValueError("candidate_dash must align with candidate_ids")
        if candidate_mpa is not None and len(candidate_mpa) != len(candidate_ids):
            raise ValueError("candidate_mpa must align with candidate_ids")

        threshold = self._ood_energy_threshold if ood_energy_threshold is None else ood_energy_threshold
        lse, probs, dec_sum_str, sum_ok = stable_logsumexp_and_softmax(
            logits,
            temperature=self._temperature,
            tolerance=self._tolerance,
        )
        free_energy, _ = compute_free_energy(logits, temperature=self._temperature)
        max_logit = max(float(v) for v in logits)

        ood_reasons: list[str] = []
        if not has_hydraulic_anchor:
            ood_reasons.append("No hydraulic hose/thread/pressure lexical anchor detected")
        if free_energy > threshold:
            ood_reasons.append(
                f"Helmholtz free energy {free_energy:.4f} exceeds OOD threshold {threshold:.4f}"
            )

        is_ood = (not has_hydraulic_anchor) or (free_energy > threshold)
        if is_ood:
            return CouplingScoreResult(
                decision="REJECT_OOD",
                is_ood=True,
                free_energy=free_energy,
                logsumexp=lse,
                max_logit=max_logit,
                probability_sum_decimal=dec_sum_str,
                decimal_sum_ok=sum_ok,
                ood_reason="; ".join(ood_reasons),
                candidates=(),
                query_dash=_normalize_dash(query_dash),
                required_mpa=required_mpa,
                pressure_edition_id=pressure_edition_id,
                pressure_config_hash=pressure_config_hash,
            )

        dash_norm = _normalize_dash(query_dash)
        aligned_dash = list(candidate_dash) if candidate_dash is not None else [None] * len(candidate_ids)
        aligned_mpa = list(candidate_mpa) if candidate_mpa is not None else [None] * len(candidate_ids)

        rows: list[dict[str, Any]] = []
        for idx, cid in enumerate(candidate_ids):
            cand_dash = _normalize_dash(aligned_dash[idx]) if aligned_dash[idx] else None
            cand_mpa = aligned_mpa[idx]
            same_dash: bool | None = None
            if dash_norm is not None and cand_dash is not None:
                same_dash = cand_dash == dash_norm
            pressure_ok: bool | None = None
            if required_mpa is not None and cand_mpa is not None:
                pressure_ok = float(cand_mpa) + 1e-6 >= float(required_mpa)
            rows.append(
                {
                    "candidate_id": cid,
                    "logit": float(logits[idx]),
                    "prob": probs[idx],
                    "same_dash": same_dash,
                    "pressure_ok": pressure_ok,
                    "dash": cand_dash,
                    "mpa": float(cand_mpa) if cand_mpa is not None else None,
                }
            )

        def rank_key(row: dict[str, Any]) -> tuple:
            same_rank = (
                _SAME_TRUE if row["same_dash"] is True else (_SAME_NONE if row["same_dash"] is None else 3)
            )
            ok_rank = (
                _OK_TRUE if row["pressure_ok"] is True else (_OK_NONE if row["pressure_ok"] is None else 3)
            )
            return (same_rank, ok_rank, -row["prob"], -row["logit"], row["candidate_id"])

        ordered = sorted(rows, key=rank_key)
        ranked = tuple(
            CandidateMatchScore(
                candidate_id=row["candidate_id"],
                raw_logit=row["logit"],
                probability=row["prob"],
                rank=idx + 1,
                same_dash=row["same_dash"],
                pressure_ok=row["pressure_ok"],
                dash=row["dash"],
                working_mpa=row["mpa"],
            )
            for idx, row in enumerate(ordered)
        )
        notes = _describe_ranking(ranked, dash_norm, required_mpa)
        return CouplingScoreResult(
            decision="ACCEPT",
            is_ood=False,
            free_energy=free_energy,
            logsumexp=lse,
            max_logit=max_logit,
            probability_sum_decimal=dec_sum_str,
            decimal_sum_ok=sum_ok,
            ood_reason=None,
            candidates=ranked,
            query_dash=dash_norm,
            required_mpa=required_mpa,
            pressure_edition_id=pressure_edition_id,
            pressure_config_hash=pressure_config_hash,
            ranking_notes=notes,
        )

    def score_pipeline_candidates(
        self,
        lexer_result: LexerSpanResult,
        rewrite_result: RewriteTreeResult,
        catalog_items: Sequence[dict[str, Any]],
        override_logits: Sequence[float] | None = None,
        pressure_snapshot: Any | None = None,
        catalog_dash_index: dict[str, str] | None = None,
    ) -> CouplingScoreResult:
        branch_scores = [
            (branch.terminal_node, branch.cumulative_score)
            for branch in rewrite_result.branches
        ]
        candidate_ids, computed_logits = build_coupling_logits(
            has_hydraulic_anchor=lexer_result.has_hydraulic_anchor,
            detected_series=lexer_result.detected_series,
            detected_threads=lexer_result.detected_threads,
            branch_scores=branch_scores,
            catalog_items=catalog_items,
        )
        if override_logits is not None:
            if len(override_logits) != len(candidate_ids):
                candidate_ids = [f"CAND-{i + 1:02d}" for i in range(len(override_logits))]
            logits_to_use = list(override_logits)
        else:
            logits_to_use = computed_logits

        query_dash = rewrite_result.query_dash or lexer_result.detected_dash
        required_mpa = rewrite_result.required_mpa

        # Read every catalog candidate's bore/rating from one pinned pressure snapshot, so
        # ranking and rewrite share exactly one dictionary edition for this query. If the
        # edition rates this series at this bore it is authoritative over the catalog copy,
        # so a pressure-dictionary reissue reorders candidates without any catalog edit.
        dash_col: list[str | None] = []
        mpa_col: list[float | None] = []
        for item in catalog_items:
            dash = item.get("dash")
            if not dash and catalog_dash_index is not None:
                dash = catalog_dash_index.get(str(item.get("sku", "")))
            dash_str = str(dash) if dash else None
            series = str(item.get("series", "")) if item.get("series") else None
            mpa: float | None = None
            if pressure_snapshot is not None and series is not None and dash_str is not None:
                if pressure_snapshot.is_series(series):
                    mpa = pressure_snapshot.lookup_mpa(series, dash_str)
            if mpa is None and item.get("working_mpa") is not None:
                mpa = float(item["working_mpa"])
            dash_col.append(dash_str)
            mpa_col.append(mpa)
        if override_logits is not None and len(dash_col) != len(logits_to_use):
            dash_col = [None] * len(logits_to_use)
            mpa_col = [None] * len(logits_to_use)

        return self.score_raw_logits(
            candidate_ids=candidate_ids,
            logits=logits_to_use,
            has_hydraulic_anchor=lexer_result.has_hydraulic_anchor,
            candidate_dash=dash_col,
            candidate_mpa=mpa_col,
            query_dash=query_dash,
            required_mpa=required_mpa,
            pressure_edition_id=rewrite_result.metadata.get("pressure_edition_id"),
            pressure_config_hash=rewrite_result.metadata.get("pressure_config_hash"),
        )


def _describe_ranking(
    ranked: tuple[CandidateMatchScore, ...],
    query_dash: str | None,
    required_mpa: float | None,
) -> str:
    """Summarize which tiering rules actually influenced the ordering."""
    if not ranked:
        return "no candidates"
    notes: list[str] = []
    if query_dash is not None and any(item.same_dash is not None for item in ranked):
        if any(item.same_dash is False for item in ranked):
            notes.append(f"same-bore ({query_dash}) candidates ranked before cross-bore hints")
        else:
            notes.append(f"all candidates share bore {query_dash}")
    if required_mpa is not None and any(item.pressure_ok is not None for item in ranked):
        if any(item.pressure_ok is False for item in ranked):
            notes.append(f"rated >= {required_mpa:g} MPa candidates ranked before inadequate ones")
        else:
            notes.append(f"all candidates meet {required_mpa:g} MPa")
    return "; ".join(notes) if notes else "single-tier ordering by score"
