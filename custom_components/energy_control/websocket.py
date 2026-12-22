"""Websocket API used by the dashboard card."""

from __future__ import annotations

from datetime import timedelta
from math import isfinite
from typing import Any

import voluptuous as vol
from homeassistant.components import websocket_api
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.event import async_call_later, async_track_state_change_event
from homeassistant.util import dt as dt_util

from .const import (
    CONF_CAPACITY_KWH,
    CONF_INDOOR_MIN_TEMP,
    CONF_INDOOR_TEMP_ENTITY,
    CONF_OUTDOOR_TEMP_ENTITY,
    CONF_SOC_ENTITY,
    DOMAIN,
    SET_MAX_SOC,
    SET_MIN_SOC,
    SIGNAL_ENTRY_LOADED,
)
from .data import EnergyControlData


@callback
def async_setup_websocket(hass: HomeAssistant) -> None:
    """Register commands."""
    websocket_api.async_register_command(hass, ws_get)
    websocket_api.async_register_command(hass, ws_subscribe)


def _find(hass: HomeAssistant, entry_id: str | None) -> EnergyControlData | None:
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.state is ConfigEntryState.LOADED and (entry_id is None or entry.entry_id == entry_id):
            return entry.runtime_data
    return None


def build_payload(data: EnergyControlData, history_hours: float) -> dict[str, Any]:
    """Everything the card needs."""
    coordinator = data.coordinator
    controller = data.controller
    plan = coordinator.data
    since = dt_util.utcnow() - timedelta(hours=history_hours)
    desired = controller.desired
    return {
        "entry_id": coordinator.config_entry.entry_id,
        "title": coordinator.config_entry.title,
        "mode": coordinator.mode.value,
        "status": controller.status,
        "control_active": controller.controlling,
        "curtailing": controller.curtailing,
        "last_error": controller.last_error or coordinator.last_plan_error,
        "soc": coordinator.current_soc,
        "settings": dict(coordinator.settings),
        "capacity_kwh": float(coordinator.config[CONF_CAPACITY_KWH]),
        "min_soc": coordinator.settings[SET_MIN_SOC],
        "max_soc": coordinator.settings[SET_MAX_SOC],
        "override": (
            {"action": str(coordinator.override.action), "until": coordinator.override.until.isoformat()}
            if coordinator.override
            else None
        ),
        "desired": (
            {
                "action": str(desired.action),
                "setpoint": desired.setpoint,
                "charge_limit": desired.charge_limit,
                "discharge_limit": desired.discharge_limit,
                "feed_in_limit": desired.feed_in_limit,
            }
            if desired
            else None
        ),
        "plan": plan.as_dict() if plan else None,
        "history": data.history.since(since),
        "cost_today": data.history.actual_cost_since(dt_util.start_of_local_day()),
        "observed_cost_today": data.history.observed_cost_since(dt_util.start_of_local_day()),
        "coverage_today": data.history.coverage_since(dt_util.start_of_local_day()),
        "pending_restores": controller.pending_restores,
        "price_estimate_source": coordinator.price_estimate_source,
        "accuracy": {
            "pv": data.history.forecast_accuracy(dt_util.utcnow(), "pv"),
            "load": data.history.forecast_accuracy(dt_util.utcnow(), "load"),
        },
        "has_heat_pump": coordinator.flex.hp_configured,
        "corrections": {
            "load_factor": round(coordinator.corrections.load_factor, 3),
            "pv_factor": round(coordinator.corrections.pv_factor, 3),
            "live_load_kw": coordinator.corrections.live_load_kw,
            "live_pv_kw": coordinator.corrections.live_pv_kw,
        },
        "entities": {
            "indoor_temp": coordinator.config.get(CONF_INDOOR_TEMP_ENTITY),
            "outdoor_temp": coordinator.config.get(CONF_OUTDOOR_TEMP_ENTITY),
        },
        "indoor_min_temp": coordinator.config.get(CONF_INDOOR_MIN_TEMP),
        "costs_today": data.history.costs_since(dt_util.start_of_local_day()),
        "daily_flows": data.history.daily_flows(dt_util.utcnow()),
        "has_ev": coordinator.flex.ev_configured,
        "planned_cost_today": round(data.history.planned_cost_since(dt_util.start_of_local_day()), 3),
    }


