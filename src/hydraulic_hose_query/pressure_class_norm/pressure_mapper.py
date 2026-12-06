"""Pressure unit conversion (MPa/PSI/bar) and EN853/EN856/SAE100R 4:1 burst safety mapping."""

from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Mapping

from .contracts import PressureEnvelope, SeriesSpec, build_pressure_snapshot

PSI_TO_MPA = Decimal("0.006894757")
BAR_TO_MPA = Decimal("0.1")
MPA_TO_PSI = Decimal("145.03773773")
MPA_TO_BAR = Decimal("10.0")
DEFAULT_BURST_RATIO = 4.0

STANDARD_ALIAS_MAP = {
    "SAE100R1AT": "EN853_1SN",
    "SAE100R2AT": "EN853_2SN",
    "SAE100R12": "EN856_4SP",
    "SAE100R13": "EN856_4SH",
    "EN853_1SN": "EN853_1SN",
    "EN853_2SN": "EN853_2SN",
    "EN856_4SP": "EN856_4SP",
    "EN856_4SH": "EN856_4SH",
}

SERIES_PRESSURE_TABLE: dict[str, dict[str, object]] = {
    "EN853_1SN": {
        "sae_alias": "SAE100R1AT",
        "min_impulse_cycles": 150000,
        "burst_ratio": 4.0,
        "working_mpa": {"04": 22.5, "06": 18.0, "08": 16.0, "10": 13.0, "12": 10.5, "16": 8.8, "20": 6.3},
    },
    "EN853_2SN": {
        "sae_alias": "SAE100R2AT",
        "min_impulse_cycles": 200000,
        "burst_ratio": 4.0,
        "working_mpa": {"04": 40.0, "06": 33.0, "08": 27.5, "10": 25.0, "12": 21.5, "16": 16.5, "20": 12.5},
    },
    "EN856_4SP": {
        "sae_alias": "SAE100R12",
        "min_impulse_cycles": 400000,
        "burst_ratio": 4.0,
        "working_mpa": {"06": 45.0, "08": 41.5, "10": 35.0, "12": 35.0, "16": 28.0, "20": 21.0},
    },
    "EN856_4SH": {
        "sae_alias": "SAE100R13",
        "min_impulse_cycles": 500000,
        "burst_ratio": 4.0,
        "working_mpa": {"12": 42.0, "16": 38.0, "20": 32.5},
    },
}


def canonicalize_series_name(series: str) -> str:
    cleaned = series.strip().upper().replace("-", "_").replace(" ", "_")
    return STANDARD_ALIAS_MAP.get(cleaned, cleaned)


def normalize_pressure_table(
    raw_table: Mapping[str, Mapping[str, Any]] | None,
    edition_id: str,
    config_hash: str,
):
    """Normalize an edition-supplied pressure table into a query-pinned snapshot.

    When an edition ships its own table, it is authoritative as a whole: series absent from
    the edition are absent from the snapshot, so a hot-swap can never leak the built-in table.
    Both the config-style ``working_mpa_by_dash`` and the runtime ``working_mpa`` key are read.
    """
    if raw_table is None:
        source: Mapping[str, Mapping[str, Any]] = SERIES_PRESSURE_TABLE
    else:
        source = raw_table

    normalized: dict[str, dict[str, Any]] = {}
    for series, entry in source.items():
        if not isinstance(entry, Mapping):
            continue
        canon = canonicalize_series_name(str(series))
        mpa_map = entry.get("working_mpa")
        if mpa_map is None:
            mpa_map = entry.get("working_mpa_by_dash", {})
        if not isinstance(mpa_map, Mapping):
            mpa_map = {}
        normalized[canon] = {
            "sae_alias": str(entry.get("sae_alias", canon)),
            "min_impulse_cycles": int(entry.get("min_impulse_cycles", 200000)),
            "burst_ratio": float(entry.get("burst_ratio", DEFAULT_BURST_RATIO)),
            "working_mpa": {str(dash): float(mpa) for dash, mpa in mpa_map.items()},
        }
    return build_pressure_snapshot(edition_id=edition_id, config_hash=config_hash, table=normalized)


def convert_to_envelope(value: float, unit: str, burst_ratio: float = DEFAULT_BURST_RATIO) -> PressureEnvelope:
    """Convert MPa, PSI, or bar to a unified PressureEnvelope with 4:1 burst safety floor."""
    if value <= 0:
        raise ValueError(f"Pressure must be positive, got {value}")
    if burst_ratio < 4.0:
        raise ValueError(f"Burst safety ratio must be >= 4.0, got {burst_ratio}")

    dec_val = Decimal(str(value))
    norm_unit = unit.strip().upper()
    if norm_unit == "MPA":
        mpa = dec_val
        canon_unit = "MPa"
    elif norm_unit == "PSI":
        mpa = dec_val * PSI_TO_MPA
        canon_unit = "PSI"
    elif norm_unit == "BAR":
        mpa = dec_val * BAR_TO_MPA
        canon_unit = "bar"
    else:
        raise ValueError(f"Unsupported pressure unit: {unit}")

    mpa_q = float(mpa.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP))
    bar_q = float((mpa * MPA_TO_BAR).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
    psi_q = float((mpa * MPA_TO_PSI).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP))
    burst_q = float((mpa * Decimal(str(burst_ratio))).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP))

    return PressureEnvelope(
        working_mpa=mpa_q,
        working_bar=bar_q,
        working_psi=psi_q,
        required_burst_mpa=burst_q,
        source_unit=canon_unit,
        source_value=value,
    )


def lookup_series_spec(
    series: str,
    dash: str = "12",
    overrides: Mapping[str, Mapping[str, Any]] | None = None,
) -> SeriesSpec | None:
    canon = canonicalize_series_name(series)
    raw_entry = (overrides if overrides else SERIES_PRESSURE_TABLE).get(canon)
    if raw_entry is None:
        return None
    entry: dict[str, Any] = dict(raw_entry)
    mpa_map = entry.get("working_mpa")
    if mpa_map is None:
        mpa_map = entry.get("working_mpa_by_dash", {})
    if not isinstance(mpa_map, dict):
        return None
    dash_key = normalize_dash(dash)
    if dash_key not in mpa_map:
        return None
    working_mpa = float(mpa_map[dash_key])
    ratio = float(entry.get("burst_ratio", DEFAULT_BURST_RATIO))
    cycles = int(entry.get("min_impulse_cycles", 200000))
    sae_alias = str(entry.get("sae_alias", canon))
    return SeriesSpec(
        series=canon,
        dash=dash_key,
        working_mpa=working_mpa,
        burst_mpa=round(working_mpa * ratio, 4),
        burst_ratio=ratio,
        min_impulse_cycles=cycles,
        sae_alias=sae_alias,
    )


def normalize_dash(dash: str) -> str:
    """Normalize a dash size string to its two-digit table key (``-12`` / ``12`` -> ``12``)."""
    return str(dash).strip().lstrip("-").zfill(2)


def infer_min_compliant_series(
    required_working_mpa: float,
    dash: str = "12",
    table: Mapping[str, Mapping[str, Any]] | None = None,
) -> list[SeriesSpec]:
    """Return all standard series at the given dash size that satisfy working_mpa >= required."""
    source = table if table is not None else SERIES_PRESSURE_TABLE
    matches: list[SeriesSpec] = []
    for series_name in source:
        spec = lookup_series_spec(series_name, dash=dash, overrides=source)
        if spec is not None and spec.working_mpa >= required_working_mpa:
            matches.append(spec)
    matches.sort(key=lambda item: (item.working_mpa, item.min_impulse_cycles))
    return matches
