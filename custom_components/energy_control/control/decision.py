"""What to do now: the plan, manual modes and overrides, guarded by live telemetry."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from homeassistant.core import HomeAssistant

from ..const import (
    CONF_DISCHARGE_EFF,
    CONF_IDLE_SETPOINT_W,
    CONF_MAX_CHARGE_W,
    CONF_MAX_DISCHARGE_W,
    CONF_MAX_EXPORT_W,
    CONF_MAX_IMPORT_W,
    CONF_SOC_ENTITY,
    SET_CURTAIL_NEGATIVE,
    SET_MAX_SOC,
    SET_MIN_SOC,
    STALE_PLAN_MINUTES,
    Mode,
)
from ..coordinator import EnergyControlCoordinator
from ..optimizer import Action, SlotPlan
from ..providers.telemetry import soc_reading
from .base import Limits


def limits_from(c: dict[str, Any]) -> Limits:
    """Static limits from config."""
    return Limits(
        idle_setpoint=float(c[CONF_IDLE_SETPOINT_W]),
        max_import=float(c[CONF_MAX_IMPORT_W]),
        max_export=float(c[CONF_MAX_EXPORT_W]),
        max_charge=float(c[CONF_MAX_CHARGE_W]),
        max_discharge=float(c[CONF_MAX_DISCHARGE_W]),
        discharge_efficiency=float(c[CONF_DISCHARGE_EFF]) / 100,
    )


def propose(coordinator: EnergyControlCoordinator, now: datetime) -> tuple[Action, SlotPlan | None, str]:
    """Action for `now`, the plan slot used (if any) and a status string."""
    mode = coordinator.mode
    override = coordinator.override
    if override is not None:
        if now < override.until:
            return override.action, None, "override"
        coordinator.override = None

    manual = {
        Mode.SELF_CONSUMPTION: Action.SELF_CONSUME,
        Mode.HOLD: Action.HOLD,
        Mode.FORCE_CHARGE: Action.CHARGE_GRID,
        Mode.FORCE_DISCHARGE: Action.DISCHARGE_GRID,
    }
    if mode in manual:
        return manual[mode], None, "manual"
    plan = coordinator.data
    if plan is None or now - plan.created > timedelta(minutes=STALE_PLAN_MINUTES):
        return Action.HOLD, None, "fallback_stale_plan"
    slot = plan.slot_at(now)
    if slot is None:
        return Action.HOLD, None, "fallback_no_slot"
    if slot.price_estimated:
        # Published prices did not arrive: plain self consumption is the
        # safe default, never an arbitrage bet on a prediction.
        return Action.SELF_CONSUME, None, "fallback_estimated_price"
    if slot.grid_violation_kw > 1e-6:
        return slot.action, slot, "grid_constraint_violation"
    return slot.action, slot, "ok"


def decide(
    hass: HomeAssistant, coordinator: EnergyControlCoordinator, now: datetime
) -> tuple[Action, SlotPlan | None, str]:
    """Guard every proposed action with live telemetry and the SoC window."""
    action, slot, status = propose(coordinator, now)
    soc, error = soc_reading(hass, coordinator.config.get(CONF_SOC_ENTITY), now)
    if soc is None:
        return Action.HOLD, None, f"fallback_{error}"
    minimum = float(coordinator.settings[SET_MIN_SOC])
    maximum = float(coordinator.settings[SET_MAX_SOC])
    if soc <= minimum and (action == Action.DISCHARGE_GRID or (slot and slot.battery_kw < 0)):
        return Action.HOLD, None, "min_soc_reached"
    if soc >= maximum and (action == Action.CHARGE_GRID or (slot and slot.battery_kw > 0)):
        return Action.HOLD, None, "max_soc_reached"
    if action == Action.DISCHARGE_GRID:
        plan = coordinator.data
        current = plan.slot_at(now) if plan else None
        if current is None or not current.export_price_known:
            return Action.HOLD, None, "fallback_export_price_unknown"
    return action, slot, status


def export_costs_money(coordinator: EnergyControlCoordinator, now: datetime) -> bool:
    """Whether the published export price is negative right now.

    Independent of the chosen action: overrides, manual modes and guards
    act without a plan slot, and a plan slot may not expect any surplus.
    """
    if not coordinator.settings.get(SET_CURTAIL_NEGATIVE, True):
        return False
    plan = coordinator.data
    slot = plan.slot_at(now) if plan else None
    return slot is not None and slot.export_price_known and not slot.price_estimated and slot.export_price < 0
