"""Read-only, allowlisted HA telemetry. Never establishes command safety."""
from dataclasses import dataclass
from math import isfinite
from datetime import datetime, timezone

from homeassistant.helpers import entity_registry as er

from . import active_binding
from .const import (CONF_DEVICE_ID, CONF_SOURCE_ENTRY, CONF_SOURCE_ID,
                    SOURCE_DOMAIN, PRIMARY_SOURCE_DOMAIN, source_domain)


class TelemetryUnavailable(Exception):
    """The bound vehicle is unavailable."""


@dataclass(frozen=True, slots=True)
class Field:
    domain: str
    suffix: str
    unit: str | None = None
    minimum: float | None = None
    maximum: float | None = None
    kind: str = "number"


# Fixed compatibility mapping. No user-supplied entity names or attributes.
NUMERIC = {
    "speed": Field("sensor", "speed", "km/h", 0),
    "rpm": Field("sensor", "rpm", "RPM", 0),
    "battery_voltage": Field("sensor", "battery_voltage", "V", 0),
    "fuel_level": Field("sensor", "fuel_level", "L", 0),
    "temperature": Field("sensor", "temperature", "°C"),
    "outside_temperature": Field("sensor", "outside_temperature", "°C"),
    "engine_temperature": Field("sensor", "engine_temperature", "°C"),
    "odometer": Field("sensor", "odometer", "km", 0),
    "gsm_level": Field("sensor", "gsm_level", "%", 0, 100),
}
BINARY = {key: Field("binary_sensor", key) for key in (
    "ignition", "connection", "guard", "alarm", "driver_door",
    "front_pass_door", "rear_left_door", "rear_right_door", "trunk",
    "hood", "central_lock", "parking_brake",
)}
LOCATION = {
    "latitude": Field("sensor", "latitude", "°", -90, 90),
    "longitude": Field("sensor", "longitude", "°", -180, 180),
    "gps": Field("binary_sensor", "gps"),
    "gnss_speed": Field("sensor", "gnss_speed", "km/h", 0),
    "altitude": Field("sensor", "altitude", "m"),
    "satellites": Field("sensor", "satellites", None, 0),
    "azimuth": Field("sensor", "azimuth", "°", 0, 360),
}
FIELDS = {**NUMERIC, **BINARY}
# Additional Prizrak 1.0.3 sensors, explicitly read-only. They never enter
# the approved scenario field lists or the strict automatic safety snapshot.
EXTRA = {
    # Optional independent source evidence, never a scenario/safety field.
    "engine_running": Field("binary_sensor", "engine_running"),
    "fuel_percent": Field("sensor", "fuel_percent", "%", 0, 100),
    "serial_no": Field("sensor", "serial_no", kind="text"),
    "last_update": Field("sensor", "last_update", kind="timestamp"),
    "last_device_exchange_time": Field("sensor", "last_device_exchange_time", kind="timestamp"),
    "sim_vendor": Field("sensor", "sim_vendor", kind="text"),
    "sim_balance": Field("sensor", "sim_balance"),
    **{key: Field("sensor", key, kind="text") for key in (
        "driver_seat_heating", "front_pass_seat_heating", "rear_left_seat_heating",
        "rear_right_seat_heating", "front_window_heating", "rear_window_heating",
        "mirror_heating", "wheel_heating",
    )},
}
DISPLAY_FIELDS = {**FIELDS, **EXTRA}
ALL_FIELDS = {**DISPLAY_FIELDS, **LOCATION}

# Prizrak 1.0.3 const.SENSOR_TYPES declares these native units, but its
# sensor.py sets _attr_unit_of_measurement instead of _attr_native_unit_of_measurement.
# HA 2026.12 can therefore omit the unit entirely. Only exact registered
# source fields may use their known native unit for display/history and
# allowlisted native numeric comparisons (see native_scenarios).
# An unexpected explicit unit still fails validation. The strict snapshot
# for independent automatic safety checks never uses this fallback.
DISPLAY_UNIT_FALLBACK = {
    key: field.unit for key, field in ALL_FIELDS.items()
    if field.domain == "sensor" and field.unit is not None
}


