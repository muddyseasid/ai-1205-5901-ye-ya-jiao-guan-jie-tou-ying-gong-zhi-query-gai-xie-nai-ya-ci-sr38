"""Public service API for hydraulic pressure normalization and 4:1 burst verification."""

from __future__ import annotations

from typing import Any, Mapping

from .contracts import (
    PressureEnvelope,
    PressureNormalizationResult,
    PressureTableSnapshot,
    SeriesSpec,
)
from .pressure_mapper import (
    DEFAULT_BURST_RATIO,
    canonicalize_series_name,
    convert_to_envelope,
    infer_min_compliant_series,
    normalize_dash,
    normalize_pressure_table,
)

_EMPTY_TABLE: dict[str, Any] = {}


def _plain_table(snapshot: PressureTableSnapshot) -> dict[str, Any]:
    return snapshot.to_dict()["table"] if snapshot.table else _EMPTY_TABLE


class PressureClassNormService:
    """Normalizes working pressure units and resolves EN/SAE 4:1 burst pressure envelopes.

    A dictionary edition may hot-swap the whole pressure table via ``invalidate_edition``.
    Every query reads from a single :class:`PressureTableSnapshot` captured up front so a
    concurrent deploy/rollback cannot mix two pressure tables inside one query.
    """

    def __init__(
        self,
        pressure_overrides: Mapping[str, Mapping[str, Any]] | None = None,
        edition_id: str = "builtin",
        config_hash: str = "builtin",
    ) -> None:
        self._overrides = dict(pressure_overrides) if pressure_overrides is not None else None
        self._active_edition_id = edition_id
        self._active_config_hash = config_hash
        self._snapshot = self._build_snapshot()

    def _build_snapshot(self) -> PressureTableSnapshot:
        return normalize_pressure_table(self._overrides, self._active_edition_id, self._active_config_hash)

    @property
    def active_edition_id(self) -> str:
        return self._active_edition_id

    @property
    def active_config_hash(self) -> str:
        return self._active_config_hash

    def snapshot(self) -> PressureTableSnapshot:
        """Return the currently pinned pressure table for a query/subsystem snapshot."""
        return self._snapshot

    def invalidate_edition(
        self,
        edition_id: str,
        config_hash: str,
        pressure_table: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> None:
        """Atomically switch the pressure table to the newly activated dictionary edition."""
        self._active_edition_id = edition_id
        self._active_config_hash = config_hash
        if pressure_table is not None:
            self._overrides = dict(pressure_table)
        self._snapshot = self._build_snapshot()

    def normalize(
        self,
        series: str | None = None,
        dash: str | None = None,
        pressure_value: float | None = None,
        pressure_unit: str | None = None,
        snapshot: PressureTableSnapshot | None = None,
    ) -> PressureNormalizationResult:
        warnings: list[str] = []
        canon_series = canonicalize_series_name(series) if series else None
        resolved_dash = normalize_dash(dash) if dash else "12"
        snap = snapshot or self._snapshot
        spec: SeriesSpec | None = None
        if canon_series:
            spec = snap.lookup_spec(canon_series, resolved_dash)

        envelope: PressureEnvelope | None = None
        if pressure_value is not None and pressure_unit is not None:
            envelope = convert_to_envelope(pressure_value, pressure_unit, DEFAULT_BURST_RATIO)
        elif spec is not None:
            envelope = convert_to_envelope(spec.working_mpa, "MPa", spec.burst_ratio)

        burst_ratio_ok = True
        if spec is not None and envelope is not None:
            if spec.working_mpa + 1e-6 < envelope.working_mpa:
                burst_ratio_ok = False
                warnings.append(
                    f"Series {spec.series}-{spec.dash} rated {spec.working_mpa} MPa "
                    f"is below requested {envelope.working_mpa} MPa"
                )
            if spec.burst_mpa + 1e-6 < spec.working_mpa * 4.0:
                burst_ratio_ok = False
                warnings.append(f"Series {spec.series}-{spec.dash} violates 4:1 burst ratio")
        elif canon_series and spec is None:
            warnings.append(f"No pressure table entry for {canon_series} dash -{resolved_dash}")

        return PressureNormalizationResult(
            requested_series=series,
            canonical_series=canon_series,
            dash=resolved_dash,
            envelope=envelope,
            series_spec=spec,
            burst_ratio_ok=burst_ratio_ok,
            warnings=tuple(warnings),
        )

    def resolve_series_mpa(
        self,
        series: str,
        dash: str | None = None,
        snapshot: PressureTableSnapshot | None = None,
    ) -> float | None:
        """Resolve a series working pressure at the given dash from a pinned snapshot.

        Without an explicit dash, falls back to the series' highest rated dash (legacy
        behaviour used only for coarse downrate guarding, never for same-dash matching).
        """
        snap = snapshot or self._snapshot
        if dash is not None:
            return snap.lookup_mpa(series, dash)
        canon = canonicalize_series_name(series)
        entry = snap.table.get(canon)
        if entry is None:
            return None
        mpa_map = entry.get("working_mpa", {})
        if isinstance(mpa_map, Mapping) and mpa_map:
            return max(float(v) for v in mpa_map.values())
        return None

    def recommend_compliant_series(
        self,
        required_working_mpa: float,
        dash: str = "12",
        snapshot: PressureTableSnapshot | None = None,
    ) -> list[SeriesSpec]:
        snap = snapshot or self._snapshot
        return infer_min_compliant_series(
            required_working_mpa, dash=dash, table=_plain_table(snap)
        )

    @staticmethod
    def is_downrate(source_mpa: float, target_mpa: float, tolerance: float = 1e-6) -> bool:
        return target_mpa + tolerance < source_mpa
