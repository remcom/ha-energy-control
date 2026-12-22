"""Pure control mapping tests."""

from __future__ import annotations

from dataclasses import replace

from custom_components.energy_control.control.base import Limits, Originals, desired_for
from custom_components.energy_control.control.pv_limiter import (
    curtail_limit_w,
    from_entity_value,
    to_entity_value,
)
from custom_components.energy_control.optimizer import Action

LIMITS = Limits(idle_setpoint=30, max_import=8000, max_export=4600, max_charge=3000, max_discharge=2750)
ORIG = Originals(charge_limit=-1, discharge_limit=2750, feed_in_limit=-1)


def test_self_consume_restores_originals():
    d = desired_for(Action.SELF_CONSUME, battery_kw=0.5, grid_kw=0, curtail=False, originals=ORIG, limits=LIMITS)
    assert (d.setpoint, d.charge_limit, d.discharge_limit, d.feed_in_limit) == (30, -1, 2750, -1)


def test_self_consume_balanced_plan_leaves_ess_free():
    # Planned "battery covers load" with ~0 grid: an unexpected PV surplus
    # must still be stored and a load spike still covered.
    d = desired_for(Action.SELF_CONSUME, battery_kw=-0.8, grid_kw=0.02, curtail=False, originals=ORIG, limits=LIMITS)
    assert (d.charge_limit, d.discharge_limit) == (-1, 2750)
    # Planned "store PV surplus" at 1 kW: a larger real surplus is not capped.
    d = desired_for(Action.SELF_CONSUME, battery_kw=1.0, grid_kw=0.0, curtail=False, originals=ORIG, limits=LIMITS)
    assert (d.charge_limit, d.discharge_limit) == (-1, 2750)


def test_self_consume_partial_store_caps_charging():
    # Plan stores 1 kW and deliberately exports 1.5 kW of surplus.
    d = desired_for(Action.SELF_CONSUME, battery_kw=1.0, grid_kw=-1.5, curtail=False, originals=ORIG, limits=LIMITS)
    assert (d.charge_limit, d.discharge_limit) == (1000, 0)


def test_self_consume_partial_cover_caps_discharge_only():
    # Plan covers part of the load and imports the rest: discharge capped (AC),
    # an unexpected surplus may still be stored.
    limits = replace(LIMITS, discharge_efficiency=0.9)
    d = desired_for(Action.SELF_CONSUME, battery_kw=-1.0, grid_kw=0.6, curtail=False, originals=ORIG, limits=limits)
    assert d.charge_limit == -1
    assert d.discharge_limit == 900


def test_charge_grid():
    d = desired_for(Action.CHARGE_GRID, battery_kw=2.04, grid_kw=2.5, curtail=False, originals=ORIG, limits=LIMITS)
    assert d.setpoint == 8000
    assert d.charge_limit == 2040
    assert d.discharge_limit == 2750


def test_charge_grid_capped():
    d = desired_for(Action.CHARGE_GRID, battery_kw=9, grid_kw=9, curtail=False, originals=ORIG, limits=LIMITS)
    assert d.charge_limit == 3000


def test_discharge_grid():
    d = desired_for(Action.DISCHARGE_GRID, battery_kw=-2.0, grid_kw=-1.5, curtail=False, originals=ORIG, limits=LIMITS)
    assert d.setpoint == -4600
    assert d.discharge_limit == 2000


def test_hold_blocks_discharge_only():
    d = desired_for(Action.HOLD, battery_kw=0, grid_kw=0.4, curtail=False, originals=ORIG, limits=LIMITS)
    assert d.discharge_limit == 0
    assert d.charge_limit == -1


def test_hold_with_export_blocks_charging():
    d = desired_for(Action.HOLD, battery_kw=0, grid_kw=-1.0, curtail=False, originals=ORIG, limits=LIMITS)
    assert d.charge_limit == 0


def test_curtail_sets_zero_feed_in():
    d = desired_for(Action.SELF_CONSUME, battery_kw=0, grid_kw=0, curtail=True, originals=ORIG, limits=LIMITS)
    assert d.feed_in_limit == 0
    assert d.export_limit_w == 0
    assert d.curtail


def test_curtail_with_export_cap_preserves_allowed_export():
    d = desired_for(
        Action.SELF_CONSUME,
        battery_kw=0,
        grid_kw=-2.0,
        curtail=True,
        originals=ORIG,
        limits=LIMITS,
        export_limit_w=2000,
    )
    assert d.feed_in_limit == 2000
    assert d.export_limit_w == 2000
    assert d.curtail


def test_pv_limit_feedback():
    # Exporting 400 W while PV makes 1500 W -> limit to ~1050 W.
    assert curtail_limit_w(max_w=2700, pv_power_w=1500, grid_power_w=-400, fallback_w=0) == 1050
    # Importing 300 W with PV at 0 -> allow 250 W.
    assert curtail_limit_w(max_w=2700, pv_power_w=0, grid_power_w=300, fallback_w=0) == 250
    # No sensors: planned fallback, clamped.
    assert curtail_limit_w(max_w=2700, pv_power_w=None, grid_power_w=None, fallback_w=5000) == 2700


def test_pv_limit_feedback_with_export_cap():
    # House uses 500 W, PV produces 3500 W (grid = -3000 W), 2000 W export allowed -> limit to 2500 W.
    assert (
        curtail_limit_w(max_w=5000, pv_power_w=3500, grid_power_w=-3000, fallback_w=0, export_limit_w=2000) == 2500
    )
    # Without live sensors, fallback is used as-is (clamped).
    assert (
        curtail_limit_w(max_w=5000, pv_power_w=None, grid_power_w=None, fallback_w=2500, export_limit_w=2000) == 2500
    )


def test_pv_limit_units():
    assert to_entity_value(1350, "percent", 2700) == 50.0
    assert from_entity_value(50, "percent", 2700) == 1350
    assert to_entity_value(1350.4, "watt", 2700) == 1350


def test_discharge_limit_is_ac_side():
    """Planned battery (DC) power is scaled by the discharge efficiency for the inverter (AC) limit."""
    limits = Limits(
        idle_setpoint=30,
        max_import=8000,
        max_export=4600,
        max_charge=3000,
        max_discharge=2750,
        discharge_efficiency=0.9,
    )
    d = desired_for(Action.DISCHARGE_GRID, battery_kw=-2.0, grid_kw=-1.5, curtail=False, originals=ORIG, limits=limits)
    assert d.discharge_limit == 1800


def test_sub_100w_planned_power_is_not_inflated():
    d = desired_for(Action.CHARGE_GRID, battery_kw=0.02, grid_kw=0.2, curtail=False, originals=ORIG, limits=LIMITS)
    assert d.charge_limit == 20
    d = desired_for(
        Action.DISCHARGE_GRID, battery_kw=-0.02, grid_kw=-0.02, curtail=False, originals=ORIG, limits=LIMITS
    )
    assert d.discharge_limit == 20
