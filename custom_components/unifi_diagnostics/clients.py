"""Opt-in client diagnostics over the existing UniFi caches.

Discovery uses metadata only. The HA registry owns enablement, identity and
user naming; only entities actually added to HA are sampled. No client control,
network requests, restored measurement values or raw snapshots are retained.
"""
from dataclasses import dataclass
from datetime import UTC, datetime
import logging
import math
import re

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.const import EntityCategory
from homeassistant.core import callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.util import slugify

from .const import DOMAIN, MAX_SAMPLE_AGE
from .metrics import number

_LOGGER = logging.getLogger(__name__)
_MAC = re.compile(r"^[0-9a-f]{2}(?::[0-9a-f]{2}){5}$")


@dataclass(frozen=True, slots=True)
class Metric:
    key: str
    label: str
    unit: str | None = None
    device_class: SensorDeviceClass | None = None
    measurement: bool = False


COMMON = (
    Metric("observation", "Observation"),
    Metric("last_seen", "Last seen", device_class=SensorDeviceClass.TIMESTAMP),
    Metric("association", "Last association", device_class=SensorDeviceClass.TIMESTAMP),
    Metric("disconnection", "Last disconnection", device_class=SensorDeviceClass.TIMESTAMP),
    Metric("received_bytes", "Received byte counter", "B", SensorDeviceClass.DATA_SIZE),
    Metric("transmitted_bytes", "Transmitted byte counter", "B", SensorDeviceClass.DATA_SIZE),
)
WIRELESS = (
    Metric("access_point", "Access point"),
    Metric("band", "Radio band"),
    Metric("channel", "Channel"),
    Metric("channel_width", "Channel width", "MHz"),
    Metric("signal", "Signal", "dBm", SensorDeviceClass.SIGNAL_STRENGTH, True),
    Metric("noise", "Noise floor", "dBm", SensorDeviceClass.SIGNAL_STRENGTH, True),
    Metric("snr", "Signal to noise ratio", "dB", measurement=True),
    Metric("tx_retries", "TX retries", "%", measurement=True),
    Metric("tx_dropped", "TX dropped packet counter"),
    Metric("tx_packets", "TX packet counter"),
    Metric("rx_packets", "RX packet counter"),
    Metric("tx_rate", "TX PHY rate", "Mbit/s", SensorDeviceClass.DATA_RATE, True),
    Metric("rx_rate", "RX PHY rate", "Mbit/s", SensorDeviceClass.DATA_RATE, True),
    Metric("experience", "Wi-Fi experience", "%", measurement=True),
)
WIRED = (
    Metric("switch", "Connected switch"),
    Metric("port", "Switch port"),
    Metric("link_speed", "Link speed", "Mbit/s", SensorDeviceClass.DATA_RATE),
)
METRICS = {m.key: m for m in (*COMMON, *WIRELESS, *WIRED)}
WIRELESS_KEYS = frozenset(m.key for m in WIRELESS)
WIRED_KEYS = frozenset(m.key for m in WIRED)
BANDS = {"ng": "2.4 GHz", "na": "5 GHz", "6e": "6 GHz", "6g": "6 GHz"}


def client_name(raw, mac):
    for field in ("name", "hostname"):
        value = raw.get(field)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return mac


def timestamp(value, now):
    value = number(value)
    if value is None or not 0 < value <= now + 5:
        return None
    return datetime.fromtimestamp(value, UTC)


def fresh_stamp(value, now, floor=None):
    value = number(value)
    return bool(value is not None and value > 0
                and -5 <= now - value <= MAX_SAMPLE_AGE
                and (floor is None or value >= floor))


def signed_dbm(value):
    if type(value) not in (int, float) or not math.isfinite(value):
        return None
    return value if -150 <= value < 0 else None


def device_name(devices, mac):
    if not isinstance(mac, str) or not mac:
        return None
    item = devices.get(mac)
    return client_name(item.raw, mac) if item is not None else mac


