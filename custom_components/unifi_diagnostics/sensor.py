"""Native diagnostic sensors backed solely by cached UniFi device updates."""

from collections.abc import Mapping
import logging

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigEntryState,
    SIGNAL_CONFIG_ENTRY_CHANGED,
)
from homeassistant.const import EntityCategory, UnitOfInformation
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.util import slugify
from homeassistant.util.dt import utcnow

from .const import CONF_SOURCE_ENTRY, DOMAIN, SAMPLE_INTERVAL, SUPPORTED_TYPES
from .clients import ClientDiagnostics
from .metrics import Reading, Sampler, is_fresh

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities):
    monitor = Monitor(hass, entry, async_add_entities)
    entry.runtime_data = monitor
    entry.async_on_unload(monitor.stop)
    monitor.start()


class DiagnosticSensor(SensorEntity):
    _attr_should_poll = False
    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, source_id, device_id, name, key, reading: Reading):
        label = f"{name} {reading.scope_label} {reading.label}"
        self._attr_name = label
        self.entity_id = f"sensor.{DOMAIN}_{slugify(label)}"
        self._attr_unique_id = f"{source_id}:{device_id}:{key[0]}:{key[1]}"
        self._attr_native_unit_of_measurement = reading.unit
        if reading.total_increasing:
            self._attr_state_class = SensorStateClass.TOTAL_INCREASING
            self._attr_device_class = SensorDeviceClass.DATA_SIZE
            self._attr_suggested_unit_of_measurement = UnitOfInformation.GIGABYTES
            self._attr_suggested_display_precision = 3
        else:
            self._attr_state_class = SensorStateClass.MEASUREMENT if reading.measurement else None
            if reading.device_class is not None:
                self._attr_device_class = SensorDeviceClass(reading.device_class)
        # HA 2026.12 device ownership is per config entry. A logical service
        # device avoids creating duplicate records for the physical APs.
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, source_id)},
            name="UniFi Network Diagnostics",
            entry_type=DeviceEntryType.SERVICE,
        )
        self._attr_native_value = reading.value
        self._attr_available = reading.value is not None
        self._registered = False

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        self._registered = True

    async def async_will_remove_from_hass(self):
        self._registered = False
        await super().async_will_remove_from_hass()

    @callback
    def publish(self, value):
        if self._attr_native_value == value and self._attr_available == (value is not None):
            return
        self._attr_native_value = value
        self._attr_available = value is not None
        if self._registered:
            self.async_write_ha_state()