def display_fields(hass, binding):
    """Expose StarLine autostart separately, only for the exact bound source."""
    if source_domain(binding) == PRIMARY_SOURCE_DOMAIN:
        coordinator = hass.data.get(PRIMARY_SOURCE_DOMAIN, {}).get(binding[CONF_SOURCE_ENTRY])
        client = getattr(coordinator, "client", None)
        if (getattr(client, "provider", None) == "starline"
                and sum(str(device.get("device_id")) == binding[CONF_SOURCE_ID]
                        for device in getattr(coordinator, "catalog", ())) == 1):
            # Keep the field present even when unavailable: clients must not
            # replace an unknown remote-start state with unrelated RPM.
            return {**DISPLAY_FIELDS, "remote_start": Field("binary_sensor", "remote_start")}
    return DISPLAY_FIELDS


def resolve_entity(hass, binding, field):
    registry = er.async_get(hass)
    domain = source_domain(binding)
    if domain is None:
        return None
    unique_id = f"{domain}_{binding[CONF_SOURCE_ID]}_{field.suffix}"
    entity_id = registry.async_get_entity_id(field.domain, domain, unique_id)
    if entity_id is None:
        return None
    item = registry.async_get(entity_id)
    if (item is None or item.disabled_by is not None
            or item.platform != domain or item.unique_id != unique_id
            or item.device_id != binding[CONF_DEVICE_ID]
            or item.config_entry_id != binding[CONF_SOURCE_ENTRY]
            or item.domain != field.domain):
        return None
    return entity_id


def normalized_number(raw, actual_unit, field):
    if not isinstance(raw, str) or len(raw) > 64:
        raise ValueError
    number = float(raw)
    if actual_unit != field.unit:
        if (actual_unit, field.unit) == ("°F", "°C"):
            number = (number - 32) * 5 / 9
        elif (actual_unit, field.unit) in (("mph", "km/h"), ("mi", "km")):
            number *= 1.609344
        elif (actual_unit, field.unit) == ("ft", "m"):
            number *= 0.3048
        else:
            raise ValueError
    if (not isfinite(number)
            or (field.minimum is not None and number < field.minimum)
            or (field.maximum is not None and number > field.maximum)):
        raise ValueError
    return number


# These source-generated/identity values are display metadata, not
# per-field observations of the vehicle. Keep their HA timestamp semantics.
DISPLAY_METADATA = frozenset({"serial_no", "last_update", "last_device_exchange_time"})


def source_observed_at(state, *, at=None):
    """Validated local receipt instant, not physical measurement time.

    Reject future observations even relative to the HA state carrying them.
    Historical reads and trigger traces pass their own reference instant.
    The receipt can be retained as metadata for a stale/unavailable value.
    """
    if state is None:
        return None
    raw = state.attributes.get("field_observed_at")
    if not isinstance(raw, str) or not 0 < len(raw) <= 64:
        return None
    try:
        observed = datetime.fromisoformat(raw)
        if observed.tzinfo is None or observed.utcoffset() is None:
            return None
        reference = at if at is not None else datetime.now(timezone.utc)
        if observed > state.last_updated or observed > reference:
            return None
        return observed.astimezone(timezone.utc)
    except (ValueError, TypeError, OverflowError):
        return None


def source_measured_at(state, observed):
    """Accept only a separate, timezone-aware provider field timestamp."""
    raw = state.attributes.get("vehicle_measured_at")
    if observed is None or not isinstance(raw, str) or not 0 < len(raw) <= 64:
        return None
    try:
        measured = datetime.fromisoformat(raw)
        if measured.tzinfo is None or measured.utcoffset() is None or measured > observed:
            return None
        return measured.astimezone(timezone.utc).isoformat()
    except (ValueError, TypeError, OverflowError):
        return None


def source_observation_usable(state, *, at=None):
    """Known source value in the current published session, not physical freshness.

    RAK Car 1.0.0 retains values but marks them stale after two minutes or
    a connection transition. The agreed Prizrak-like policy does not expire
    these values by age. Unknown, contradictory metadata and real source
    unavailability still fail closed.
    """
    if state is None or state.state in ("unknown", "unavailable"):
        return False
    attrs = state.attributes
    known = ((attrs.get("quality") == "unverified" and attrs.get("last_known") is False)
             or (attrs.get("quality") == "stale" and attrs.get("last_known") is True))
    return known and source_observed_at(state, at=at) is not None