def read_metric(key, raw, devices, now, floor, known_wireless=False):
    """Return only the requested metric, never substitute zero for missing data."""
    if raw is None:
        return "not_in_current_cache" if key == "observation" else None
    wired = raw.get("is_wired")
    stamp = raw.get("last_seen")
    # UniFi may label an offline, known wireless client as wired. Do not use
    # gateway-only last_seen to claim a live wireless link in that case.
    wireless = wired is False
    transport_stamp = raw.get("_last_seen_by_uap" if wireless else "_last_seen_by_usw")
    current = (type(wired) is bool and fresh_stamp(stamp, now, floor)
               and fresh_stamp(transport_stamp, now, floor)
               and (not wired or not known_wireless
                    or bool(number(raw.get("wired_rate_mbps")))))
    if key == "observation":
        return "recently_seen" if current else "not_recently_seen"
    if key == "last_seen":
        return timestamp(stamp, now)
    if key == "association":
        return timestamp(raw.get("latest_assoc_time"), now)
    if key == "disconnection":
        return timestamp(raw.get("disconnect_timestamp"), now)
    if not current or (key in WIRELESS_KEYS and not wireless) or (key in WIRED_KEYS and not wired):
        return None
    if key in ("received_bytes", "transmitted_bytes"):
        field = "rx_bytes" if key == "received_bytes" else "tx_bytes"
        return number(raw.get(("wired-" if wired else "") + field), integer=True)
    if key == "access_point":
        return device_name(devices, raw.get("ap_mac"))
    if key == "switch":
        return device_name(devices, raw.get("sw_mac"))
    if key == "band":
        return BANDS.get(raw.get("radio"))
    if key in ("signal", "noise"):
        return signed_dbm(raw.get(key))
    if key == "snr":
        signal, noise = signed_dbm(raw.get("signal")), signed_dbm(raw.get("noise"))
        return signal - noise if signal is not None and noise is not None else None
    if key in ("tx_rate", "rx_rate"):
        # Legacy stat/sta PHY rates are reported in decimal kbit/s.
        value = number(raw.get(key))
        return value / 1000 if value is not None else None
    fields = {"tx_retries": "wifi_tx_retries_percentage",
              "tx_dropped": "wifi_tx_dropped", "experience": "satisfaction",
              "link_speed": "wired_rate_mbps", "port": "sw_port"}
    value = number(raw.get(fields.get(key, key)),
                   100 if key in ("tx_retries", "experience") else None,
                   integer=key not in ("tx_retries", "experience"))
    if key in ("channel", "channel_width", "link_speed") and value == 0:
        return None
    return value


class ClientDiagnosticSensor(SensorEntity):
    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False

    def __init__(self, owner, mac, name, metric):
        self.owner = owner
        self.mac = mac
        self.metric = metric
        self._attr_name = metric.label
        self._attr_unique_id = owner.unique_id(mac, metric.key)
        self.entity_id = f"sensor.{DOMAIN}_client_{slugify(name)}_{metric.key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{owner.source_id}:client:{mac}")},
            name=f"{name} (UniFi diagnostics)",
            entry_type=DeviceEntryType.SERVICE,
        )
        self._attr_native_unit_of_measurement = metric.unit
        self._attr_device_class = metric.device_class
        self._attr_state_class = SensorStateClass.MEASUREMENT if metric.measurement else None
        self._attr_native_value = None
        self._attr_available = False

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        self.owner.activate(self)
        self.async_on_remove(lambda: self.owner.deactivate(self))

    @callback
    def publish(self, value):
        if self._attr_native_value == value and self._attr_available == (value is not None):
            return
        self._attr_native_value = value
        self._attr_available = value is not None
        self.async_write_ha_state()


