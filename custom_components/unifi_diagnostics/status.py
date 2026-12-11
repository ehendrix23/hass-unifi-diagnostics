"""Generic availability observations for the companion's own enabled entities.

The event is independent of any database or exporter. A cheap prefix and
status filter avoids running registry lookups for normal numeric changes.
"""
from homeassistant.const import EVENT_STATE_CHANGED, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.start import async_at_started

from .const import DOMAIN

STATUS_EVENT = "unifi_diagnostics_entity_status"
SEED_EVENT = "unifi_diagnostics_status_seed"
PREFIXES = (f"sensor.{DOMAIN}_", f"event.{DOMAIN}_")


def status(state):
    if state is None or state.state == STATE_UNAVAILABLE:
        return "unavailable"
    if state.state in (STATE_UNKNOWN, ""):
        return "unknown"
    return "available"


class StatusEvents:
    def __init__(self, hass, entry):
        self.hass = hass
        self.entry_id = entry.entry_id
        self.registry = er.async_get(hass)

    @callback
    def start(self, entry):
        entry.async_on_unload(self.hass.bus.async_listen(
            EVENT_STATE_CHANGED, self._changed, event_filter=self._filter))
        entry.async_on_unload(self.hass.bus.async_listen(SEED_EVENT, self.snapshot))

    @callback
    def start_snapshot(self, entry):
        entry.async_on_unload(async_at_started(self.hass, self.snapshot))

    @callback
    def _filter(self, data):
        entity_id = data.get("entity_id", "")
        if not entity_id.startswith(PREFIXES):
            return False
        old, new = data.get("old_state"), data.get("new_state")
        return old is None or status(old) != status(new)

    @callback
    def _changed(self, event):
        entity_id = event.data["entity_id"]
        old, new = event.data.get("old_state"), event.data.get("new_state")
        entry = self.registry.async_get(entity_id)
        if (entry is None or entry.config_entry_id != self.entry_id
                or (entry.disabled and new is not None)):
            return
        self._emit(entity_id, status(new), "none" if old is None else status(old),
                   "snapshot" if old is None else "transition")

    @callback
    def snapshot(self, _event_or_hass):
        for entry in er.async_entries_for_config_entry(self.registry, self.entry_id):
            if not entry.disabled and entry.entity_id.startswith(PREFIXES):
                self._emit(entry.entity_id, status(self.hass.states.get(entry.entity_id)),
                           "none", "snapshot")

    @callback
    def _emit(self, entity_id, current, previous, kind):
        self.hass.bus.async_fire(STATUS_EVENT, {
            "entity_id": entity_id, "status": current,
            "previous_status": previous, "kind": kind,
        })
