"""Immediate, allowlisted UniFi network activity from the existing WebSocket.

The controller may not emit every legacy event on every firmware. No history
fetch, replay, raw messages, credentials or controller control is performed.
"""
import logging
from datetime import UTC, datetime
from uuid import uuid4

from aiounifi.models.event import EventKey
from homeassistant.components.event import EventEntity
from homeassistant.config_entries import ConfigEntryState, SIGNAL_CONFIG_ENTRY_CHANGED
from homeassistant.const import EntityCategory
from homeassistant.core import callback
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.util.dt import parse_datetime

from .clients import client_name, device_name
from .const import CONF_SOURCE_ENTRY, DOMAIN
from .metrics import number

_LOGGER = logging.getLogger(__name__)
EVENT_KEYS = (
    EventKey.WIRED_CLIENT_CONNECTED, EventKey.WIRED_CLIENT_DISCONNECTED,
    EventKey.WIRELESS_CLIENT_CONNECTED, EventKey.WIRELESS_CLIENT_DISCONNECTED,
    EventKey.WIRELESS_CLIENT_ROAM, EventKey.WIRELESS_CLIENT_ROAM_RADIO,
    EventKey.WIRED_GUEST_CONNECTED, EventKey.WIRED_GUEST_DISCONNECTED,
    EventKey.WIRELESS_GUEST_CONNECTED, EventKey.WIRELESS_GUEST_DISCONNECTED,
    EventKey.WIRELESS_GUEST_ROAM, EventKey.WIRELESS_GUEST_ROAM_RADIO,
    EventKey.ACCESS_POINT_CHANNEL_CHANGED, EventKey.ACCESS_POINT_POSSIBLE_INTERFERENCE,
    EventKey.ACCESS_POINT_RADAR_DETECTED, EventKey.ACCESS_POINT_CONNECTED,
    EventKey.ACCESS_POINT_LOST_CONTACT, EventKey.ACCESS_POINT_ISOLATED,
    EventKey.ACCESS_POINT_RESTARTED, EventKey.ACCESS_POINT_RESTARTED_UNKNOWN,
    EventKey.ACCESS_POINT_UPGRADED, EventKey.ACCESS_POINT_CONFIGURED,
    EventKey.DREAM_MACHINE_CONNECTED, EventKey.DREAM_MACHINE_LOST_CONTACT,
    EventKey.DREAM_MACHINE_UPGRADED, EventKey.GATEWAY_WAN_TRANSITION,
    EventKey.GATEWAY_CONNECTED, EventKey.GATEWAY_LOST_CONTACT,
    EventKey.GATEWAY_RESTARTED, EventKey.GATEWAY_RESTARTED_UNKNOWN,
    EventKey.GATEWAY_UPGRADED, EventKey.SWITCH_CONNECTED,
    EventKey.SWITCH_LOST_CONTACT, EventKey.SWITCH_RESTARTED,
    EventKey.SWITCH_RESTARTED_UNKNOWN, EventKey.SWITCH_UPGRADED,
    EventKey.SWITCH_DETECT_ROGUE_DHCP, EventKey.SWITCH_OVERHEAT,
    EventKey.SWITCH_POE_OVERLOAD, EventKey.SWITCH_STP_PORT_BLOCKING,
    EventKey.IPS_ALERT,
)


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities([NetworkActivity(entry.data[CONF_SOURCE_ENTRY])])


def event_time(raw):
    value = raw.get("datetime")
    if isinstance(value, str):
        dt = parse_datetime(value)
        if dt is not None and dt.tzinfo is not None:
            return dt.astimezone(UTC).isoformat()
    stamp = number(raw.get("time"))
    if stamp is not None and 0 < stamp < 253402300799000:
        try:
            return datetime.fromtimestamp(stamp / 1000, UTC).isoformat()
        except (ValueError, OverflowError, OSError):
            pass
    return None


def event_attributes(raw, api):
    """Only scalar troubleshooting fields, never the raw event message."""
    attrs = {}
    for field, output in (("_id", "controller_event_id"), ("client", "client"),
                          ("ap", "ap"), ("sw", "switch"), ("gw", "gateway"),
                          ("radio", "radio"), ("ssid", "ssid"),
                          ("version_from", "version_from"), ("version_to", "version_to")):
        value = raw.get(field)
        if isinstance(value, str) and 0 < len(value) <= 256:
            attrs[output] = value
    if (stamp := event_time(raw)) is not None:
        attrs["controller_event_time"] = stamp
    if (channel := number(raw.get("channel"), 233, integer=True)) is not None:
        attrs["channel"] = channel
    if (mac := attrs.get("client")) is not None:
        client = api.clients.get(mac) or api.clients_all.get(mac)
        if client is not None:
            attrs["client_name"] = client_name(client.raw, mac)
    for key, label in (("ap", "access_point"), ("switch", "switch_name"),
                       ("gateway", "gateway_name")):
        if key in attrs:
            attrs[label] = device_name(api.devices, attrs[key])
    return attrs


class NetworkActivity(EventEntity):
    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_name = "Network activity"
    _attr_event_types = [key.value for key in EVENT_KEYS]
    _attr_available = False

    def __init__(self, source_id):
        self.source_id = source_id
        self.entity_id = f"event.{DOMAIN}_network_activity"
        self._attr_unique_id = f"{source_id}:network_activity"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, source_id)}, name="UniFi Network Diagnostics",
            entry_type=DeviceEntryType.SERVICE,
        )
        self.hub = None
        self._unsubs = []

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        self.async_on_remove(async_dispatcher_connect(
            self.hass, SIGNAL_CONFIG_ENTRY_CHANGED, self._entry_changed))
        self.async_on_remove(self._detach)
        self._bind()

    @callback
    def _detach(self):
        for unsubscribe in self._unsubs:
            unsubscribe()
        self._unsubs.clear()
        self.hub = None

    @callback
    def _entry_changed(self, _change, entry):
        if entry.entry_id == self.source_id:
            self._bind()
            self._reachable()

    @callback
    def _bind(self):
        source = self.hass.config_entries.async_get_entry(self.source_id)
        hub = (getattr(source, "runtime_data", None)
               if source and source.domain == "unifi"
               and source.state is ConfigEntryState.LOADED else None)
        if hub is self.hub:
            return
        self._detach()
        if hub is not None:
            try:
                self._unsubs.append(hub.api.events.subscribe(self._event, EVENT_KEYS))
                self._unsubs.append(async_dispatcher_connect(
                    self.hass, hub.signal_reachable, self._reachable))
            except (AttributeError, TypeError):
                self._detach()
                _LOGGER.warning("Unsupported UniFi event interface")
            else:
                self.hub = hub
        self._attr_available = bool(self.hub and self.hub.available)

    @callback
    def _reachable(self):
        self._attr_available = bool(self.hub and self.hub.available)
        self.async_write_ha_state()

    @callback
    def _event(self, event):
        if not self.hub or not self.hub.available:
            return
        key = event.raw.get("key")
        if key not in self.event_types:
            return
        attrs = event_attributes(event.raw, self.hub.api)
        # Distinct captured events have independent identities, even when
        # observed at the same timestamp resolution. A restored event
        # retains its original capture ID.
        attrs["event_capture_id"] = uuid4().hex
        self._attr_available = True
        self._trigger_event(key, attrs)
        self.async_write_ha_state()
