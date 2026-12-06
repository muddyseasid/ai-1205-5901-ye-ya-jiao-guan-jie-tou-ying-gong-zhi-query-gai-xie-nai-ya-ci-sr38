"""Public data contracts for hydraulic hose working/burst pressure normalization."""

from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Mapping


@dataclass(frozen=True)
class PressureTableSnapshot:
    """Immutable, edition-bound pressure table captured once per query.

    A single query must read every working-pressure value from one snapshot so that a
    dictionary edition deploy/rollback can never mix two pressure tables mid-query.
    """

    edition_id: str
    config_hash: str
    table: Mapping[str, Mapping[str, Any]]

    def is_series(self, node: str) -> bool:
        """Return True when ``node`` names a hose series present in this pressure edition."""
        return _canonical_series(node) in self.table

    def lookup_mpa(self, series: str, dash: str | None) -> float | None:
        """Resolve a series working pressure at an exact dash size, or None if unspecified.

        Unlike the legacy ``resolve_series_mpa`` fallback, this never substitutes another
        dash size: a missing dash spec means the series cannot serve as a same-dash part.
        """
        if dash is None:
            return None
        key = _canonical_series(series)
        entry = self.table.get(key)
        if entry is None:
            return None
        dash_key = _normalize_dash(dash)
        mpa_map = entry.get("working_mpa")
        if not isinstance(mpa_map, Mapping) or dash_key not in mpa_map:
            return None
        return float(mpa_map[dash_key])

    def lookup_spec(self, series: str, dash: str) -> SeriesSpec | None:  # noqa: F821
        """Build a :class:`SeriesSpec` for an exact dash from this edition, or None."""
        key = _canonical_series(series)
        entry = self.table.get(key)
        if entry is None:
            return None
        dash_key = _normalize_dash(dash)
        working_mpa = self.lookup_mpa(key, dash_key)
        if working_mpa is None:
            return None
        ratio = float(entry.get("burst_ratio", 4.0))
        cycles = int(entry.get("min_impulse_cycles", 200000))
        return SeriesSpec(  # noqa: F821
            series=key,
            dash=dash_key,
            working_mpa=working_mpa,
            burst_mpa=round(working_mpa * ratio, 4),
            burst_ratio=ratio,
            min_impulse_cycles=cycles,
            sae_alias=str(entry.get("sae_alias", key)),
        )

    def has_dash_spec(self, series: str, dash: str | None) -> bool:
        """Return True when this edition lists a working pressure for series at dash."""
        return self.lookup_mpa(series, dash) is not None

    def dash_specs(self, series: str) -> tuple[str, ...]:
        """Return every dash size explicitly specified for a series in this edition."""
        entry = self.table.get(_canonical_series(series))
        if entry is None:
            return ()
        mpa_map = entry.get("working_mpa")
        if not isinstance(mpa_map, Mapping):
            return ()
        return tuple(sorted(str(dash) for dash in mpa_map))

    def to_dict(self) -> dict[str, Any]:
        return {
            "edition_id": self.edition_id,
            "config_hash": self.config_hash,
            "table": {name: _freeze_to_plain(entry) for name, entry in self.table.items()},
        }


def build_pressure_snapshot(
    edition_id: str,
    config_hash: str,
    table: Mapping[str, Mapping[str, Any]],
) -> PressureTableSnapshot:
    """Deep-freeze a normalized pressure table into an query-pinned snapshot."""
    frozen: dict[str, Mapping[str, Any]] = {}
    for series, entry in table.items():
        copied = dict(entry)
        for field_name, field_value in list(copied.items()):
            if isinstance(field_value, Mapping):
                copied[field_name] = MappingProxyType(dict(field_value))
        frozen[str(series)] = MappingProxyType(copied)
    return PressureTableSnapshot(
        edition_id=edition_id,
        config_hash=config_hash,
        table=MappingProxyType(frozen),
    )


def _canonical_series(series: str) -> str:
    # Deferred import keeps contracts free of a load-time cycle with pressure_mapper.
    from .pressure_mapper import canonicalize_series_name

    return canonicalize_series_name(series)


def _normalize_dash(dash: str) -> str:
    return str(dash).strip().lstrip("-").zfill(2)


def _freeze_to_plain(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(k): _freeze_to_plain(v) for k, v in value.items()}
    return value


@dataclass(frozen=True)
class SeriesSpec:
    """Standard hose series pressure profile for a given dash size."""

    series: str
    dash: str
    working_mpa: float
    burst_mpa: float
    burst_ratio: float
    min_impulse_cycles: int
    sae_alias: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "series": self.series,
            "dash": self.dash,
            "working_mpa": round(self.working_mpa, 4),
            "burst_mpa": round(self.burst_mpa, 4),
            "burst_ratio": round(self.burst_ratio, 2),
            "min_impulse_cycles": self.min_impulse_cycles,
            "sae_alias": self.sae_alias,
        }


@dataclass(frozen=True)
class PressureEnvelope:
    """Normalized pressure requirement expressed in MPa, bar, PSI and 4:1 burst floor."""

    working_mpa: float
    working_bar: float
    working_psi: float
    required_burst_mpa: float
    source_unit: str
    source_value: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "working_mpa": round(self.working_mpa, 4),
            "working_bar": round(self.working_bar, 2),
            "working_psi": round(self.working_psi, 1),
            "required_burst_mpa": round(self.required_burst_mpa, 4),
            "source_unit": self.source_unit,
            "source_value": self.source_value,
        }


@dataclass(frozen=True)
class PressureNormalizationResult:
    """Normalized pressure envelope and matched standard series profile."""

    requested_series: str | None
    canonical_series: str | None
    dash: str | None
    envelope: PressureEnvelope | None
    series_spec: SeriesSpec | None
    burst_ratio_ok: bool
    warnings: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "requested_series": self.requested_series,
            "canonical_series": self.canonical_series,
            "dash": self.dash,
            "envelope": self.envelope.to_dict() if self.envelope else None,
            "series_spec": self.series_spec.to_dict() if self.series_spec else None,
            "burst_ratio_ok": self.burst_ratio_ok,
            "warnings": list(self.warnings),
        }
