"""Persistent queue of original settings that could not be restored yet."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from ..const import DOMAIN, PV_UNIT_PERCENT
from ..providers.util import to_float
from .pv_limiter import to_entity_value

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

_LOGGER = logging.getLogger(__name__)


class RestoreQueue:
    """Outstanding restores per entity; survives reloads and restarts."""

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        """Init."""
        self.hass = hass
        self._entry_id = entry_id
        self._store: Store[dict[str, Any]] = Store(hass, 1, f"{DOMAIN}.{entry_id}.pending_restores")
        self.pending: dict[str, Any] = {}
        self._attempt: datetime | None = None

    async def async_load(self) -> None:
        """Load from disk."""
        self.pending = await self._store.async_load() or {}

    async def async_add(self, entity_id: str, restore: dict[str, Any]) -> None:
        """Queue a restore (replaces an earlier one for the same entity)."""
        self.pending[entity_id] = restore
        await self._store.async_save(self.pending)
        self.update_issue()

    @staticmethod
    def native_value(restore: dict[str, Any]) -> Any:
        """Value to restore in the entity's own unit (numbers are stored in W)."""
        value = restore["value"]
        if restore["kind"] == "select":
            return value
        if restore.get("raw") is not None:
            return restore["raw"]
        if restore["pv_unit"]:
            value = to_entity_value(value, restore["pv_unit"], restore["pv_max_w"])
        if restore["unit"] == "kW" and restore["pv_unit"] != PV_UNIT_PERCENT:
            value /= 1000
        return value

    def update_issue(self) -> None:
        """Show the outstanding values in Repairs, or clear the issue."""
        issue_id = f"pending_restores_{self._entry_id}"
        if not self.pending:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            return
        parts = []
        for entity_id, restore in self.pending.items():
            unit = f" {restore['unit']}" if restore.get("unit") else ""
            parts.append(f"{entity_id}={self.native_value(restore)}{unit}")
        summary = ", ".join(parts)
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="pending_restores",
            translation_placeholders={"restores": summary},
        )

    async def async_retry(self, select: Callable[[str, str], Awaitable[None]]) -> None:
        """Write outstanding values (at most every 30 s); drop those confirmed by readback."""
        now = dt_util.utcnow()
        if self._attempt and now - self._attempt < timedelta(seconds=30):
            return
        self._attempt = now
        for entity_id, restore in list(self.pending.items()):
            try:
                state = self.hass.states.get(entity_id)
                if state is None or state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
                    continue
                value = self.native_value(restore)
                if restore["kind"] == "select":
                    if state.state != value:
                        await select(entity_id, value)
                        continue  # require readback before clearing persistent recovery
                else:
                    if state.attributes.get("unit_of_measurement") != restore["unit"]:
                        continue  # changed units require human reconciliation
                    current = to_float(state.state)
                    tol = 0.01 if restore["unit"] == "kW" else 0.1 if restore["pv_unit"] == PV_UNIT_PERCENT else 0.5
                    if current is None or abs(current - value) > tol:
                        await self.hass.services.async_call(
                            "number", "set_value", {"entity_id": entity_id, "value": value}, blocking=True
                        )
                        continue
                self.pending.pop(entity_id)
            except HomeAssistantError as err:
                _LOGGER.warning("Pending restore of %s failed: %s", entity_id, err)
        if self.pending:
            await self._store.async_save(self.pending)
        else:
            await self._store.async_remove()
        self.update_issue()
