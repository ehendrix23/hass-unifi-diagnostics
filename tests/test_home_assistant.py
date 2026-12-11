"""Real HA config flow, sensor/recorder registration and reload lifecycle.

The existing UniFi integration is the external source boundary. Use the real
aiounifi Devices handler with a no-network controller and native HA config
entry lifecycle. No production credentials, devices or network requests.
"""
import asyncio
from copy import deepcopy
from pathlib import Path
import shutil
import tempfile
from types import MappingProxyType, SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from aiounifi.interfaces.devices import Devices
from aiounifi.interfaces.clients import Clients
from aiounifi.interfaces.clients_all import ClientsAll
from aiounifi.interfaces.events import EventHandler
from aiounifi.models.message import Message
from homeassistant import bootstrap, loader
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.util.dt import utcnow

from test_metrics import access_point, gateway, later

ROOT = Path(__file__).resolve().parents[1]
DOMAIN = "unifi_diagnostics"
SOURCE = "unifi-source-test"
MAC = "02:00:00:00:00:01"
BASEMENT = "02:00:00:00:00:02"
GATEWAY = "02:00:00:00:00:03"
WIRELESS = "02:00:00:00:00:11"
WIRED = "02:00:00:00:00:12"
OFFLINE = "02:00:00:00:00:13"


class ExistingUniFi:
    def __init__(self, raw_devices, clients=None, clients_all=None):
        self.controller = SimpleNamespace(
            messages=SimpleNamespace(subscribe=Mock(return_value=lambda: None)),
            request=AsyncMock(side_effect=AssertionError("Unexpected network request")),
        )
        self.devices = Devices(self.controller)
        self.clients = Clients(self.controller)
        self.clients_all = ClientsAll(self.controller)
        self.events = EventHandler(self.controller)
        for mac, raw in (clients or {}).items():
            self.clients.process_item(raw | {"mac": mac})
        for mac, raw in (clients_all or clients or {}).items():
            self.clients_all.process_item(raw | {"mac": mac})
        for mac, raw in raw_devices.items():
            self.devices.process_item(raw | {"mac": mac})
        self.coordinator = SimpleNamespace(last_update_success=True)
        self.available = True
        self.signal_reachable = f"unifi-reachable-{SOURCE}"
        self.api = SimpleNamespace(devices=self.devices, clients=self.clients,
                                   clients_all=self.clients_all, events=self.events)
        self.entity_loader = SimpleNamespace(
            get_data_update_coordinator=lambda _: self.coordinator,
            wireless_clients=SimpleNamespace(wireless_clients={WIRELESS, OFFLINE}),
        )

    def update(self, mac, raw):
        self.devices.process_item(raw | {"mac": mac})


class HomeAssistantTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.config = Path(self.temp.name)
        shutil.copytree(ROOT / "custom_components" / DOMAIN,
                        self.config / "custom_components" / DOMAIN)
        self.hass = HomeAssistant(str(self.config))
        self.hass.config.skip_pip = True
        loader.async_setup(self.hass)
        self.now = utcnow().timestamp()
        self.raw = access_point(self.now - 1, 2000)
        basement = deepcopy(self.raw)
        basement["name"] = "U7 Lite Basement"
        self.gateway = gateway(self.now - 1, 2000)
        self.gateway["port_table"].extend(
            {"port_idx": idx, "up": True, "speed": 1000,
             "tx_errors": 0, "rx_errors": idx, "tx_dropped": 0,
             "rx_dropped": 0} for idx in range(2, 5)
        )
        self.fixture = {MAC: self.raw, BASEMENT: basement, GATEWAY: self.gateway}
        self.hub = ExistingUniFi(self.fixture)
        self.all_hubs = [self.hub]

        async def setup_source(hass, entry):
            entry.runtime_data = self.hub

        # Native config entry state transitions still run; only the external
        # UniFi source and its network initialization are substituted.
        self.patches = [
            patch("homeassistant.components.unifi.async_setup_entry", setup_source),
            patch("homeassistant.components.unifi.async_unload_entry", AsyncMock(return_value=None)),
            patch("homeassistant.components.unifi.async_setup", AsyncMock(return_value=True)),
            patch("homeassistant.components.unifi_discovery.async_setup", AsyncMock(return_value=True)),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)
        self.clock = patch("custom_components.unifi_diagnostics.sensor.utcnow",
                           side_effect=lambda: __import__("datetime").datetime.fromtimestamp(
                               self.now, __import__("datetime").UTC))
        self.clock.start()
        self.addCleanup(self.clock.stop)
        self.addAsyncCleanup(self.stop_hass)
        config = {"homeassistant": {"name": "Isolated UniFi diagnostic test",
                  "latitude": 0, "longitude": 0, "time_zone": "UTC",
                  "unit_system": "metric"},
                  "recorder": {"db_url": f"sqlite:///{self.config / 'recorder.db'}",
                               "commit_interval": 0},
                  "sensor": {}, "event": {}}
        # Load the real Core, sensor and recorder setup paths without unrelated
        # default integrations (frontend, radio discovery, camera, etc.).
        with patch.object(bootstrap, "DEFAULT_INTEGRATIONS", set()):
            self.assertIs(await asyncio.wait_for(
                bootstrap.async_from_config_dict(config, self.hass), 30), self.hass)
        self.assertIn("recorder", self.hass.config.components)
        self.assertIn("sensor", self.hass.config.components)
        self.source = ConfigEntry(
            domain="unifi", title="Test site", data={}, options={}, source="user",
            entry_id=SOURCE, version=1, minor_version=1, unique_id="site",
            discovery_keys=MappingProxyType({}), subentries_data=(),
        )
        await self.hass.config_entries.async_add(self.source)
        await self.hass.async_block_till_done()
        self.assertEqual(self.source.state, ConfigEntryState.LOADED)
        for mac, raw in self.fixture.items():
            dr.async_get(self.hass).async_get_or_create(
                config_entry_id=SOURCE, connections={(dr.CONNECTION_NETWORK_MAC, mac)},
                name=raw["name"])
        await self.hass.async_start()
        await self.hass.async_block_till_done()
        flow = await self.hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "user"})
        self.assertEqual(flow["type"], "form", flow)
        created = await self.hass.config_entries.flow.async_configure(
            flow["flow_id"], {"source_entry": SOURCE})
        self.assertEqual(created["type"], "create_entry", created)
        self.entry = created["result"]
        await self.hass.async_block_till_done()
        self.assertEqual(self.entry.state, ConfigEntryState.LOADED)

    async def stop_hass(self):
        await asyncio.wait_for(self.hass.async_stop(force=True), 30)
        for hub in self.all_hubs:
            hub.controller.request.assert_not_called()

    @property
    def monitor(self):
        return self.entry.runtime_data

    def entity(self, suffix):
        return f"sensor.{DOMAIN}_u7_lite_office_2_4_ghz_{suffix}"

    def state(self, suffix):
        entity = self.hass.states.get(self.entity(suffix))
        self.assertIsNotNone(entity, self.entity(suffix))
        return entity.state

    async def advance(self, seconds, raw=None):
        self.now += seconds
        if raw is not None:
            self.raw = raw
            self.hub.update(MAC, raw)
        self.monitor.tick()
        await self.hass.async_block_till_done()

    async def test_native_registration_events_counter_rates_and_recorder(self):
        registry = er.async_get(self.hass)
        entries = er.async_entries_for_config_entry(registry, self.entry.entry_id)
        self.assertEqual(len([e for e in entries if e.domain == "sensor"]), 92)
        devices = dr.async_get(self.hass)
        self.assertEqual(len(dr.async_entries_for_config_entry(devices, SOURCE)), 3)
        companion = dr.async_entries_for_config_entry(devices, self.entry.entry_id)
        self.assertEqual(len(companion), 1)
        self.assertEqual(companion[0].entry_type, dr.DeviceEntryType.SERVICE)
        self.assertEqual(self.state("interference"), "36.7")
        self.assertEqual(self.state("tx_errors_per_minute"), "unavailable")
        nxt = later(self.raw)
        nxt["vap_table"][0]["tx_errors"] += 9
        nxt["radio_table_stats"][0]["cu_interf"] = 11
        before = self.hass.states.get(self.entity("interference"))
        self.hub.update(MAC, nxt)
        await self.hass.async_block_till_done()
        self.assertEqual(self.state("interference"), "36.7")
        await self.advance(30, nxt)
        self.assertEqual(self.state("interference"), "11")
        self.assertEqual(self.state("tx_errors_per_minute"), "18.0")
        state = self.hass.states.get(self.entity("interference"))
        self.assertEqual(state.attributes["unit_of_measurement"], "%")
        self.assertEqual(state.attributes["state_class"], "measurement")
        await self.advance(30)
        self.assertEqual(self.state("tx_errors_per_minute"), "18.0")
        self.assertIs(self.hass.states.get(self.entity("interference")), state)
        self.assertNotEqual(before.state, state.state)
        from homeassistant.components.recorder import get_instance, history
        recorder = get_instance(self.hass)
        await recorder.async_block_till_done()
        result = await recorder.async_add_executor_job(
            history.get_significant_states, self.hass,
            before.last_updated, None, [self.entity("interference")])
        self.assertIn("11", [item.state for item in result[self.entity("interference")]])

    async def test_source_disconnect_stale_recovery_and_reload(self):
        old_hub = self.hub
        self.assertEqual(len(old_hub.devices._subscribers["*"]), 1)
        self.hub.available = False
        async_dispatcher_send(self.hass, self.hub.signal_reachable)
        await self.hass.async_block_till_done()
        self.assertEqual(self.state("interference"), "unavailable")
        self.hub.available = True
        async_dispatcher_send(self.hass, self.hub.signal_reachable)
        await self.hass.async_block_till_done()
        self.assertEqual(self.state("interference"), "unavailable")
        await self.advance(30, later(self.raw))
        self.assertEqual(self.state("interference"), "36.7")
        self.assertEqual(self.state("tx_errors_per_minute"), "unavailable")
        await self.advance(121)
        self.assertEqual(self.state("interference"), "unavailable")
        await self.advance(0, later(self.raw, 121))
        self.assertEqual(self.state("interference"), "36.7")
        self.hub = ExistingUniFi({MAC: later(self.raw, 30)})
        self.all_hubs.append(self.hub)
        self.now += 30
        self.assertTrue(await self.hass.config_entries.async_reload(SOURCE))
        await self.hass.async_block_till_done()
        self.assertEqual(len(old_hub.devices._subscribers["*"]), 0)
        self.assertEqual(len(self.hub.devices._subscribers["*"]), 1)
        self.assertEqual(self.hass.states.get(
            f"sensor.{DOMAIN}_u7_lite_basement_2_4_ghz_interference").state, "unavailable")
        await self.advance(30, later(self.raw, 60))
        self.assertEqual(self.state("interference"), "36.7")
        self.assertTrue(await self.hass.config_entries.async_reload(self.entry.entry_id))
        await self.hass.async_block_till_done()
        self.assertEqual(len(self.hub.devices._subscribers["*"]), 1)
        monitor = self.monitor
        self.assertTrue(await self.hass.config_entries.async_unload(self.entry.entry_id))
        await self.hass.async_block_till_done()
        self.assertEqual(len(self.hub.devices._subscribers["*"]), 0)
        self.assertEqual(self.entry.state, ConfigEntryState.NOT_LOADED)
        self.assertTrue(monitor._stopped)
        self.assertEqual(monitor._unsubs, [])
        self.assertEqual(monitor._source_unsubs, [])
        self.assertEqual(monitor.sensors, {})
        # Entity.async_remove deliberately retains enabled registry entities
        # as restored/unavailable on config-entry unload, rather than deleting
        # their state or registry identity.
        state = self.hass.states.get(self.entity("interference"))
        self.assertEqual(state.state, "unavailable")
        self.assertIs(state.attributes.get("restored"), True)
        self.assertIsNotNone(er.async_get(self.hass).async_get(state.entity_id))
        self.hub.update(MAC, later(self.raw, 90))
        await self.hass.async_block_till_done()
        self.assertIs(self.hass.states.get(state.entity_id), state)

    async def test_duplicate_config_flow_aborts(self):
        flow = await self.hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "user"})
        duplicate = await self.hass.config_entries.flow.async_configure(
            flow["flow_id"], {"source_entry": SOURCE})
        self.assertEqual(duplicate["type"], "abort")
        self.assertEqual(duplicate["reason"], "already_configured")

    async def test_status_events_capture_only_owned_enabled_entity_transitions(self):
        status_event = "unifi_diagnostics_entity_status"
        seen = []
        remove = self.hass.bus.async_listen(status_event, lambda event: seen.append(dict(event.data)))
        self.addCleanup(remove)
        signal = self.entity("interference")
        self.hass.bus.async_fire("unifi_diagnostics_status_seed")
        await self.hass.async_block_till_done()
        snapshots = {row["entity_id"]: row for row in seen}
        self.assertEqual(snapshots[signal]["status"], "available")
        self.assertEqual(snapshots[signal]["kind"], "snapshot")
        self.assertEqual(snapshots[self.entity("tx_errors_per_minute")]["status"], "unavailable")
        self.assertEqual(len(snapshots), 93)
        seen.clear()
        # Normal numeric changes and unrelated entities generate no status events.
        changed = later(self.raw)
        changed["radio_table_stats"][0]["cu_interf"] = 12
        self.hass.states.async_set("sensor.unifi_diagnostics_unowned_example", "unknown")
        self.hass.states.async_set("sensor.unifi_diagnostics_unowned_example", "1")
        await self.advance(30, changed)
        self.assertFalse(any(row["entity_id"] == signal for row in seen))
        self.assertFalse(any(row["entity_id"].endswith("unowned_example") for row in seen))
        seen.clear()
        self.hub.available = False
        async_dispatcher_send(self.hass, self.hub.signal_reachable)
        await self.hass.async_block_till_done()
        matches = [row for row in seen if row["entity_id"] == signal]
        self.assertEqual(matches, [{"entity_id": signal, "status": "unavailable",
                                   "previous_status": "available", "kind": "transition"}])
        seen.clear()
        self.hub.available = True
        await self.advance(30, later(changed))
        matches = [row for row in seen if row["entity_id"] == signal]
        self.assertEqual(matches, [{"entity_id": signal, "status": "available",
                                   "previous_status": "unavailable", "kind": "transition"}])
        seen.clear()
        self.assertTrue(await self.hass.config_entries.async_reload(self.entry.entry_id))
        await self.hass.async_block_till_done()
        seen.clear()
        self.hass.bus.async_fire("unifi_diagnostics_status_seed")
        await self.hass.async_block_till_done()
        self.assertEqual(len([row for row in seen if row["entity_id"] == signal]), 1)

    async def test_network_events_are_immediate_sanitized_and_unsubscribed(self):
        from datetime import timedelta
        entity_id = f"event.{DOMAIN}_network_activity"
        self.assertIsNotNone(self.hass.states.get(entity_id))
        self.assertEqual(len(self.hub.events), 1)
        self.hub.clients.process_item({"mac": WIRELESS, "name": "Test IoT"})
        raw = {"key": "EVT_WU_Disconnected", "_id": "controller-event-123",
               "time": int(self.now * 1000), "client": WIRELESS, "ap": MAC,
               "channel": 6, "radio": "ng", "msg": "private payload",
               "arbitrary": {"secret": "must not be recorded"}}
        def deliver(data):
            self.hub.events.handler(Message.from_dict(
                {"meta": {"rc": "ok", "message": "events"}, "data": data}))
        history_start = utcnow() - timedelta(seconds=1)
        deliver(raw)
        await self.hass.async_block_till_done()
        first = self.hass.states.get(entity_id)
        self.assertEqual(first.attributes["event_type"], "EVT_WU_Disconnected")
        self.assertEqual(first.attributes["controller_event_id"], "controller-event-123")
        self.assertEqual(first.attributes["client_name"], "Test IoT")
        self.assertEqual(first.attributes["access_point"], "U7 Lite Office")
        self.assertEqual(first.attributes["channel"], 6)
        self.assertNotIn("msg", first.attributes)
        self.assertNotIn("arbitrary", first.attributes)
        self.assertNotIn("secret", str(first.attributes))
        deliver(raw | {"key": "EVT_AD_Login"})
        await self.hass.async_block_till_done()
        self.assertIs(self.hass.states.get(entity_id), first)
        deliver(raw | {"key": "EVT_WU_Connected", "_id": "controller-event-124"})
        await self.hass.async_block_till_done()
        second = self.hass.states.get(entity_id)
        self.assertNotEqual(first.state, second.state)
        self.assertEqual(second.attributes["event_type"], "EVT_WU_Connected")
        from homeassistant.components.recorder import get_instance, history
        from homeassistant.components.recorder.tasks import SynchronizeTask
        rec = get_instance(self.hass)
        committed = self.hass.loop.create_future()
        rec.queue_task(SynchronizeTask(committed))
        await asyncio.wait_for(committed, 10)
        recorded = await rec.async_add_executor_job(
            history.get_significant_states, self.hass, history_start,
            None, [entity_id], None, True, False)
        self.assertEqual([s.attributes.get("controller_event_id")
                          for s in recorded[entity_id]][-2:],
                         ["controller-event-123", "controller-event-124"])
        old_hub = self.hub
        self.hub = ExistingUniFi(self.fixture)
        self.all_hubs.append(self.hub)
        self.assertTrue(await self.hass.config_entries.async_reload(SOURCE))
        await self.hass.async_block_till_done()
        self.assertEqual(len(old_hub.events), 0)
        self.assertEqual(len(self.hub.events), 1)
        self.assertTrue(await self.hass.config_entries.async_reload(self.entry.entry_id))
        await self.hass.async_block_till_done()
        self.assertEqual(len(self.hub.events), 1)
        self.assertTrue(await self.hass.config_entries.async_unload(self.entry.entry_id))
        await self.hass.async_block_till_done()
        self.assertEqual(len(self.hub.events), 0)

    async def test_client_catalog_opt_in_and_native_registry_lifecycle(self):
        wireless = {
            "name": "Test IoT", "is_wired": False, "signal": -52, "noise": -94,
            "channel": 6, "radio": "ng", "channel_width": 20, "ap_mac": MAC,
            "last_seen": self.now, "_last_seen_by_uap": self.now,
            "latest_assoc_time": self.now - 50, "assoc_time": self.now - 90,
            "disconnect_timestamp": self.now - 200, "wifi_tx_retries_percentage": 12,
            "tx_rate": 65000, "rx_rate": 72000, "satisfaction": 94,
            "wifi_tx_dropped": 2, "tx_bytes": 2000000000, "rx_bytes": 1000000000,
        }
        wired = {"name": "Test Server", "is_wired": True, "sw_mac": GATEWAY,
                 "sw_port": 4, "wired_rate_mbps": 1000, "last_seen": self.now,
                 "_last_seen_by_usw": self.now, "wired-rx_bytes": 7000,
                 "wired-tx_bytes": 9000}
        old = {"name": "Offline device", "is_wired": True,
               "last_seen": self.now - 5000}
        self.hub.clients.process_item(wireless | {"mac": WIRELESS})
        self.hub.clients.process_item(wired | {"mac": WIRED})
        self.hub.clients_all.process_item(old | {"mac": OFFLINE})
        await self.advance(0)
        registry = er.async_get(self.hass)
        entries = er.async_entries_for_config_entry(registry, self.entry.entry_id)
        client_entries = [e for e in entries if ":client:" in e.unique_id]
        self.assertGreater(len(client_entries), 20)
        self.assertEqual({e.unique_id.split(":client:")[1].rsplit(":", 1)[0]
                          for e in client_entries}, {WIRELESS, WIRED, OFFLINE})
        self.assertTrue(all(e.disabled_by == er.RegistryEntryDisabler.INTEGRATION
                            for e in client_entries))
        self.assertTrue(all(self.hass.states.get(e.entity_id) is None
                            for e in client_entries))
        self.assertEqual(len({e.device_id for e in client_entries}), 3)
        self.assertEqual(self.monitor.clients.active, {})
        from custom_components.unifi_diagnostics import clients
        with patch.object(clients, "read_metric", wraps=clients.read_metric) as read:
            await self.advance(30)
            read.assert_not_called()

        def entry(mac, metric):
            return next(e for e in client_entries
                        if e.unique_id.endswith(f":client:{mac}:{metric}"))
        signal = entry(WIRELESS, "signal")
        ap = entry(WIRELESS, "access_point")
        snr = entry(WIRELESS, "snr")
        link = entry(WIRED, "link_speed")
        for enabled in (signal, ap, snr, link):
            registry.async_update_entity(enabled.entity_id, disabled_by=None)
        # Core schedules a config-entry reload on enable. Invoke the same
        # supported reload path here without waiting 30 seconds.
        wireless.update(last_seen=self.now, _last_seen_by_uap=self.now)
        wired.update(last_seen=self.now, _last_seen_by_usw=self.now)
        self.hub.clients.process_item(wireless | {"mac": WIRELESS})
        self.hub.clients.process_item(wired | {"mac": WIRED})
        self.assertTrue(await self.hass.config_entries.async_reload(self.entry.entry_id))
        await self.hass.async_block_till_done()
        await self.advance(0)
        self.assertEqual(self.hass.states.get(signal.entity_id).state, "-52")
        self.assertEqual(self.hass.states.get(ap.entity_id).state, "U7 Lite Office")
        self.assertEqual(self.hass.states.get(snr.entity_id).state, "42")
        self.assertEqual(self.hass.states.get(link.entity_id).state, "1000")
        self.assertIsNone(self.hass.states.get(entry(WIRELESS, "noise").entity_id))
        self.assertEqual(sum(len(v) for v in self.monitor.clients.active.values()), 4)
        with patch.object(clients, "read_metric", wraps=clients.read_metric) as read:
            await self.advance(30)
            self.assertEqual(read.call_count, 4)
        self.hub.clients.remove_item({"mac": WIRELESS})
        await self.advance(0)
        self.assertEqual(self.hass.states.get(signal.entity_id).state, "unavailable")
        self.assertEqual(self.hass.states.get(ap.entity_id).state, "unavailable")
        registry.async_update_entity(link.entity_id, disabled_by=er.RegistryEntryDisabler.USER)
        await self.hass.async_block_till_done()
        self.assertNotIn(WIRED, self.monitor.clients.active)
        self.assertTrue(await self.hass.config_entries.async_reload(self.entry.entry_id))
        await self.hass.async_block_till_done()
        self.assertIsNone(registry.async_get(signal.entity_id).disabled_by)
        self.assertEqual(registry.async_get(link.entity_id).disabled_by,
                         er.RegistryEntryDisabler.USER)

    async def test_wan_native_counters_and_long_term_statistics(self):
        download = f"sensor.{DOMAIN}_cloud_gateway_max_wan_1_downloaded_data"
        upload = f"sensor.{DOMAIN}_cloud_gateway_max_wan_1_uploaded_data"
        initial = self.hass.states.get(download)
        self.assertIsNotNone(initial)
        self.assertEqual(initial.attributes["device_class"], "data_size")
        self.assertEqual(initial.attributes["state_class"], "total_increasing")
        self.assertEqual(initial.attributes["unit_of_measurement"], "GB")
        self.assertEqual(float(initial.state), 1084)
        self.assertEqual(float(self.hass.states.get(upload).state), 372)

        # Drive real aiounifi cache updates, the companion's publication path,
        # and HA Recorder; the large initial cumulative value is a baseline.
        updated = later(self.gateway)
        updated["wan1"]["rx_bytes"] += 250000000
        updated["wan1"]["tx_bytes"] += 125000000
        self.hub.update(GATEWAY, updated)
        await self.advance(30)
        self.assertAlmostEqual(float(self.hass.states.get(download).state), 1084.25)
        self.assertAlmostEqual(float(self.hass.states.get(upload).state), 372.125)
        reset = later(updated)
        reset["uptime"] = 30
        reset["wan1"]["rx_bytes"] = 50000000
        reset["wan1"]["tx_bytes"] = 20000000
        self.hub.update(GATEWAY, reset)
        await self.advance(30)
        self.assertAlmostEqual(float(self.hass.states.get(download).state), 0.05)
        self.assertAlmostEqual(float(self.hass.states.get(upload).state), 0.02)

        result = await self.wan_statistics(initial, download, upload)
        self.assertAlmostEqual(result[download][-1]["sum"], 0.30, places=6)
        self.assertAlmostEqual(result[upload][-1]["sum"], 0.145, places=6)

    async def test_wan_reconnect_reload_and_zero_reset_preserve_statistics(self):
        download = f"sensor.{DOMAIN}_cloud_gateway_max_wan_1_downloaded_data"
        upload = f"sensor.{DOMAIN}_cloud_gateway_max_wan_1_uploaded_data"
        initial = self.hass.states.get(download)
        updated = later(self.gateway)
        updated["wan1"]["rx_bytes"] += 250000000
        updated["wan1"]["tx_bytes"] += 125000000
        self.hub.update(GATEWAY, updated)
        await self.advance(30)
        # Losing the UniFi session does not itself establish a counter reset.
        self.hub.available = False
        async_dispatcher_send(self.hass, self.hub.signal_reachable)
        await self.hass.async_block_till_done()
        self.assertEqual(self.hass.states.get(download).state, "unavailable")
        self.assertEqual(self.hass.states.get(upload).state, "unavailable")
        await self.advance(30)
        self.assertTrue(await self.hass.config_entries.async_reload(self.entry.entry_id))
        await self.hass.async_block_till_done()
        self.assertEqual(self.hass.states.get(download).state, "unavailable")
        reconnect = later(updated, 60)
        reconnect["wan1"]["rx_bytes"] += 100000000
        reconnect["wan1"]["tx_bytes"] += 50000000
        self.hub.update(GATEWAY, reconnect)
        self.hub.available = True
        await self.advance(30)
        self.assertAlmostEqual(float(self.hass.states.get(download).state), 1084.35)
        self.assertAlmostEqual(float(self.hass.states.get(upload).state), 372.175)
        # A gateway reset while the source is unavailable must not be
        # interpreted as negative usage or as a new initial baseline.
        self.hub.available = False
        async_dispatcher_send(self.hass, self.hub.signal_reachable)
        await self.hass.async_block_till_done()
        self.assertEqual(self.hass.states.get(download).state, "unavailable")
        reset = later(reconnect, 30)
        reset["uptime"] = 1
        reset["wan1"]["rx_bytes"] = 0
        reset["wan1"]["tx_bytes"] = 0
        self.now += 30
        self.hub = ExistingUniFi({GATEWAY: reset})
        self.all_hubs.append(self.hub)
        self.assertTrue(await self.hass.config_entries.async_reload(SOURCE))
        await self.hass.async_block_till_done()
        # Require a sample after the source has reloaded.
        zero = later(reset)
        self.hub.update(GATEWAY, zero)
        await self.advance(30)
        self.assertEqual(float(self.hass.states.get(download).state), 0)
        self.assertEqual(float(self.hass.states.get(upload).state), 0)
        after = later(zero)
        after["wan1"]["rx_bytes"] = 50000000
        after["wan1"]["tx_bytes"] = 20000000
        self.hub.update(GATEWAY, after)
        await self.advance(30)
        self.assertAlmostEqual(float(self.hass.states.get(download).state), 0.05)
        self.assertAlmostEqual(float(self.hass.states.get(upload).state), 0.02)
        result = await self.wan_statistics(initial, download, upload)
        self.assertAlmostEqual(result[download][-1]["sum"], 0.40, places=6)
        self.assertAlmostEqual(result[upload][-1]["sum"], 0.195, places=6)

    async def wan_statistics(self, initial, download, upload):
        from datetime import timedelta
        from homeassistant.components.recorder import get_instance, statistics
        from homeassistant.components.recorder.tasks import StatisticsTask, SynchronizeTask

        recorder = get_instance(self.hass)
        await recorder.async_block_till_done()
        start = initial.last_updated.replace(
            minute=(initial.last_updated.minute // 5) * 5, second=0, microsecond=0)
        end = utcnow()
        bucket = start
        while bucket <= end:
            recorder.queue_task(StatisticsTask(bucket, False))
            # A statistics task may already be running with an empty queue.
            # Explicitly synchronize after it before querying the database.
            committed = self.hass.loop.create_future()
            recorder.queue_task(SynchronizeTask(committed))
            await asyncio.wait_for(committed, 10)
            bucket += timedelta(minutes=5)
        return await recorder.async_add_executor_job(
            statistics.statistics_during_period, self.hass, start, bucket,
            {download, upload}, "5minute", None, {"sum", "state"})