class ClientDiagnostics:
    """Register all known clients, sample only active entities."""

    def __init__(self, hass, source_id, add_entities):
        self.hass = hass
        self.source_id = source_id
        self.add_entities = add_entities
        self.active = {}
        self._known = set()
        self._dirty = set()
        self._unsubs = []
        self.hub = self.clients = self.clients_all = self.coordinator = None

    def unique_id(self, mac, key):
        return f"{self.source_id}:client:{mac}:{key}"

    @callback
    def activate(self, sensor):
        self.active.setdefault(sensor.mac, {})[sensor.metric.key] = sensor

    @callback
    def deactivate(self, sensor):
        active = self.active.get(sensor.mac)
        if active is None:
            return
        if active.get(sensor.metric.key) is sensor:
            active.pop(sensor.metric.key)
        if not active:
            self.active.pop(sensor.mac, None)

    @callback
    def _changed(self, _event, mac):
        self._dirty.add(mac)

    @callback
    def attach(self, hub):
        self.detach()
        clients = getattr(hub.api, "clients", None)
        clients_all = getattr(hub.api, "clients_all", None)
        if clients is None or clients_all is None:
            _LOGGER.warning("UniFi client caches are unavailable")
            return
        try:
            coordinator = hub.entity_loader.get_data_update_coordinator(clients)
            self._unsubs.append(clients.subscribe(self._changed))
            self._unsubs.append(clients_all.subscribe(self._changed))
        except (AttributeError, KeyError, TypeError):
            self.detach()
            _LOGGER.warning("Unsupported UniFi client cache interface")
            return
        self.hub, self.clients, self.clients_all = hub, clients, clients_all
        self.coordinator = coordinator
        self._dirty.update(clients_all)
        self._dirty.update(clients)

    @callback
    def invalidate(self):
        for sensors in self.active.values():
            for sensor in sensors.values():
                sensor.publish(None)

    @callback
    def detach(self):
        for unsubscribe in self._unsubs:
            unsubscribe()
        self._unsubs.clear()
        self._dirty.clear()
        self.hub = self.clients = self.clients_all = self.coordinator = None
        self.invalidate()

    @callback
    def stop(self):
        self.detach()
        self.active.clear()
        self._known.clear()

    def _known_wireless(self, mac):
        cache = getattr(self.hub.entity_loader, "wireless_clients", None)
        return mac in getattr(cache, "wireless_clients", ())

    @callback
    def tick(self, now, floor):
        if self.hub is None or not self.hub.available or not self.coordinator.last_update_success:
            self.invalidate()
            return
        registry = er.async_get(self.hass)
        new = []
        for mac in self._dirty:
            if not isinstance(mac, str) or not _MAC.fullmatch(mac) or mac in self.hub.api.devices:
                continue
            item = self.clients.get(mac) or self.clients_all.get(mac)
            if item is None:
                continue
            raw = item.raw
            name = client_name(raw, mac)
            metrics = list(COMMON)
            if raw.get("is_wired") is False or self._known_wireless(mac) or raw.get("last_radio") in BANDS:
                metrics.extend(WIRELESS)
            # A client may have used both media. Offer wired metrics when
            # explicitly observed wired, not just the historic wired bug.
            if raw.get("is_wired") is True and (not self._known_wireless(mac)
                                                or number(raw.get("wired_rate_mbps"))):
                metrics.extend(WIRED)
            for metric in metrics:
                uid = self.unique_id(mac, metric.key)
                if uid in self._known:
                    continue
                self._known.add(uid)
                entity_id = registry.async_get_entity_id("sensor", DOMAIN, uid)
                entry = registry.async_get(entity_id) if entity_id else None
                if entry is not None and entry.disabled:
                    continue
                new.append(ClientDiagnosticSensor(self, mac, name, metric))
        self._dirty.clear()
        if new:
            self.add_entities(new)
        for mac, sensors in self.active.items():
            item = self.clients.get(mac)
            raw = item.raw if item is not None else None
            known_wireless = self._known_wireless(mac)
            for key, sensor in sensors.items():
                sensor.publish(read_metric(key, raw, self.hub.api.devices,
                                           now, floor, known_wireless))