class Monitor:
    """One event subscription, one coalescing/freshness timer, no API requests."""

    def __init__(self, hass, entry, add_entities):
        self.hass = hass
        self.entry = entry
        self.source_id = entry.data[CONF_SOURCE_ENTRY]
        self.add_entities = add_entities
        self.sampler = Sampler()
        self.clients = ClientDiagnostics(hass, self.source_id, add_entities)
        self.sensors = {}
        self.hub = None
        self.handler = None
        self.coordinator = None
        self._source_unsubs = []
        self._unsubs = []
        self._dirty = set()
        self._observed = {}
        self._floor = None
        self._down = False
        self._stopped = False

    @callback
    def start(self):
        self._unsubs.extend((
            async_dispatcher_connect(
                self.hass, SIGNAL_CONFIG_ENTRY_CHANGED, self._entry_changed
            ),
            async_track_time_interval(
                self.hass, self.tick, SAMPLE_INTERVAL, name=DOMAIN
            ),
        ))
        self.tick()

    @callback
    def stop(self):
        if self._stopped:
            return
        self._stopped = True
        self._detach()
        self.clients.stop()
        for unsubscribe in self._unsubs:
            unsubscribe()
        self._unsubs.clear()
        self.sensors.clear()

    @callback
    def _detach(self):
        self.clients.detach()
        for unsubscribe in self._source_unsubs:
            unsubscribe()
        self._source_unsubs.clear()
        self.hub = self.handler = self.coordinator = None
        self._dirty.clear()
        self._observed.clear()
        self.sampler.reset()

    @callback
    def _entry_changed(self, change, entry):
        if entry.entry_id == self.source_id:
            self.tick()

    @callback
    def _device_event(self, event, device_id):
        # Callbacks can run much more often than the desired publication rate.
        # Retain only the identifier, never the raw message.
        self._dirty.add(device_id)

    @callback
    def _reachable(self):
        self.tick()

    @callback
    def _bind(self):
        source = self.hass.config_entries.async_get_entry(self.source_id)
        hub = (getattr(source, "runtime_data", None)
               if source and source.domain == "unifi"
               and source.state is ConfigEntryState.LOADED else None)
        if hub is self.hub:
            return
        # A replacement runtime must not retain measurements from the old
        # handler, even if the source's unloaded state was not observed.
        if self.hub is not None:
            self._invalidate_all(utcnow().timestamp())
        self._detach()
        if hub is None:
            return
        # Explicit compatibility boundary: these are native UniFi internals.
        # Do not fetch data or create a coordinator/listener that adds polling.
        handler = getattr(getattr(hub, "api", None), "devices", None)
        loader = getattr(hub, "entity_loader", None)
        signal = getattr(hub, "signal_reachable", None)
        if handler is None or loader is None or signal is None:
            _LOGGER.warning("UniFi runtime has an unsupported diagnostics interface")
            return
        try:
            coordinator = loader.get_data_update_coordinator(handler)
            unsubscribe = handler.subscribe(self._device_event)
        except (AttributeError, KeyError, TypeError):
            _LOGGER.warning("UniFi runtime has an unsupported diagnostics interface")
            return
        self.hub = hub
        self.handler = handler
        self.coordinator = coordinator
        self._source_unsubs.extend((
            unsubscribe,
            async_dispatcher_connect(self.hass, signal, self._reachable),
        ))
        self._dirty.update(handler)
        self.clients.attach(hub)

    @callback
    def _invalidate_device(self, device_id):
        self.sampler.reset(device_id)
        self._observed.pop(device_id, None)
        for key, sensor in self.sensors.items():
            if key[0] == device_id:
                sensor.publish(None)

    @callback
    def _invalidate_all(self, now):
        if not self._down:
            self._down = True
            self._floor = now
        self.sampler.reset()
        self._observed.clear()
        for sensor in self.sensors.values():
            sensor.publish(None)
        self.clients.invalidate()

    @callback
    def tick(self, _now=None):
        if self._stopped or self.entry.state is ConfigEntryState.UNLOAD_IN_PROGRESS:
            return
        now = utcnow().timestamp()
        self._bind()
        if (self.hub is None or not self.hub.available
                or not self.coordinator.last_update_success):
            self._invalidate_all(now)
            return
        self._down = False
        self.clients.tick(now, self._floor)
        seen_devices = set()
        new_sensors = []
        for device_id, device in self.handler.items():
            raw = device.raw
            if not isinstance(raw, Mapping) or raw.get("type") not in SUPPORTED_TYPES:
                continue
            if not is_fresh(raw, now, self._floor):
                self._invalidate_device(device_id)
                continue
            seen_devices.add(device_id)
            if (device_id not in self._dirty
                    and self._observed.get(device_id) == raw["last_seen"]):
                continue
            self._observed[device_id] = raw["last_seen"]
            name = raw.get("name")
            if not isinstance(name, str) or not name.strip():
                name = raw.get("model") or "UniFi device"
            readings = self.sampler.sample(device_id, raw)
            for key, sensor in self.sensors.items():
                if key[0] == device_id and key[1:] not in readings:
                    sensor.publish(None)
            for key, reading in readings.items():
                full_key = (device_id, *key)
                if (sensor := self.sensors.get(full_key)) is None:
                    sensor = DiagnosticSensor(self.source_id, device_id, name, key, reading)
                    self.sensors[full_key] = sensor
                    new_sensors.append(sensor)
                else:
                    sensor.publish(reading.value)
        for device_id in set(self._observed) - seen_devices:
            self._invalidate_device(device_id)
        self._dirty.clear()
        if new_sensors:
            self.add_entities(new_sensors)
