"""Expose selected statistics from the existing UniFi integration."""

from homeassistant.const import Platform
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryError

from .status import StatusEvents

PLATFORMS = (Platform.SENSOR, Platform.EVENT)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    statuses = StatusEvents(hass, entry)
    statuses.start(entry)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    statuses.start_snapshot(entry)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        raise ConfigEntryError("Unable to unload UniFi Diagnostics sensor platform")
