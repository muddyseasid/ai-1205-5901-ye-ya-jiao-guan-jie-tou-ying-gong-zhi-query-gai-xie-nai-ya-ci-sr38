"""M2: EN853/EN856/SAE100R working pressure unit normalization and 4:1 burst ratio mapping."""

from .contracts import (
    PressureEnvelope,
    PressureNormalizationResult,
    PressureTableSnapshot,
    SeriesSpec,
    build_pressure_snapshot,
)
from .pressure_mapper import normalize_pressure_table, normalize_dash
from .service import PressureClassNormService

__all__ = [
    "PressureClassNormService",
    "PressureEnvelope",
    "PressureNormalizationResult",
    "PressureTableSnapshot",
    "SeriesSpec",
    "build_pressure_snapshot",
    "normalize_dash",
    "normalize_pressure_table",
]
