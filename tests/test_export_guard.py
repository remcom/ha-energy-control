"""Export at a negative price is blocked, whatever the plan expected (NL after saldering)."""

from datetime import timedelta

import pytest
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util

from custom_components.energy_control.const import (
    CONF_BATTERY_POWER_ENTITY,
    CONF_GRID_POWER_ENTITY,
    CONF_PV_LIMIT_ENTITY,
    CONF_PV_LIMIT_MAX_W,
    CONF_PV_POWER_ENTITY,
    DOMAIN,
    SET_CURTAIL_NEGATIVE,
    Mode,
)
from custom_components.energy_control.coordinator import Override
from custom_components.energy_control.optimizer import Action

from .common import DISCHARGE, FEED_IN, PV_LIMIT, SOC, accept, written


def _set(hass, entity_id, value, **attrs):
    old = hass.states.get(entity_id)
    hass.states.async_set(entity_id, str(value), {**(old.attributes if old else {}), **attrs}, force_update=True)


def _power(hass, *, pv, grid, battery=0):
    for name, value in (("pv", pv), ("grid", grid), ("battery", battery)):
        _set(hass, f"sensor.{name}_live", value, unit_of_measurement="W")


@pytest.fixture
def negative(hass, entry, setup):
    """Auto mode in a slot with a negative export price and no expected surplus."""
    c = entry.runtime_data.coordinator
    c.config.update(
        {
            CONF_PV_LIMIT_MAX_W: 5000,
            CONF_PV_POWER_ENTITY: "sensor.pv_live",
            CONF_GRID_POWER_ENTITY: "sensor.grid_live",
            CONF_BATTERY_POWER_ENTITY: "sensor.battery_live",
        }
    )
    c.settings["mode"] = Mode.AUTO
    _set(hass, SOC, 60)
    _set(hass, PV_LIMIT, 5000)
    _power(hass, pv=1000, grid=30, battery=600)
    for slot in c.data.slots:
        slot.action = Action.SELF_CONSUME
        slot.battery_kw = slot.grid_kw = slot.curtail_kw = 0.0
        slot.import_price, slot.export_price = 0.12, -0.03
        slot.export_price_known, slot.price_estimated = True, False
    return entry.runtime_data


async def test_unexpected_surplus_is_not_exported(hass, setup, negative):
    calls, _ = setup
    ctl = negative.controller
    await ctl.async_apply()
    assert written(calls)[FEED_IN] == 0
    assert not ctl.curtailing  # the battery absorbs the surplus: leave PV alone
    assert PV_LIMIT not in written(calls)

    _power(hass, pv=4000, grid=-1500, battery=2000)
    await ctl.async_apply()
    assert ctl.curtailing
    assert written(calls)[PV_LIMIT] == 4000 - 1500 - 50


async def test_guard_applies_during_override(hass, negative):
    negative.coordinator.override = Override(Action.HOLD, dt_util.utcnow() + timedelta(minutes=30))
    await negative.controller.async_apply()
    assert negative.controller.status == "override"
    assert negative.controller.desired.feed_in_limit == 0


async def test_guard_applies_when_battery_is_full(hass, setup, negative):
    calls, _ = setup
    _set(hass, SOC, 100)
    negative.coordinator.data.slot_at(dt_util.utcnow()).battery_kw = 1.5
    await negative.controller.async_apply()
    assert negative.controller.status == "max_soc_reached"
    assert written(calls)[FEED_IN] == 0


async def test_requested_discharge_and_disabled_setting_still_export(hass, negative):
    c, ctl = negative.coordinator, negative.controller
    c.override = Override(Action.DISCHARGE_GRID, dt_util.utcnow() + timedelta(minutes=30))
    await ctl.async_apply()
    assert ctl.desired.feed_in_limit > 0
    c.override = None
    c.settings[SET_CURTAIL_NEGATIVE] = False
    await ctl.async_apply()
    assert ctl.desired.feed_in_limit > 0


