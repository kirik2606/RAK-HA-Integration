"""Constants. Internal source identifier is needed for registry compatibility."""

DOMAIN = "rak_ha"
NATIVE_CACHED_AUTOSTART = "native_cached_autostart_v1"
NATIVE_MANUAL_TECEL_START = "native_manual_tecel_start_v1"
NATIVE_RETAINED_START = "native_retained_start_v1"
SOURCE_DOMAIN = "prizrak"  # Legacy persisted bindings without a domain.
PRIMARY_SOURCE_DOMAIN = "rak_car"
SOURCE_DOMAINS = (PRIMARY_SOURCE_DOMAIN, SOURCE_DOMAIN)
SOURCE_LABELS = {"rak_car": "RAK Car Integration", "prizrak": "Prizrak Monitoring"}
CONF_SOURCE_DOMAIN = "source_domain"


def source_domain(binding):
    domain = binding.get(CONF_SOURCE_DOMAIN, SOURCE_DOMAIN)
    return domain if domain in SOURCE_DOMAINS else None

CONF_VEHICLE = "vehicle"
CONF_DEVICE_ID = "device_id"
CONF_SOURCE_ENTRY = "source_entry"
CONF_SOURCE_ID = "source_id"
CONF_LOCAL_URL = "local_url"
CONF_EXTERNAL_URL = "external_url"

CONF_AUTONOMOUS_ALLOWED = "autonomous_allowed"
