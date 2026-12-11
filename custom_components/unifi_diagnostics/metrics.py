"""Validate snapshots and derive reset-safe rates from cached UniFi statistics.

No network calls, diagnostic exports, or retained raw device objects.
VAP counters are cumulative; compare each VAP independently, not their sum.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
import math

from .const import MAX_SAMPLE_AGE, SUPPORTED_TYPES

Number = int | float
Value = Number | str | datetime | None
MetricKey = tuple[str, str]
ERROR_COUNTERS = ("tx_errors", "rx_errors", "tx_dropped", "rx_dropped")
PACKET_COUNTERS = ("tx_packets", "rx_packets", "tx_broadcast", "rx_broadcast",
                   "tx_multicast", "rx_multicast")
BYTE_COUNTERS = ("tx_bytes", "rx_bytes")
COUNTERS = ERROR_COUNTERS + PACKET_COUNTERS + BYTE_COUNTERS
VAP_FIELDS = {"tx_broadcast": "tx_bcast", "rx_broadcast": "rx_bcast",
              "tx_multicast": "tx_mcast", "rx_multicast": "rx_mcast"}
RADIO_FIELDS = (
    ("channel", "channel", "Channel", None, 233, True, False),
    ("channel_width", "bw", "Channel width", "MHz", 320, True, False),
    ("airtime", "cu_total", "Airtime", "%", 100, False, True),
    ("interference", "cu_interf", "Interference", "%", 100, False, True),
    ("rx_airtime", "cu_self_rx", "RX airtime", "%", 100, False, True),
    ("tx_airtime", "cu_self_tx", "TX airtime", "%", 100, False, True),
    ("tx_retries", "tx_retries_pct", "TX retries", "%", 100, False, True),
    ("clients", "num_sta", "Clients", None, None, True, True),
)
BANDS = {"ng": "2.4 GHz", "na": "5 GHz", "6e": "6 GHz", "6g": "6 GHz"}


@dataclass(frozen=True, slots=True)
class Reading:
    scope_label: str
    label: str
    unit: str | None
    measurement: bool
    value: Value
    total_increasing: bool = False
    device_class: str | None = None


@dataclass(slots=True)
class Window:
    stamp: Number
    uptime: Number
    signature: tuple
    rows: dict[str, tuple[int | None, ...]]
    rates: tuple[float | None, ...]


def number(value, maximum=None, *, integer=False) -> Number | None:
    """Invalid, absent or non-finite values are never converted into zero."""
    if type(value) not in (int, float):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if value < 0 or (maximum is not None and value > maximum):
        return None
    if integer:
        if isinstance(value, float) and not value.is_integer():
            return None
        return int(value)
    return value


def is_fresh(raw: Mapping, now: float, floor: float | None = None) -> bool:
    stamp = number(raw.get("last_seen"))
    return bool(
        raw.get("adopted") is True
        and raw.get("disabled", False) is False
        and type(raw.get("state")) is int
        and raw["state"] == 1
        and raw.get("type") in SUPPORTED_TYPES
        and stamp is not None
        and -5 <= now - stamp <= MAX_SAMPLE_AGE
        and (floor is None or stamp >= floor)
    )


def rows(value):
    """Only accept complete lists of mappings."""
    if not isinstance(value, list) or not all(isinstance(row, Mapping) for row in value):
        return None
    return value


def counters(table, identity, aliases=None):
    """Build a compact map of the required counters, preserving row identity."""
    result = {}
    for row in table:
        name = identity(row)
        if not isinstance(name, str) or not name or name in result:
            return {}
        result[name] = tuple(number(row.get((aliases or {}).get(field, field)),
                                    integer=True) for field in COUNTERS)
    return result


def timestamp(value, stamp, *, milliseconds=False):
    value = number(value)
    if value is None or stamp is None or value == 0:
        return None
    if milliseconds:
        value /= 1000
    if value > stamp + 5:
        return None
    try:
        return datetime.fromtimestamp(value, UTC)
    except (OverflowError, OSError, ValueError):
        return None


class Sampler:
    """One bounded baseline per observed radio, uplink or gateway port."""

    def __init__(self):
        self._windows: dict[tuple[str, str], Window] = {}

    def reset(self, device_id: str | None = None) -> None:
        if device_id is None:
            self._windows.clear()
            return
        for key in tuple(self._windows):
            if key[0] == device_id:
                del self._windows[key]

    def _rates(self, key, stamp, uptime, signature, table):
        missing = (None,) * len(COUNTERS)
        if stamp is None or uptime is None or not table or None in signature:
            self._windows.pop(key, None)
            return missing
        previous = self._windows.get(key)
        rates = missing
        if previous is not None:
            elapsed = stamp - previous.stamp
            same_scope = (
                previous.signature == signature
                and previous.rows.keys() == table.keys()
                and uptime >= previous.uptime
            )
            if elapsed == 0 and same_scope and previous.rows == table:
                return previous.rates
            if same_scope and 0 < elapsed <= MAX_SAMPLE_AGE:
                calculated = []
                for idx in range(len(COUNTERS)):
                    differences = []
                    for name, current in table.items():
                        old = previous.rows[name][idx]
                        new = current[idx]
                        if old is None or new is None or new < old:
                            break
                        differences.append(new - old)
                    else:
                        calculated.append(round(sum(differences) * 60 / elapsed, 2))
                        continue
                    calculated.append(None)
                rates = tuple(calculated)
        self._windows[key] = Window(stamp, uptime, signature, table, rates)
        return rates

    def sample(self, device_id: str, raw: Mapping) -> dict[MetricKey, Reading]:
        """Extract supported fields; the caller has already checked freshness."""
        result = {}
        scopes = set()
        stamp = number(raw.get("last_seen"))
        uptime = number(raw.get("uptime"))

        def put(scope, key, label, title, unit, measurement, value, device_class=None):
            result[(scope, key)] = Reading(label, title, unit, measurement, value,
                                          device_class=device_class)

        def add_rates(scope, label, signature, table, fields=ERROR_COUNTERS + PACKET_COUNTERS):
            scopes.add(scope)
            rates = self._rates((device_id, scope), stamp, uptime, signature, table)
            for idx, (field, rate) in enumerate(zip(COUNTERS, rates, strict=True)):
                if field not in fields:
                    continue
                if field not in ERROR_COUNTERS and not any(row[idx] is not None
                                                           for row in table.values()):
                    continue
                if field in BYTE_COUNTERS:
                    direction = field.split("_")[0]
                    put(scope, direction + "_throughput", label,
                        direction.upper() + " throughput", "Mbit/s", True,
                        round(rate * 8 / 60000000, 6) if rate is not None else None,
                        "data_rate")
                    continue
                put(scope, field + "_per_minute", label,
                    field.replace("_", " ").capitalize() + " per minute",
                    "errors/min" if field.endswith("errors") else "packets/min", True, rate)

        def add_link(scope, label, link):
            if not isinstance(link, Mapping):
                return
            up = link.get("up")
            up = up if type(up) is bool else None
            speed = number(link.get("speed"), integer=True)
            put(scope, "link_state", label, "Link state", None, False,
                "up" if up is True else "down" if up is False else None)
            put(scope, "link_speed", label, "Link speed", "Mbit/s", False,
                speed if up is True else None)
            if "full_duplex" in link:
                duplex = link.get("full_duplex")
                put(scope, "duplex", label, "Duplex", None, False,
                    ("full" if duplex else "half") if up is True and type(duplex) is bool
                    else None)
            for direction in ("rx", "tx"):
                field = direction + "_bytes-r"
                if field not in link:
                    continue
                rate = number(link.get(field)) if up is True else None
                mbps = rate * 8 / 1000000 if rate is not None else None
                # Native gateway port throughput sensors already exist.
                if scope == "uplink":
                    put(scope, direction + "_throughput", label,
                        direction.upper() + " throughput", "Mbit/s", True,
                        mbps, "data_rate")
                utilization = 100 * mbps / speed if mbps is not None and speed else None
                put(scope, direction + "_utilization", label,
                    direction.upper() + " utilization", "%", True,
                    round(utilization, 4) if utilization is not None and utilization <= 100
                    else None)
            add_rates(scope, label, (up, speed),
                      counters([link], lambda _: scope) if up is True else {})

        if raw.get("type") == "uap":
            radios = rows(raw.get("radio_table_stats")) or []
            vaps = rows(raw.get("vap_table"))
            # Multiple radios on the same band must not share a sensor name.
            names = [row.get("name") for row in radios]
            for radio in radios:
                name, band = radio.get("name"), radio.get("radio")
                if (not isinstance(name, str) or not name or names.count(name) != 1
                        or band not in BANDS):
                    continue
                scope = "radio:" + name
                label = BANDS[band]
                if sum(row.get("radio") == band for row in radios) > 1:
                    label += " " + name
                running = radio.get("state") == "RUN"
                for key, field, title, unit, maximum, integer, measurement in RADIO_FIELDS:
                    val = number(radio.get(field), maximum, integer=integer) if running else None
                    if key in ("channel", "channel_width") and val == 0:
                        val = None
                    put(scope, key, label, title, unit, measurement, val)
                if "tx_power" in radio:
                    power = radio.get("tx_power")
                    put(scope, "tx_power", label, "TX power", "dBm", False,
                        power if running and type(power) in (int, float)
                        and math.isfinite(power) and -30 <= power <= 80 else None)
                observed = raw.get("observed_radio_channels")
                change = observed.get(band) if isinstance(observed, Mapping) else None
                if isinstance(change, Mapping):
                    matching = (change.get("channel") == radio.get("channel")
                                and change.get("width") == radio.get("bw"))
                    put(scope, "last_channel_change", label, "Last channel change", None,
                        False, timestamp(change.get("changed_at"), stamp, milliseconds=True)
                        if running and matching else None, "timestamp")
                selected = []
                if running and vaps is not None:
                    # A malformed association cannot be silently dropped from a sum.
                    if all(isinstance(vap.get("radio_name"), str) for vap in vaps):
                        selected = [vap for vap in vaps if vap["radio_name"] == name]
                    if any(vap.get("radio") != band or vap.get("state") != "RUN"
                           for vap in selected):
                        selected = []
                add_rates(scope, label,
                          (result[(scope, "channel")].value,
                           result[(scope, "channel_width")].value),
                          counters(selected, lambda vap: vap.get("name"), VAP_FIELDS))
                # Each WLAN is scoped by its configured ID and radio rather
                # than its mutable SSID or ephemeral interface name.
                wlans = {}
                for vap in selected:
                    wlan = vap.get("wlanconf_id")
                    ssid = vap.get("essid")
                    if (vap.get("usage") == "user" and isinstance(wlan, str) and wlan
                            and isinstance(ssid, str) and ssid):
                        wlans.setdefault(wlan, []).append(vap)
                for wlan, members in wlans.items():
                    if len({v["essid"] for v in members}) != 1:
                        continue
                    wlan_scope = f"ssid:{name}:{wlan}"
                    wlan_label = f"{label} SSID {members[0]['essid']}"
                    counts = [number(v.get("num_sta"), integer=True) for v in members]
                    put(wlan_scope, "clients", wlan_label, "Clients", None, True,
                        sum(counts) if all(v is not None for v in counts) else None)
                    add_rates(wlan_scope, wlan_label,
                              (result[(scope, "channel")].value,
                               result[(scope, "channel_width")].value),
                              counters(members, lambda vap: vap.get("name"), VAP_FIELDS),
                              BYTE_COUNTERS)
            add_link("uplink", "Uplink", raw.get("uplink"))
        elif raw.get("type") in SUPPORTED_TYPES:
            ports = rows(raw.get("port_table")) or []
            indexes = [number(port.get("port_idx"), integer=True) for port in ports]
            for port, idx in zip(ports, indexes, strict=True):
                if idx is None or indexes.count(idx) != 1:
                    continue
                add_link(f"port:{idx}", f"Port {idx}", port)

            # WAN interface counters are authoritative for Internet traffic.
            # Do not sum them with the port, uplink or device-wide aliases.
            wan = raw.get("wan1")
            if isinstance(wan, Mapping):
                port_idx = number(wan.get("port_idx"), integer=True)
                ifname = wan.get("ifname")
                if (port_idx is not None and isinstance(ifname, str) and ifname
                        and wan.get("is_uplink") is True
                        and sum(port.get("port_idx") == port_idx
                                and port.get("ifname") == ifname
                                and port.get("is_uplink") is True
                                for port in ports) == 1):
                    scope = f"wan:1:{port_idx}:{ifname}"
                    for key, field, title in (
                        ("downloaded_data", "rx_bytes", "Downloaded data"),
                        ("uploaded_data", "tx_bytes", "Uploaded data"),
                    ):
                        val = number(wan.get(field), integer=True) if wan.get("up") is True else None
                        result[(scope, key)] = Reading(
                            "WAN 1", title, "B", False, val, total_increasing=True
                        )
                    self._wan_health(raw, wan, scope, stamp, put)
            self._gateway_health(raw, stamp, put)

        # Do not reuse a baseline when a scope disappears from the source.
        for key in tuple(self._windows):
            if key[0] == device_id and key[1] not in scopes:
                del self._windows[key]
        return result

    @staticmethod
    def _wan_health(raw, wan, scope, stamp, put):
        uplink = raw.get("uplink")
        if (isinstance(uplink, Mapping) and uplink.get("port_idx") == wan.get("port_idx")
                and uplink.get("name", uplink.get("ifname")) == wan.get("ifname")):
            if "uptime" in uplink:
                put(scope, "uptime", "WAN 1", "Connection uptime", "s", False,
                    number(uplink.get("uptime"), integer=True)
                    if uplink.get("up") is True else None, "duration")
            success = uplink.get("speedtest_status") == "Success"
            if "speedtest_lastrun" in uplink:
                last = timestamp(uplink.get("speedtest_lastrun"), stamp) if success else None
                put(scope, "speedtest_time", "WAN 1", "Last speed test", None, False,
                    last, "timestamp")
                for key, field, title, unit, cls in (
                    ("speedtest_download", "xput_down", "Speed test download", "Mbit/s", "data_rate"),
                    ("speedtest_upload", "xput_up", "Speed test upload", "Mbit/s", "data_rate"),
                    ("speedtest_latency", "speedtest_ping", "Speed test latency", "ms", "duration"),
                ):
                    put(scope, key, "WAN 1", title, unit, False,
                        number(uplink.get(field)) if last is not None else None, cls)
        stats = raw.get("uptime_stats")
        stats = stats.get("WAN") if isinstance(stats, Mapping) else None
        if not isinstance(stats, Mapping):
            return
        period = stats.get("time_period") == 86400
        put(scope, "availability_24h", "WAN 1", "Availability 24h", "%", True,
            number(stats.get("availability"), 100) if period else None)
        put(scope, "latency_24h", "WAN 1", "Average latency 24h", "ms", True,
            number(stats.get("latency_average")) if period else None, "duration")
        # The three native ICMP latency sensors are already exposed. DNS
        # alerting monitors add distinct evidence without duplicating them.
        monitors = rows(stats.get("alerting_monitors")) or []
        for monitor in monitors:
            target = monitor.get("target")
            if monitor.get("type") != "dns" or not isinstance(target, str) or not target:
                continue
            if sum(m.get("type") == "dns" and m.get("target") == target for m in monitors) != 1:
                continue
            monitor_scope = "wan_monitor:dns:" + target
            label = "WAN DNS " + target
            health = monitor.get("health")
            put(monitor_scope, "health", label, "Health", None, False,
                health if isinstance(health, str) and len(health) <= 32 else None)
            put(monitor_scope, "latency", label, "Average latency 24h", "ms", True,
                number(monitor.get("latency_average")) if period else None, "duration")
            put(monitor_scope, "availability", label, "Availability 24h", "%", True,
                number(monitor.get("availability"), 100) if period else None)

    @staticmethod
    def _gateway_health(raw, stamp, put):
        leases = raw.get("ipv4_active_leases")
        if isinstance(leases, Mapping):
            reported = timestamp(leases.get("time"), stamp, milliseconds=True)
            active = rows(leases.get("active_leases"))
            fresh = reported is not None and stamp - reported.timestamp() <= MAX_SAMPLE_AGE
            put("gateway", "dhcp_active_leases", "Gateway", "DHCP active leases", None,
                True, len(active) if fresh and active is not None else None)
        storage = rows(raw.get("storage")) or []
        for item in storage:
            name = item.get("name")
            if (not isinstance(name, str) or not name
                    or sum(row.get("name") == name for row in storage) != 1):
                continue
            size, used = number(item.get("size")), number(item.get("used"))
            put("storage:" + name, "utilization", "Storage " + name, "Utilization",
                "%", True, round(100 * used / size, 2)
                if size and used is not None and used <= size else None)
