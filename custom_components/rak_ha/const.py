"""Constants. Internal source identifier is needed for registry compatibility."""

DOMAIN = "rak_ha"
SOURCE_DOMAIN = "prizrak"  # Legacy registry identity; preserve existing bindings.
CAR_SOURCE_DOMAIN = "rak_car"
SOURCE_DOMAINS = frozenset({SOURCE_DOMAIN, CAR_SOURCE_DOMAIN})
CONF_SOURCE_DOMAIN = "source_domain"
CONF_VEHICLE = "vehicle"
CONF_DEVICE_ID = "device_id"
CONF_SOURCE_ENTRY = "source_entry"
CONF_SOURCE_ID = "source_id"
CONF_LOCAL_URL = "local_url"
CONF_EXTERNAL_URL = "external_url"

CONF_AUTONOMOUS_ALLOWED = "autonomous_allowed"