MAX_HISTORY_HOURS = 24 * 30
SOC_PUSH_THROTTLE_S = 30.0


def _valid_history_hours(value: object) -> float:
    result = float(value)  # type: ignore[arg-type]
    if not isfinite(result) or not 0 <= result <= MAX_HISTORY_HOURS:
        raise vol.Invalid(f"history_hours must be between 0 and {MAX_HISTORY_HOURS}")
    return result


@websocket_api.websocket_command(
    {
        vol.Required("type"): "energy_control/get",
        vol.Optional("entry_id"): str,
        vol.Optional("history_hours", default=24): _valid_history_hours,
    }
)
@callback
def ws_get(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """One-shot fetch."""
    data = _find(hass, msg.get("entry_id"))
    if data is None:
        connection.send_error(msg["id"], "not_found", "No loaded Energy Control entry")
        return
    connection.send_result(msg["id"], build_payload(data, msg["history_hours"]))


@websocket_api.websocket_command(
    {
        vol.Required("type"): "energy_control/subscribe",
        vol.Optional("entry_id"): str,
        vol.Optional("history_hours", default=24): _valid_history_hours,
    }
)
@callback
def ws_subscribe(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """Push the payload on every plan or controller change."""
    data = _find(hass, msg.get("entry_id"))
    if data is None:
        connection.send_error(msg["id"], "not_found", "No loaded Energy Control entry")
        return
    hours = msg["history_hours"]
    entry_id = data.coordinator.config_entry.entry_id
    state: dict[str, Any] = {"data": data, "payload": None, "unsubs": [], "soc_timer": None, "last_soc_push": None}

    @callback
    def push() -> None:
        if state["soc_timer"] is not None:
            state["soc_timer"]()
            state["soc_timer"] = None
        state["last_soc_push"] = dt_util.utcnow()
        payload = build_payload(state["data"], hours)
        if payload != state["payload"]:
            state["payload"] = payload
            connection.send_message(websocket_api.event_message(msg["id"], payload))

    @callback
    def _deferred_soc_push(_now: Any) -> None:
        state["soc_timer"] = None
        push()

    @callback
    def on_soc_changed(_event: Event[EventStateChangedData]) -> None:
        # Throttle live SoC pushes so rapid battery reports do not rebuild the full payload constantly.
        last = state["last_soc_push"]
        now = dt_util.utcnow()
        if last is None or (now - last).total_seconds() >= SOC_PUSH_THROTTLE_S:
            push()
        elif state["soc_timer"] is None:
            remaining = max(1.0, SOC_PUSH_THROTTLE_S - (now - last).total_seconds())
            state["soc_timer"] = async_call_later(hass, remaining, _deferred_soc_push)

    @callback
    def detach() -> None:
        if state["soc_timer"] is not None:
            state["soc_timer"]()
            state["soc_timer"] = None
        for unsub in state["unsubs"]:
            unsub()
        state["unsubs"] = []

    @callback
    def attach(new: EnergyControlData) -> None:
        detach()
        state["data"] = new
        state["unsubs"] = [new.coordinator.async_add_listener(push), new.controller.async_add_listener(push)]
        # The controller only notifies on changes: follow the live SoC directly.
        if soc_entity := new.coordinator.config.get(CONF_SOC_ENTITY):
            state["unsubs"].append(async_track_state_change_event(hass, [soc_entity], on_soc_changed))

    @callback
    def on_entry_loaded(loaded_id: str, new: EnergyControlData) -> None:
        # A reload creates new coordinator/controller objects: follow them.
        # (Sent from async_setup_entry, before the entry state is LOADED.)
        if loaded_id == entry_id:
            attach(new)
            push()

    attach(data)
    unsub_loaded = async_dispatcher_connect(hass, SIGNAL_ENTRY_LOADED, on_entry_loaded)

    @callback
    def unsubscribe() -> None:
        detach()
        unsub_loaded()

    connection.subscriptions[msg["id"]] = unsubscribe
    connection.send_result(msg["id"])
    push()
