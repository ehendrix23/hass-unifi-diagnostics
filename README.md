# UniFi Diagnostics

A read-only companion for Home Assistant's built-in UniFi Network integration. Expose additional network diagnostics from the existing UniFi connection without creating another controller session or independently polling it.

**Development preview.** Tested with Home Assistant Core 2026.12.2 and aiounifi 102. The component uses internal UniFi integration interfaces; compatibility with later releases and other controller models is not yet established. Live controller event delivery and production resource usage are not yet qualified.

## Installation

1. Configure the built-in UniFi Network integration and confirm that it is loaded.
2. In Home Assistant Marketplace (formerly HACS), add `https://github.com/ehendrix23/hass-unifi-diagnostics` as a custom integration repository.
3. Select the development pre-release, download it and restart Home Assistant.
4. Open Settings → Devices & Services → Add Integration → UniFi Diagnostics. Select the existing UniFi Network entry. No additional controller credentials are requested.

The companion is configured independently of the built-in integration. Disabling or removing the companion does not remove the original UniFi integration.

## Measurements

| Scope | Diagnostics |
| --- | --- |
| Access-point radio | Channel, width, power, last reported channel change, airtime, interference, retries, clients, packet/error/drop/broadcast/multicast rates |
| Wireless networks | Per-radio WLAN client count and throughput where the source exposes the required counters |
| Ethernet | Link state, speed, duplex, utilization, packet/error/drop rates and AP uplink throughput |
| Gateway | WAN 1 receive/transmit byte counters, WAN connection uptime, reported availability and latency, DNS monitor health, latest successful speed test, DHCP active lease count, storage utilization |
| Wireless client | Signal, noise floor, SNR, AP, channel, PHY rates, retry percentage, packet counters, experience |
| Wired client | Connected switch, port, link speed |
| Client history | Last observed association, disconnection, last-seen timestamp and raw byte counters |
| Network activity | Supported controller events received through the existing connection |

The exact entity inventory depends on fields actually supplied by the controller. Infrastructure measurements are registered under a logical diagnostics service device. Client devices are identified separately by source entry and client identity.

**All client diagnostic entities are disabled by default.** Enable individual entities through the entity registry. New clients remain opt-in; only active client entities are sampled. Registry metadata is retained for known clients. This allows selective troubleshooting without activating every diagnostic entity on a busy network.

## Sampling and history

Infrastructure and enabled-client measurements use one 30-second coalescing timer per source entry. Unchanged sensor values are not written again. Network activity is delivered on receipt, independent of the timer. Missing/stale samples and invalid counter intervals become unavailable, not zero. Counter rates compare the actual source timestamps and matching counter identities. WAN byte counters use the native cumulative-with-reset state class; very small decreases and resets missed during a long outage are subject to Home Assistant's standard reset detection limitations. Client byte counters are raw observations, not internet-only consumption totals.

The component emits generic `unifi_diagnostics_entity_status` availability events for its owned enabled entities with the default diagnostic entity-ID prefixes. The event data includes entity ID, status, previous status and kind. Fire `unifi_diagnostics_status_seed` to request status snapshots. Standard Home Assistant history and automation mechanisms can consume the entities and events. Recording configuration is the responsibility of the installation.

## Known limits

- Wireless association and radio measurements do not prove application-level responsiveness.
- The current WAN accounting implementation supports a single verified WAN 1 interface, not aggregate dual-WAN/failover accounting.
- No active network scans, historical controller event retrieval, or control actions are performed.
- Client counters can reset when their underlying source changes. No lifetime totals are inferred from them.
- The controller may not emit every supported event type. Missing events are not proof that no incident occurred.
- Raw radio error rates are not asserted to match every aggregation used in the UniFi dashboard.

## Development tests

The tests exercise the native Home Assistant registry, recorder, config-flow and lifecycle paths with real aiounifi cache/event handlers and a simulated external controller boundary. They do not contact a production controller.

```sh
PYTHONDONTWRITEBYTECODE=1 uv run --no-project --python 3.14 \
  --with homeassistant==2026.12.2 --with aiounifi==102 \
  --with unifi-discovery==1.5.0 \
  python -m unittest discover -s tests -v
```
