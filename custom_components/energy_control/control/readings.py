"""Live power and energy readings; stale or unusable sensors read as None."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from homeassistant.core import HomeAssistant

from ..const import CONF_LOAD_ENTITY, CONF_PV_POWER_ENTITY, CONF_PV_PRODUCTION_ENTITIES
from ..providers.telemetry import report_error, state_float


class Readings:
    """Validated telemetry of the configured sensors."""

    def __init__(self, hass: HomeAssistant, config: dict[str, Any]) -> None:
        """Init."""
        self.hass = hass
        self.config = config

    def energy(self, key: str, now: datetime | None = None) -> float | None:
        """Cumulative meter reading (kWh)."""
        entity_id = self.config.get(key)
        state = self.hass.states.get(entity_id) if entity_id else None
        value = state_float(self.hass, entity_id)
        if state is None or value is None or value < 0 or report_error(state, now):
            return None
        unit = state.attributes.get("unit_of_measurement")
        return value if unit == "kWh" else value / 1000 if unit == "Wh" else None

    def power(self, key: str, now: datetime | None = None) -> float | None:
        """Power (W)."""
        entity_id = self.config.get(key)
        state = self.hass.states.get(entity_id) if entity_id else None
        if state is None or state.attributes.get("unit_of_measurement") not in ("W", "kW") or report_error(state, now):
            return None
        return state_float(self.hass, entity_id)

    def load_power(self, now: datetime | None = None) -> float | None:
        """Household consumption (W)."""
        return self.power(CONF_LOAD_ENTITY, now)

    def pv_production(self, now: datetime | None = None) -> float | None:
        """Total PV power (W): the sum of all production sensors.

        Falls back to the curtailable inverter's sensor. A partial sum would
        look like clouds, so one missing sensor makes the total unknown.
        """
        entities = self.config.get(CONF_PV_PRODUCTION_ENTITIES) or []
        if not entities:
            return self.power(CONF_PV_POWER_ENTITY, now)
        total = 0.0
        for entity_id in entities:
            state = self.hass.states.get(entity_id)
            value = state_float(self.hass, entity_id)
            unit = state.attributes.get("unit_of_measurement") if state else None
            if state is None or value is None or unit not in ("W", "kW") or report_error(state, now):
                return None
            total += value  # state_float already converts kW to W
        return total
