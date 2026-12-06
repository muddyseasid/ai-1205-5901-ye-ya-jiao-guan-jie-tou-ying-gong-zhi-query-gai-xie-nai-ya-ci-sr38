"""Public service for crimp synonym graph compilation, rewrite trees, and cache invalidation."""

from __future__ import annotations

from typing import Any, Mapping

from hydraulic_hose_query.hose_fitting_lexer.contracts import LexerSpanResult
from hydraulic_hose_query.pressure_class_norm.contracts import PressureTableSnapshot
from hydraulic_hose_query.pressure_class_norm.service import PressureClassNormService
from hydraulic_hose_query.pressure_class_norm.pressure_mapper import canonicalize_series_name

from .contracts import RewriteTreeResult, SynonymEdge
from .crimp_graph import (
    CompiledSynonymDag,
    annotate_block_receipts,
    compile_cycle_free_dag,
    constrained_beam_rewrite,
)


class StaleEditionError(RuntimeError):
    """Raised when a rewrite request encounters an invalidated or mismatched dictionary config_hash."""


class CrimpSyngraphService:
    """Maintains a versioned cycle-free synonym DAG and executes pressure-guarded query rewrites."""

    def __init__(
        self,
        synonym_edges: list[dict[str, Any]] | list[SynonymEdge],
        edition_id: str,
        config_hash: str,
        pressure_service: PressureClassNormService | None = None,
        beam_width: int = 6,
        max_depth: int = 3,
    ) -> None:
        self._pressure_service = pressure_service or PressureClassNormService()
        self._beam_width = beam_width
        self._max_depth = max_depth
        self._compiled_cache: dict[str, CompiledSynonymDag] = {}
        self._active_edition_id = edition_id
        self._active_config_hash = config_hash
        self._compile_and_cache(synonym_edges, edition_id, config_hash)

    @property
    def active_edition_id(self) -> str:
        return self._active_edition_id

    @property
    def active_config_hash(self) -> str:
        return self._active_config_hash

    @property
    def cache_size(self) -> int:
        return len(self._compiled_cache)

    def invalidate_edition(
        self,
        edition_id: str,
        config_hash: str,
        synonym_edges: list[dict[str, Any]] | list[SynonymEdge] | None = None,
        pressure_overrides: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> None:
        """Clear stale compiled graph cache and compile the newly activated dictionary edition.

        The pressure table is switched in the same call so the re-compiled graph's episode
        ratings and the per-query bore ratings always come from one pressure edition.
        """
        self._compiled_cache.clear()
        self._active_edition_id = edition_id
        self._active_config_hash = config_hash
        if pressure_overrides is not None:
            self._pressure_service.invalidate_edition(
                edition_id=edition_id,
                config_hash=config_hash,
                pressure_table=pressure_overrides,
            )
        elif self._pressure_service.active_config_hash != config_hash:
            self._pressure_service.invalidate_edition(edition_id=edition_id, config_hash=config_hash)
        if synonym_edges is not None:
            self._compile_and_cache(synonym_edges, edition_id, config_hash)

    def _snapshot(self) -> PressureTableSnapshot:
        snapshot = self._pressure_service.snapshot()
        if snapshot.edition_id != self._active_edition_id or snapshot.config_hash != self._active_config_hash:
            # The pressure table lags the active edition; bind it now so this call is single-version.
            self._pressure_service.invalidate_edition(self._active_edition_id, self._active_config_hash)
            snapshot = self._pressure_service.snapshot()
        return snapshot

    def _dash_rating(self, snapshot: PressureTableSnapshot, query_dash: str, node: str) -> tuple[float | None, bool]:
        """Return (bore-rated MPa, is_known_series_missing_bore) for a rewrite node."""
        canon = canonicalize_series_name(node)
        if not snapshot.is_series(node):
            return None, False  # thread/alias: not pressure-rated, not "missing spec"
        mpa = snapshot.lookup_mpa(canon, query_dash)
        if mpa is None:
            return None, True
        return mpa, False

    def _coerce_edges(
        self,
        raw_edges: list[dict[str, Any]] | list[SynonymEdge],
        snapshot: PressureTableSnapshot,
    ) -> list[SynonymEdge]:
        edges: list[SynonymEdge] = []
        for item in raw_edges:
            if isinstance(item, SynonymEdge):
                edges.append(item)
            else:
                src = str(item["src"])
                dst = str(item["dst"])
                # Episode-level edge ratings stay coarse (highest rated bore) purely for
                # graph topology; per-query guarding re-reads them at the queried bore.
                src_mpa = float(
                    item.get("src_mpa") or self._edge_series_mpa(snapshot, src) or 0.0
                )
                dst_mpa = float(
                    item.get("dst_mpa") or self._edge_series_mpa(snapshot, dst) or 0.0
                )
                edges.append(
                    SynonymEdge(
                        src=src,
                        dst=dst,
                        relation=str(item.get("relation", "SYNONYM")),
                        weight=float(item.get("weight", 0.9)),
                        src_mpa=src_mpa,
                        dst_mpa=dst_mpa,
                    )
                )
        return edges

    @staticmethod
    def _edge_series_mpa(snapshot: PressureTableSnapshot, node: str) -> float | None:
        canon = canonicalize_series_name(node)
        entry = snapshot.table.get(canon)
        if entry is None:
            return None
        mpa_map = entry.get("working_mpa", {})
        if isinstance(mpa_map, Mapping) and mpa_map:
            return max(float(v) for v in mpa_map.values())
        return None

    def _compile_and_cache(
        self,
        raw_edges: list[dict[str, Any]] | list[SynonymEdge],
        edition_id: str,
        config_hash: str,
    ) -> CompiledSynonymDag:
        snapshot = self._snapshot()
        edges = self._coerce_edges(raw_edges, snapshot)
        dag = compile_cycle_free_dag(edges, edition_id=edition_id, config_hash=config_hash)
        self._compiled_cache[config_hash] = dag
        return dag

    def rewrite_from_lexer(
        self,
        lexer_result: LexerSpanResult,
        required_mpa: float = 0.0,
        expected_config_hash: str | None = None,
        pressure_snapshot: PressureTableSnapshot | None = None,
    ) -> RewriteTreeResult:
        root_terms = list(lexer_result.detected_series) + list(lexer_result.detected_threads)
        return self.expand_terms(
            root_terms=root_terms,
            required_mpa=required_mpa,
            expected_config_hash=expected_config_hash,
            query_dash=lexer_result.detected_dash,
            pressure_snapshot=pressure_snapshot,
        )

    def expand_terms(
        self,
        root_terms: list[str] | tuple[str, ...],
        required_mpa: float = 0.0,
        expected_config_hash: str | None = None,
        query_dash: str | None = None,
        pressure_snapshot: PressureTableSnapshot | None = None,
    ) -> RewriteTreeResult:
        if expected_config_hash is not None and expected_config_hash != self._active_config_hash:
            raise StaleEditionError(
                f"Expected config_hash {expected_config_hash} does not match active {self._active_config_hash}"
            )
        dag = self._compiled_cache.get(self._active_config_hash)
        if dag is None:
            raise StaleEditionError(
                f"No compiled synonym DAG cached for active config_hash {self._active_config_hash}"
            )
        snapshot = pressure_snapshot or self._snapshot()
        dash_key = _normalize_dash(query_dash) if query_dash else None

        inferred_mpa = required_mpa
        if inferred_mpa <= 0.0:
            for term in root_terms:
                term_mpa = (
                    snapshot.lookup_mpa(term, dash_key)
                    if dash_key
                    else self._edge_series_mpa(snapshot, term)
                )
                if term_mpa is not None:
                    inferred_mpa = max(inferred_mpa, term_mpa)

        branches, blocked = constrained_beam_rewrite(
            dag=dag,
            root_terms=list(root_terms),
            required_mpa=inferred_mpa,
            beam_width=self._beam_width,
            max_depth=self._max_depth,
            query_dash=dash_key,
            resolve_dash_mpa=(
                (lambda bore, node: self._dash_rating(snapshot, bore, node)) if dash_key else None
            ),
        )
        branches = _order_branches(branches)
        blocked = annotate_block_receipts(list(blocked), dag.edition_id, dag.config_hash)
        return RewriteTreeResult(
            edition_id=dag.edition_id,
            config_hash=dag.config_hash,
            root_terms=tuple(root_terms),
            required_mpa=inferred_mpa,
            branches=branches,
            blocked_downrates=blocked,
            broken_cycles=dag.broken_cycles,
            metadata={
                "beam_width": self._beam_width,
                "max_depth": self._max_depth,
                "pressure_edition_id": snapshot.edition_id,
                "pressure_config_hash": snapshot.config_hash,
                "query_dash": dash_key,
            },
            query_dash=dash_key,
        )


def _normalize_dash(dash: str) -> str:
    return str(dash).strip().lstrip("-").zfill(2)


def _order_branches(branches: tuple[Any, ...]) -> tuple[Any, ...]:
    """Order same-bore substitutes ahead of cross-bore emergency clues, then by score."""
    return tuple(
        sorted(
            branches,
            key=lambda b: (
                0 if getattr(b, "match_kind", "SAME_DASH") == "SAME_DASH" else 1,
                -b.cumulative_score,
                len(b.path),
                b.path,
            ),
        )
    )