@pytest.mark.parametrize("change", [{"export_price": 0.01}, {"price_estimated": True}, {"export_price_known": False}])
async def test_no_guard_without_a_published_negative_price(hass, negative, change):
    for slot in negative.coordinator.data.slots:
        for key, value in change.items():
            setattr(slot, key, value)
    await negative.controller.async_apply()
    assert negative.controller.desired.feed_in_limit > 0
    assert not negative.controller.desired.block_export


async def test_limit_is_kept_when_blind_and_restored_when_price_recovers(hass, setup, negative):
    calls, _ = setup
    ctl = negative.controller
    _power(hass, pv=4000, grid=-1500, battery=2000)
    await ctl.async_apply()
    accept(hass, calls)
    _set(hass, "sensor.grid_live", "unavailable")
    await ctl.async_apply()
    assert ctl.curtailing
    assert float(hass.states.get(PV_LIMIT).state) == 2450

    for slot in negative.coordinator.data.slots:
        slot.export_price = 0.02
    await ctl.async_apply()
    assert not ctl.curtailing
    assert written(calls)[PV_LIMIT] == 5000


@pytest.mark.parametrize("planned", [False, True])
async def test_closed_loop_follows_sun_load_and_battery(hass, setup, negative, freezer, planned):
    """Simulate house, battery and inverter: no lasting export, and PV recovers."""
    calls, _ = setup
    ctl = negative.controller
    for slot in negative.coordinator.data.slots:
        slot.curtail_kw = 1.0 if planned else 0.0

    async def run(ticks, *, sun, load, can_charge):
        exported = []
        for _ in range(ticks):
            limit = float(hass.states.get(PV_LIMIT).state)
            pv = min(sun, limit)
            inverter = float(hass.states.get(DISCHARGE).state)
            battery = max(-inverter, min(can_charge, pv - load + 30))  # ESS regulates the grid to +30 W
            grid = load + battery - pv
            exported.append(max(0.0, -grid))
            _power(hass, pv=pv, grid=grid, battery=battery)
            _set(hass, SOC, 60)
            await ctl.async_apply()
            accept(hass, calls)
            freezer.tick(timedelta(seconds=10))
        return pv, exported

    pv, exported = await run(6, sun=4000, load=500, can_charge=3000)  # battery tapers slightly below the surplus
    assert exported[-1] == 0
    pv, exported = await run(6, sun=4000, load=500, can_charge=0)  # battery full
    assert exported[-1] == 0
    assert pv == pytest.approx(450, abs=60)
    pv, exported = await run(6, sun=4000, load=2000, can_charge=0)  # load rises: PV follows, not the battery
    assert exported[-1] == 0
    assert pv == pytest.approx(1950, abs=60)
    pv, exported = await run(40, sun=2500, load=500, can_charge=3000)  # battery has room again
    assert pv == 2500
    assert exported[-1] == 0


async def test_without_pv_limiter_feed_in_limit_curtails(hass, setup, negative):
    calls, _ = setup
    negative.coordinator.config.pop(CONF_PV_LIMIT_ENTITY)
    ctl = negative.controller
    await ctl.async_apply()
    assert written(calls)[FEED_IN] == 0
    assert not ctl.curtailing
    _set(hass, SOC, 100)
    await ctl.async_apply()
    assert ctl.curtailing


async def test_missing_energy_tax_is_reported(hass, entry, setup):
    c = entry.runtime_data.coordinator
    issue_id = f"energy_tax_{entry.entry_id}"

    def issue():
        return ir.async_get(hass).async_get_issue(DOMAIN, issue_id)

    assert issue() is None  # all-in prices already contain the tax
    c.config["price_includes_taxes"] = False
    await c.async_refresh()
    assert issue() is not None
    c.config["energy_tax"] = 0.088
    await c.async_refresh()
    assert issue() is None