def project(state, field, *, display=False, source=SOURCE_DOMAIN, historical=False, include_last_known=False):
    """Display data is not trustworthy vehicle safety evidence."""
    result = {"value": None, "unit": field.unit, "quality": "unavailable",
              "ha_observed_at": None, "vehicle_measured_at": None}
    if state is None:
        return result
    # Recorder keeps its HA state-change timestamps for ordering and paging.
    # A live RAK Car field instead reports its own validated receipt timestamp.
    # A later HA publication of unchanged data cannot fabricate new evidence.
    field_observation = source == PRIMARY_SOURCE_DOMAIN and field.suffix not in DISPLAY_METADATA
    reference = state.last_updated if historical else datetime.now(timezone.utc)
    result["ha_observed_at"] = state.last_updated.isoformat()
    if field_observation and not historical:
        observed = source_observed_at(state, at=reference)
        result["ha_observed_at"] = observed.isoformat() if observed is not None else None
    raw = state.state
    if raw == "unavailable":
        return result
    if raw == "unknown":
        result["quality"] = "unknown"
        return result
    # Retain known typed observations without age expiry. Do not invent a
    # new receipt time or claim physical freshness. Source disconnect clears
    # its published state, and unknown/null remains unavailable.
    if field_observation and not source_observation_usable(state, at=reference):
        return result
    try:
        if field.domain == "binary_sensor":
            if raw not in ("on", "off"):
                raise ValueError
            value = raw == "on"
        elif field.kind in ("text", "timestamp"):
            if not display or not isinstance(raw, str) or not raw.strip() or len(raw) > 128:
                raise ValueError
            if any(not char.isprintable() for char in raw):
                raise ValueError
            if raw.strip().lower() in ("unknown", "none", "null", "unavailable"):
                result["quality"] = "unknown"
                return result
            if field.kind == "timestamp":
                instant = datetime.fromisoformat(raw)
                if instant.tzinfo is None or instant.utcoffset() is None:
                    raise ValueError
                value = instant.astimezone(timezone.utc).isoformat()
            else:
                value = raw
        else:
            actual_unit = state.attributes.get("unit_of_measurement")
            if (source == SOURCE_DOMAIN and display and actual_unit is None
                    and ALL_FIELDS.get(field.suffix) == field
                    and field.suffix in DISPLAY_UNIT_FALLBACK):
                actual_unit = DISPLAY_UNIT_FALLBACK[field.suffix]
            value = normalized_number(raw, actual_unit, field)
    except (ValueError, TypeError, OverflowError):
        result["quality"] = "invalid"
        return result
    result["value"] = value
    if field_observation and display and not historical:
        result["vehicle_measured_at"] = source_measured_at(state, observed)
    # The source may merge stale fields or map absent binary values to off.
    result["quality"] = "unverified"
    return result


class Telemetry:
    def __init__(self, hass):
        self.hass = hass

    def extended_snapshot(self, entry_id, *, location_allowed=False):
        from .sensor_catalog import read_catalog, VERSION
        result = self.snapshot(entry_id, display=True, include_last_known=True)
        entry = self.hass.config_entries.async_get_entry(entry_id)
        result["sensor_catalog_version"] = VERSION
        result["sensors"] = read_catalog(self.hass, entry.data, location=location_allowed)
        if not active_binding(self.hass, entry_id):
            raise TelemetryUnavailable
        return result

    def snapshot(self, entry_id, *, location=False, display=False, include_last_known=False):
        if not active_binding(self.hass, entry_id):
            raise TelemetryUnavailable
        entry = self.hass.config_entries.async_get_entry(entry_id)
        fields = LOCATION if location else (display_fields(self.hass, entry.data) if display else FIELDS)
        result = {}
        for key, field in fields.items():
            entity_id = resolve_entity(self.hass, entry.data, field)
            if key in {"engine_running", "fuel_percent"} and (source_domain(entry.data) != PRIMARY_SOURCE_DOMAIN or entity_id is None):
                continue  # preserve the legacy wire shape for sources without this field
            result[key] = project(self.hass.states.get(entity_id) if entity_id else None, field, display=display, source=source_domain(entry.data), include_last_known=include_last_known and not location)
        if location and any(result[k]["value"] is None for k in ("latitude", "longitude")):
            for key in ("latitude", "longitude"):
                result[key]["value"] = None
                if result[key]["quality"] == "unverified":
                    result[key]["quality"] = "unavailable"
        return {"fields": result, "safety_evidence_available": False}
