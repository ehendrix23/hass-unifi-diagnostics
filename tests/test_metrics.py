"""Focused tests for fresh, read-only UniFi radio and link observations."""
from copy import deepcopy
import unittest

from custom_components.unifi_diagnostics.metrics import Sampler, is_fresh


def access_point(stamp=1000, uptime=500, channel=1):
    return {
        "adopted": True, "state": 1, "type": "uap", "name": "U7 Lite Office",
        "last_seen": stamp, "uptime": uptime,
        "radio_table_stats": [
            {"name": "wifi0", "radio": "ng", "state": "RUN", "channel": channel,
             "bw": 20, "cu_total": 59.7, "cu_interf": 36.7, "cu_self_rx": 4,
             "cu_self_tx": 19, "tx_retries_pct": 16.3, "num_sta": 15},
            {"name": "wifi1", "radio": "na", "state": "RUN", "channel": 100,
             "bw": 80, "cu_total": 8, "cu_interf": 5, "cu_self_rx": 1,
             "cu_self_tx": 2, "tx_retries_pct": 6.7, "num_sta": 9},
        ],
        "vap_table": [
            {"name": "wifi0ap2", "radio_name": "wifi0", "radio": "ng",
             "state": "RUN", "tx_errors": 100, "rx_errors": 300,
             "tx_dropped": 0, "rx_dropped": 9},
            {"name": "wifi0ap3", "radio_name": "wifi0", "radio": "ng",
             "state": "RUN", "tx_errors": 25, "rx_errors": 40,
             "tx_dropped": 1, "rx_dropped": 2},
            {"name": "wifi1ap4", "radio_name": "wifi1", "radio": "na",
             "state": "RUN", "tx_errors": 400, "rx_errors": 600,
             "tx_dropped": 2, "rx_dropped": 10},
        ],
        "uplink": {"up": True, "speed": 2500, "tx_errors": 2, "rx_errors": 3,
                   "tx_dropped": 1, "rx_dropped": 4},
    }


def later(raw, seconds=30):
    result = deepcopy(raw)
    result["last_seen"] += seconds
    result["uptime"] += seconds
    return result


def value(data, scope, metric):
    return data[(scope, metric)].value


def gateway(stamp=1000, uptime=500):
    wan = {"port_idx": 5, "ifname": "eth4", "up": True, "is_uplink": True,
           "speed": 1000, "rx_bytes": 1084000000000, "tx_bytes": 372000000000,
           "rx_errors": 0, "tx_errors": 0, "rx_dropped": 0, "tx_dropped": 0}
    return {
        "name": "Cloud Gateway Max", "type": "udm", "state": 1,
        "adopted": True, "last_seen": stamp, "uptime": uptime,
        "port_table": [
            {"port_idx": 1, "ifname": "eth0", "up": True, "is_uplink": False,
             "speed": 2500, "rx_bytes": 4000000000000, "tx_bytes": 5000000000000},
            dict(wan),
        ],
        "wan1": dict(wan), "uplink": dict(wan),
        # The device-level counters on the live gateway have the opposite
        # direction to its WAN interface counters; never use these.
        "rx_bytes": wan["tx_bytes"], "tx_bytes": wan["rx_bytes"],
    }


