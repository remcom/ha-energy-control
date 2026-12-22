"""Drives the PV inverter's power limit through a Home Assistant number entity."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from ..const import (
    CONF_BATTERY_POWER_ENTITY,
    CONF_FEED_IN_LIMIT_ENTITY,
    CONF_GRID_POWER_ENTITY,
    CONF_MAX_CHARGE_W,
    CONF_PV_LIMIT_ENTITY,
    CONF_PV_LIMIT_MAX_W,
    CONF_PV_LIMIT_UNIT,
    CONF_PV_POWER_ENTITY,
    PV_UNIT_PERCENT,
)
from ..optimizer import SlotPlan
from ..providers.util import to_float
from .base import Desired
from .pv_limiter import curtail_limit_w, from_entity_value, to_entity_value
from .readings import Readings

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

PV_LIMIT_HYSTERESIS_W = 40.0
EXPORT_TOLERANCE_W = 100.0  # export above this counts as real surplus, not regulation noise
CHARGE_ROOM_RETRY = timedelta(minutes=5)  # after export: wait before trusting the battery to take more PV


class PvCurtailer:
    """PV limiter state: whether we curtail, and how to restore the original limit."""

    def __init__(
        self,
        hass: HomeAssistant,
        config: dict[str, Any],
        readings: Readings,
        save: Callable[[], Awaitable[None]],
    ) -> None:
        """`save` persists the controller state after `curtailing` changes."""
        self.hass = hass
        self.config = config
        self.readings = readings
        self._save = save
        self.curtailing = False
        self.meta: dict[str, Any] | None = None  # native original value, for an exact restore
        self._export_seen: datetime | None = None

    def capture(self) -> tuple[float, dict[str, Any]] | None:
        """Current PV limiter value in W plus native metadata for exact restore."""
        entity_id = self.config.get(CONF_PV_LIMIT_ENTITY)
        state = self.hass.states.get(entity_id) if entity_id else None
        raw = to_float(state.state) if state is not None else None
        if state is None or raw is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN, ""):
            return None
        unit = self.config[CONF_PV_LIMIT_UNIT]
        max_w = float(self.config[CONF_PV_LIMIT_MAX_W])
        attr_unit = state.attributes.get("unit_of_measurement")
        if unit != PV_UNIT_PERCENT and attr_unit == "kW":
            value_w = raw * 1000.0
        else:
            value_w = from_entity_value(raw, unit, max_w)
        meta = {
            "entity_id": entity_id,
            "raw": raw,
            "unit": unit,
            "max_w": max_w,
            "attr_unit": attr_unit,
        }
        return value_w, meta

    def reading_w(self) -> float | None:
        """Current PV limiter value converted to W (handles W, kW, and %)."""
        captured = self.capture()
        return captured[0] if captured is not None else None

    async def async_apply(
        self,
        desired: Desired,
        slot: SlotPlan | None,
        now: datetime | None = None,
        *,
        original_w: float | None,
        price_curtail: bool = False,
    ) -> None:
        """Curtail, guard against export, or hand back the original limit."""
        if not self.config.get(CONF_PV_LIMIT_ENTITY):
            # Without a PV limiter only the feed-in limit can curtail.
            # A blocked export only costs production once the battery is full.
            full = desired.block_export and desired.charge_limit == 0 and (self.readings.pv_production(now) or 0.0) > 0
            self.curtailing = (desired.curtail or full) and bool(self.config.get(CONF_FEED_IN_LIMIT_ENTITY))
            return
        max_w = float(self.config[CONF_PV_LIMIT_MAX_W])
        guard_limit = self._guard_limit(desired, max_w, now) if desired.block_export else None
        if desired.curtail:
            if price_curtail and slot is not None and slot.import_price < 0:
                limit = 0.0  # importing is paid: produce nothing
            else:
                fallback = 0.0
                if slot is not None:
                    fallback = (slot.load_kw + max(slot.battery_kw, 0.0)) * 1000 + desired.export_limit_w
                limit = curtail_limit_w(
                    max_w=max_w,
                    pv_power_w=self.readings.power(CONF_PV_POWER_ENTITY, now),
                    grid_power_w=self.readings.power(CONF_GRID_POWER_ENTITY, now),
                    fallback_w=fallback,
                    export_limit_w=desired.export_limit_w,
                    extra_w=0.0 if desired.export_limit_w > 0 else self._battery_room_w(desired, now),
                )
            await self._write(limit)
            if not self.curtailing:
                self.curtailing = True
                await self._save()
        elif guard_limit is not None:
            await self._write(guard_limit)
            if not self.curtailing:
                self.curtailing = True
                await self._save()
        elif self.curtailing:
            await self.async_restore(original_w if original_w is not None else max_w)
            self.curtailing = False
            await self._save()

    def _guard_limit(self, desired: Desired, max_w: float, now: datetime | None) -> float | None:
        """PV limit (W) that stops a surplus the plan did not expect; None = not needed.

        Only measured export triggers it: a surplus the battery absorbs is welcome.
        """
        pv = self.readings.power(CONF_PV_POWER_ENTITY, now)
        grid = self.readings.power(CONF_GRID_POWER_ENTITY, now)
        if pv is None or grid is None:
            # Blind: keep an active limit rather than releasing it into a negative price.
            return self.reading_w() if self.curtailing else None
        exporting = grid < -EXPORT_TOLERANCE_W
        if not self.curtailing and not exporting:
            return None
        limit = curtail_limit_w(
            max_w=max_w, pv_power_w=pv, grid_power_w=grid, fallback_w=max_w, extra_w=self._battery_room_w(desired, now)
        )
        return limit if exporting or limit < max_w else None

    def _battery_room_w(self, desired: Desired, now: datetime | None) -> float:
        """PV (W) the battery could take beyond the present balance.

        The battery hides both a higher load (it discharges) and room for more
        PV (it could charge faster) from the grid meter. Without this the limit
        could only ever go down while the battery balances the house.
        """
        now = now or dt_util.utcnow()
        grid = self.readings.power(CONF_GRID_POWER_ENTITY, now)
        battery = self.readings.power(CONF_BATTERY_POWER_ENTITY, now)
        if grid is None or battery is None:
            return 0.0
        if grid < -EXPORT_TOLERANCE_W:
            self._export_seen = now  # the battery does not take it all (full or tapering)
            return 0.0
        max_charge = float(self.config[CONF_MAX_CHARGE_W])
        allowed = max_charge if desired.charge_limit < 0 else min(max_charge, desired.charge_limit)
        if allowed > 0 and (self._export_seen is None or now - self._export_seen >= CHARGE_ROOM_RETRY):
            return max(0.0, allowed - battery)
        return max(0.0, -battery)

    async def async_restore(self, pv_original_w: float) -> None:
        """Restore the PV limiter using its original native value when compatible."""
        entity_id = self.config[CONF_PV_LIMIT_ENTITY]
        meta = self.meta
        state = self.hass.states.get(entity_id)
        if (
            meta is not None
            and meta.get("entity_id", entity_id) == entity_id
            and state is not None
            and state.attributes.get("unit_of_measurement") == meta.get("attr_unit")
        ):
            await self._write_raw(float(meta["raw"]))
            return
        await self._write(float(pv_original_w), force=True)

    async def _write_raw(self, value: float) -> None:
        entity_id = self.config[CONF_PV_LIMIT_ENTITY]
        state = self.hass.states.get(entity_id)
        current_raw = to_float(state.state) if state is not None else None
        if current_raw is not None and abs(current_raw - value) < 1e-6:
            return
        await self.hass.services.async_call(
            "number", "set_value", {"entity_id": entity_id, "value": value}, blocking=True
        )

    async def _write(self, limit_w: float, force: bool = False) -> None:
        entity_id = self.config[CONF_PV_LIMIT_ENTITY]
        unit = self.config[CONF_PV_LIMIT_UNIT]
        max_w = float(self.config[CONF_PV_LIMIT_MAX_W])
        state = self.hass.states.get(entity_id)
        current_raw = to_float(state.state) if state is not None else None
        current_w = self.reading_w()
        if current_w is not None and not force and abs(current_w - limit_w) < PV_LIMIT_HYSTERESIS_W:
            return
        value = to_entity_value(limit_w, unit, max_w)
        if unit != PV_UNIT_PERCENT and state is not None and state.attributes.get("unit_of_measurement") == "kW":
            value = round(limit_w / 1000.0, 3)
        if current_raw is not None and abs(current_raw - value) < 1e-6:
            return
        await self.hass.services.async_call(
            "number", "set_value", {"entity_id": entity_id, "value": value}, blocking=True
        )
