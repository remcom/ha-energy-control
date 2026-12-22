"""PV inverter curtailment (pure helpers)."""

from __future__ import annotations

from ..const import PV_UNIT_PERCENT

TARGET_IMPORT_W = 50.0  # aim for a small import so we never export at a negative price


def curtail_limit_w(
    *,
    max_w: float,
    pv_power_w: float | None,
    grid_power_w: float | None,
    fallback_w: float,
    export_limit_w: float = 0.0,
    extra_w: float = 0.0,
) -> float:
    """PV limit (W) that keeps grid export at or below ``export_limit_w``.

    When ``export_limit_w`` is zero (negative-price curtailment), feedback aims
    for a small import so we never export. With a nonzero export cap (positive
    prices), feedback targets ``-export_limit_w`` so permitted exports continue.
    ``extra_w`` is PV the battery could take on top of the current balance.
    """
    target_grid_w = TARGET_IMPORT_W if export_limit_w <= 0 else -export_limit_w
    if pv_power_w is not None and grid_power_w is not None:
        limit = pv_power_w + grid_power_w - target_grid_w + extra_w
    else:
        limit = fallback_w
    return max(0.0, min(max_w, limit))


def to_entity_value(limit_w: float, unit: str, max_w: float) -> float:
    """Convert W to the limiter entity's unit."""
    if unit == PV_UNIT_PERCENT:
        return round(100.0 * limit_w / max_w, 1) if max_w else 0.0
    return round(limit_w)


def from_entity_value(value: float, unit: str, max_w: float) -> float:
    """Convert the limiter entity's value to W."""
    if unit == PV_UNIT_PERCENT:
        return value * max_w / 100.0
    return value
