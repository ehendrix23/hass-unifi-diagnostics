"""Constants for the read-only UniFi diagnostics companion."""

from datetime import timedelta

DOMAIN = "unifi_diagnostics"
CONF_SOURCE_ENTRY = "source_entry"
SAMPLE_INTERVAL = timedelta(seconds=30)
MAX_SAMPLE_AGE = 120
SUPPORTED_TYPES = frozenset(("uap", "udm", "ugw", "usg"))