class MetricsTests(unittest.TestCase):
    def setUp(self):
        self.sampler = Sampler()
        self.raw = access_point()

    def test_per_radio_gauges_and_link(self):
        data = self.sampler.sample("ap", self.raw)
        self.assertEqual(value(data, "radio:wifi0", "channel"), 1)
        self.assertEqual(value(data, "radio:wifi0", "interference"), 36.7)
        self.assertEqual(value(data, "radio:wifi0", "airtime"), 59.7)
        self.assertEqual(value(data, "radio:wifi0", "tx_retries"), 16.3)
        self.assertEqual(value(data, "radio:wifi1", "channel_width"), 80)
        self.assertEqual(value(data, "radio:wifi1", "clients"), 9)
        self.assertEqual(value(data, "uplink", "link_speed"), 2500)
        self.assertEqual(value(data, "uplink", "link_state"), "up")
        self.assertIsNone(value(data, "radio:wifi0", "tx_errors_per_minute"))

    def test_per_vap_rates_and_no_cross_band_counting(self):
        self.sampler.sample("ap", self.raw)
        nxt = later(self.raw, 20)
        nxt["vap_table"][0]["tx_errors"] += 4
        nxt["vap_table"][1]["tx_errors"] += 3
        nxt["vap_table"][2]["tx_errors"] += 11
        nxt["uplink"]["rx_errors"] += 2
        data = self.sampler.sample("ap", nxt)
        self.assertEqual(value(data, "radio:wifi0", "tx_errors_per_minute"), 21)
        self.assertEqual(value(data, "radio:wifi1", "tx_errors_per_minute"), 33)
        self.assertEqual(value(data, "uplink", "rx_errors_per_minute"), 6)
        self.assertEqual(value(data, "radio:wifi0", "rx_errors_per_minute"), 0)
        # A repeated cache snapshot is not a new zero-error interval.
        self.assertEqual(self.sampler.sample("ap", nxt), data)

    def test_one_vap_reset_masked_by_other_vap_increase(self):
        self.sampler.sample("ap", self.raw)
        nxt = later(self.raw)
        nxt["vap_table"][0]["tx_errors"] = 2
        nxt["vap_table"][1]["tx_errors"] += 200
        nxt["vap_table"][0]["rx_errors"] += 5
        data = self.sampler.sample("ap", nxt)
        self.assertIsNone(value(data, "radio:wifi0", "tx_errors_per_minute"))
        self.assertEqual(value(data, "radio:wifi0", "rx_errors_per_minute"), 10)
        subsequent = later(nxt)
        subsequent["vap_table"][0]["tx_errors"] += 2
        self.assertEqual(value(self.sampler.sample("ap", subsequent),
                               "radio:wifi0", "tx_errors_per_minute"), 4)

    def test_radio_channel_and_vap_membership_changes_reset_baseline(self):
        self.sampler.sample("ap", self.raw)
        nxt = later(self.raw)
        nxt["radio_table_stats"][0]["channel"] = 6
        nxt["vap_table"][0]["tx_errors"] += 300
        data = self.sampler.sample("ap", nxt)
        self.assertEqual(value(data, "radio:wifi0", "channel"), 6)
        self.assertIsNone(value(data, "radio:wifi0", "tx_errors_per_minute"))
        self.assertEqual(value(data, "radio:wifi1", "tx_errors_per_minute"), 0)
        after = later(nxt)
        after["vap_table"].pop(1)
        self.assertIsNone(value(self.sampler.sample("ap", after),
                               "radio:wifi0", "tx_errors_per_minute"))

    def test_invalid_values_never_become_zero_and_recover(self):
        self.sampler.sample("ap", self.raw)
        bad = later(self.raw)
        bad["radio_table_stats"][0]["cu_interf"] = True
        bad["radio_table_stats"][0]["cu_total"] = 101
        del bad["vap_table"][1]["tx_errors"]
        data = self.sampler.sample("ap", bad)
        self.assertIsNone(value(data, "radio:wifi0", "interference"))
        self.assertIsNone(value(data, "radio:wifi0", "airtime"))
        self.assertIsNone(value(data, "radio:wifi0", "tx_errors_per_minute"))
        good = later(self.raw, 60)
        self.assertIsNone(value(self.sampler.sample("ap", good),
                               "radio:wifi0", "tx_errors_per_minute"))
        self.assertEqual(value(self.sampler.sample("ap", later(good)),
                               "radio:wifi0", "tx_errors_per_minute"), 0)

    def test_reboot_long_gap_and_disconnect_recovery(self):
        for mode in ("reboot", "gap", "disconnect"):
            with self.subTest(mode=mode):
                s = Sampler()
                s.sample("ap", self.raw)
                nxt = later(self.raw, 150 if mode == "gap" else 30)
                if mode == "reboot":
                    nxt["uptime"] = 10
                if mode == "disconnect":
                    s.reset("ap")
                nxt["vap_table"][0]["tx_errors"] += 200
                self.assertIsNone(value(s.sample("ap", nxt),
                                        "radio:wifi0", "tx_errors_per_minute"))

    def test_gateway_ports_are_independent_and_down_link_resets(self):
        raw = {"type": "udm", "last_seen": 1000, "uptime": 500,
               "port_table": [
                   {"port_idx": 1, "up": True, "speed": 2500, "rx_errors": 10,
                    "tx_errors": 0, "rx_dropped": 1, "tx_dropped": 0},
                   {"port_idx": 4, "up": True, "speed": 1000, "rx_errors": 5,
                    "tx_errors": 0, "rx_dropped": 0, "tx_dropped": 0},
               ]}
        self.sampler.sample("gateway", raw)
        nxt = later(raw)
        nxt["port_table"][0]["rx_errors"] += 3
        nxt["port_table"][1]["up"] = False
        data = self.sampler.sample("gateway", nxt)
        self.assertEqual(value(data, "port:1", "rx_errors_per_minute"), 6)
        self.assertEqual(value(data, "port:4", "link_state"), "down")
        self.assertIsNone(value(data, "port:4", "rx_errors_per_minute"))
        recovered = later(nxt)
        recovered["port_table"][1]["up"] = True
        self.assertIsNone(value(self.sampler.sample("gateway", recovered),
                               "port:4", "rx_errors_per_minute"))

    def test_source_freshness_checks(self):
        self.assertTrue(is_fresh(self.raw, 1001))
        self.assertFalse(is_fresh(self.raw, 1121))
        self.assertFalse(is_fresh(self.raw, 990))
        self.assertFalse(is_fresh(self.raw, 1001, 1000.1))
        for changes in ({"adopted": False}, {"disabled": True}, {"state": 0},
                        {"state": True}, {"last_seen": None}, {"last_seen": float("nan")}):
            self.assertFalse(is_fresh(self.raw | changes, 1001))

    def test_wan_totals_use_only_the_verified_wan_interface(self):
        raw = gateway()
        data = self.sampler.sample("gateway", raw)
        down = data[("wan:1:5:eth4", "downloaded_data")]
        up = data[("wan:1:5:eth4", "uploaded_data")]
        self.assertEqual(down.value, 1084000000000)
        self.assertEqual(up.value, 372000000000)
        self.assertEqual(down.unit, "B")
        self.assertTrue(down.total_increasing)
        self.assertTrue(up.total_increasing)
        self.assertFalse(down.measurement)
        # No double counting of uplink, WAN port or LAN traffic.
        self.assertEqual(sum(r.total_increasing for r in data.values()), 2)
        self.assertFalse(any(r.total_increasing for r in
                             self.sampler.sample("ap", self.raw).values()))

    def test_wan_counter_reset_missing_fields_and_interface_identity(self):
        raw = gateway()
        self.sampler.sample("gateway", raw)
        nxt = later(raw)
        nxt["wan1"]["rx_bytes"] = 125000000
        nxt["wan1"]["tx_bytes"] = 0
        data = self.sampler.sample("gateway", nxt)
        self.assertEqual(value(data, "wan:1:5:eth4", "downloaded_data"), 125000000)
        self.assertEqual(value(data, "wan:1:5:eth4", "uploaded_data"), 0)
        invalid = later(nxt)
        invalid["wan1"]["rx_bytes"] = -1
        del invalid["wan1"]["tx_bytes"]
        data = self.sampler.sample("gateway", invalid)
        self.assertIsNone(value(data, "wan:1:5:eth4", "downloaded_data"))
        self.assertIsNone(value(data, "wan:1:5:eth4", "uploaded_data"))
        down = later(nxt)
        down["wan1"]["up"] = False
        data = self.sampler.sample("gateway", down)
        self.assertIsNone(value(data, "wan:1:5:eth4", "downloaded_data"))
        moved = later(nxt)
        moved["wan1"].update(port_idx=1, ifname="eth0")
        moved["port_table"][0]["is_uplink"] = True
        data = self.sampler.sample("gateway", moved)
        self.assertNotIn(("wan:1:5:eth4", "downloaded_data"), data)
        self.assertEqual(value(data, "wan:1:1:eth0", "downloaded_data"), 125000000)
        # The source must actually identify a matching WAN port.
        moved["port_table"][0]["is_uplink"] = False
        self.assertFalse(any(r.total_increasing for r in
                             self.sampler.sample("gateway", moved).values()))

    def test_extended_radio_packet_multicast_and_ssid_metrics(self):
        raw = access_point()
        raw["radio_table_stats"][0]["tx_power"] = 14
        raw["observed_radio_channels"] = {"ng": {"channel": 1, "width": 20,
                                                 "changed_at": 900000}}
        for i, vap in enumerate(raw["vap_table"]):
            vap.update(essid=f"SSID {i}", wlanconf_id=f"wlan{i}", usage="user",
                       num_sta=i + 1, tx_packets=1000, rx_packets=2000,
                       tx_bcast=100, rx_bcast=200, tx_mcast=300, rx_mcast=400,
                       tx_bytes=1000000, rx_bytes=2000000)
        raw["uplink"].update(full_duplex=True, **{"rx_bytes-r": 1250000,
                                                 "tx_bytes-r": 2500000})
        first = self.sampler.sample("ap", raw)
        self.assertEqual(value(first, "radio:wifi0", "tx_power"), 14)
        self.assertEqual(value(first, "radio:wifi0", "last_channel_change").timestamp(), 900)
        self.assertEqual(value(first, "uplink", "duplex"), "full")
        self.assertEqual(value(first, "uplink", "rx_throughput"), 10)
        self.assertEqual(value(first, "uplink", "tx_utilization"), 0.8)
        nxt = later(raw, 30)
        nxt["vap_table"][0]["tx_packets"] += 90
        nxt["vap_table"][1]["tx_packets"] += 10
        nxt["vap_table"][0]["tx_mcast"] += 30
        nxt["vap_table"][0]["tx_bytes"] += 7500000
        result = self.sampler.sample("ap", nxt)
        self.assertEqual(value(result, "radio:wifi0", "tx_packets_per_minute"), 200)
        self.assertEqual(value(result, "radio:wifi0", "tx_multicast_per_minute"), 60)
        self.assertEqual(value(result, "ssid:wifi0:wlan0", "clients"), 1)
        self.assertEqual(value(result, "ssid:wifi0:wlan0", "tx_throughput"), 2)
        self.assertEqual(value(result, "ssid:wifi0:wlan1", "tx_throughput"), 0)
        reset = later(nxt)
        reset["vap_table"][0]["tx_bytes"] = 10
        self.assertIsNone(value(self.sampler.sample("ap", reset),
                                "ssid:wifi0:wlan0", "tx_throughput"))

    def test_extended_wan_dns_storage_and_dhcp_metrics(self):
        raw = gateway()
        raw["uplink"].update(uptime=300, speedtest_lastrun=950,
                            speedtest_status="Success", xput_down=845, xput_up=954,
                            speedtest_ping=6, drops=2)
        raw["uptime_stats"] = {"WAN": {"time_period": 86400, "availability": 99.9,
                                       "latency_average": 5,
                                       "alerting_monitors": [
                                           {"id": "eth4-1", "type": "dns",
                                            "target": "1.1.1.1", "health": "good",
                                            "latency_average": 6, "availability": 100},
                                       ]}}
        raw["ipv4_active_leases"] = {"time": 999000, "active_leases": [
            {"mac": "02:00:00:00:00:01", "leaseExpiry": 1200},
            {"mac": "02:00:00:00:00:02", "leaseExpiry": 1300},
        ]}
        raw["storage"] = [{"name": "Backup", "type": "eMMC", "size": 1000,
                           "used": 200}]
        data = self.sampler.sample("gateway", raw)
        wan = "wan:1:5:eth4"
        self.assertEqual(value(data, wan, "uptime"), 300)
        self.assertEqual(value(data, wan, "availability_24h"), 99.9)
        self.assertEqual(value(data, wan, "speedtest_download"), 845)
        self.assertEqual(value(data, wan, "speedtest_time").timestamp(), 950)
        self.assertEqual(value(data, "wan_monitor:dns:1.1.1.1", "latency"), 6)
        self.assertEqual(value(data, "wan_monitor:dns:1.1.1.1", "health"), "good")
        self.assertEqual(value(data, "gateway", "dhcp_active_leases"), 2)
        self.assertEqual(value(data, "storage:Backup", "utilization"), 20)
        invalid = later(raw)
        invalid["uptime_stats"]["WAN"]["time_period"] = 3600
        invalid["ipv4_active_leases"]["time"] = 1
        invalid["storage"][0]["used"] = 2000
        data = self.sampler.sample("gateway", invalid)
        self.assertIsNone(value(data, wan, "availability_24h"))
        self.assertIsNone(value(data, "gateway", "dhcp_active_leases"))
        self.assertIsNone(value(data, "storage:Backup", "utilization"))
