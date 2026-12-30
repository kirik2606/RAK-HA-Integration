"""Read-only, allowlisted HA telemetry. Never establishes command safety."""
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal, DecimalException
from math import isfinite
from datetime import datetime, timedelta, timezone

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
    choices: frozenset[str] | None = None
    observation_only: bool = False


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

# Normalized, current display-only RAK Car observations. The entity suffix
# remote_start is retained; the original wire key is a StarLine-only alias
# because published Android uses its mere presence to switch command semantics.
AUTOSTART_DISPLAY_FIELDS = {
    "remote_start_session": Field("binary_sensor", "remote_start", observation_only=True),
    "remote_start_phase": Field("sensor", "remote_start_phase", kind="text",
                                choices=frozenset({"off", "starting", "on"}),
                                observation_only=True),
    "program_neutral": Field("binary_sensor", "program_neutral", observation_only=True),
    "remote_start_remaining_seconds": Field("sensor", "remote_start_remaining_seconds",
                                            "s", 0, 86400, "integer", observation_only=True),
    "remote_start_remaining_minutes": Field("sensor", "remote_start_remaining_minutes",
                                            "min", 0, 1440, "integer", observation_only=True),
    "remote_start_until": Field("sensor", "remote_start_until",
                                kind="timestamp", observation_only=True),
    "remote_start_readiness": Field("sensor", "remote_start_readiness", kind="text",
                                    choices=frozenset({"ready", "blocked", "unknown"}),
                                    observation_only=True),
    "remote_start_reason": Field("sensor", "remote_start_reason", kind="text",
                                 choices=frozenset({"program_neutral_required", "provider_disabled",
                                                    "engine_start_not_configured"}),
                                 observation_only=True),
}
LEGACY_STARLINE_AUTOSTART = Field("binary_sensor", "remote_start")
AUTOSTART_RESERVED_FIELDS = frozenset(
    {*AUTOSTART_DISPLAY_FIELDS, *(field.suffix for field in AUTOSTART_DISPLAY_FIELDS.values())}
)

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


AUTOSTART_PHASE_FRESHNESS = timedelta(seconds=120)


def phase_provider(client):
    provider = getattr(client, "provider", None)
    if provider is None and getattr(client, "tecel_autostart_phase_supported", False) is True:
        return "prizrak"  # Native Tecel does not declare a generic provider attribute.
    return provider


def phase_car_client(hass, binding):
    """Find a native phase-capable adapter of the bound entry."""
    if source_domain(binding) != PRIMARY_SOURCE_DOMAIN:
        return None
    coordinator = hass.data.get(PRIMARY_SOURCE_DOMAIN, {}).get(binding[CONF_SOURCE_ENTRY])
    client = getattr(coordinator, "client", None)
    return client if phase_provider(client) in {"prizrak", "zont"} else None


def exact_phase_source(hass, binding):
    """Match only the supported native RAK Car source and exact catalog device."""
    client = phase_car_client(hass, binding)
    if client is None:
        return None
    coordinator = hass.data[PRIMARY_SOURCE_DOMAIN][binding[CONF_SOURCE_ENTRY]]
    devices = [row["device_id"] for row in (getattr(coordinator, "catalog", None) or ())
               if isinstance(row, Mapping) and type(row.get("device_id")) in (str, int)
               and str(row["device_id"]) == binding[CONF_SOURCE_ID]]
    return (client, devices[0]) if len(devices) == 1 else None


def exact_native_provider(hass, binding):
    """Native provider of one exact, typed catalog match; no guessed bindings."""
    if source_domain(binding) != PRIMARY_SOURCE_DOMAIN:
        return None
    coordinator = hass.data.get(PRIMARY_SOURCE_DOMAIN, {}).get(binding[CONF_SOURCE_ENTRY])
    matches = [row for row in (getattr(coordinator, "catalog", None) or ())
               if isinstance(row, Mapping) and type(row.get("device_id")) in (str, int)
               and str(row["device_id"]) == binding[CONF_SOURCE_ID]]
    return phase_provider(getattr(coordinator, "client", None)) if len(matches) == 1 else None


# A native aggregate is not an individual door, an alarm state or an action.
AGGREGATE_FIELDS = {key: Field("binary_sensor", key) for key in ("doors", "siren")}
AGGREGATE_PROVIDERS = {"doors": {"zont", "starline"}, "siren": {"zont"}}


def display_fields(hass, binding):
    """Select read-only extensions by exact source registration, not current values."""
    if source_domain(binding) != PRIMARY_SOURCE_DOMAIN:
        return DISPLAY_FIELDS
    registry = er.async_get(hass)
    fields = {**DISPLAY_FIELDS, **{
        key: field for key, field in AUTOSTART_DISPLAY_FIELDS.items()
        if key != "remote_start_phase" and _registered_entity(registry, binding, field) is not None
    }}
    phase = AUTOSTART_DISPLAY_FIELDS["remote_start_phase"]
    if ("remote_start_session" in fields and exact_phase_source(hass, binding) is not None
            and _registered_entity(registry, binding, phase) is not None):
        fields["remote_start_phase"] = phase
    provider = exact_native_provider(hass, binding)
    for key, field in AGGREGATE_FIELDS.items():
        if provider in AGGREGATE_PROVIDERS[key] and resolve_entity(hass, binding, field):
            fields[key] = field
    if provider == "starline":
        # Also keep the placeholder on older Car versions without an entity.
        fields["remote_start"] = LEGACY_STARLINE_AUTOSTART
    return fields


def _registered_entity(registry, binding, field):
    domain = source_domain(binding)
    if domain is None:
        return None
    unique_id = f"{domain}_{binding[CONF_SOURCE_ID]}_{field.suffix}"
    entity_id = registry.async_get_entity_id(field.domain, domain, unique_id)
    if entity_id is None:
        return None
    item = registry.async_get(entity_id)
    if (item is None or item.platform != domain or item.unique_id != unique_id
            or item.device_id != binding[CONF_DEVICE_ID]
            or item.config_entry_id != binding[CONF_SOURCE_ENTRY]
            or item.domain != field.domain):
        return None
    return entity_id, item


def resolve_entity(hass, binding, field):
    if source_domain(binding) is None:
        return None
    registered = _registered_entity(er.async_get(hass), binding, field)
    if registered is None or registered[1].disabled_by is not None:
        return None
    return registered[0]


# Only registered display fields opt into these distance conversions.
_DISPLAY_DISTANCE_SCALE = {
    ("m", "km"): Decimal("0.001"), ("mi", "km"): Decimal("1.609344"),
    ("km", "m"): Decimal("1000"), ("ft", "m"): Decimal("0.3048"),
}


def normalized_number(raw, actual_unit, field, *, display_units=False):
    if not isinstance(raw, str) or len(raw) > 64:
        raise ValueError
    number = float(raw)
    if not isfinite(number):
        raise ValueError
    units = (actual_unit, field.unit)
    # Convert the input decimal before making a JSON float: 68.27 °F is
    # 20.15 °C, not 20.149999... . Do not round to a display precision here.
    if display_units and (units in (("°F", "°C"), ("K", "°C")) or units in _DISPLAY_DISTANCE_SCALE):
        try:
            d = Decimal(raw)
            if units == ("°F", "°C"):
                number = float((d - 32) * 5 / 9)
            elif units == ("K", "°C"):
                if d < 0:
                    raise ValueError
                number = float(d - Decimal("273.15"))
            else:
                number = float(d * _DISPLAY_DISTANCE_SCALE[units])
        except DecimalException as exc:
            raise ValueError from exc
    elif actual_unit != field.unit:
        if display_units and (actual_unit, field.unit) == ("mV", "V"):
            number /= 1000
        elif display_units and (actual_unit, field.unit) == ("m/s", "km/h"):
            number *= 3.6
        elif (actual_unit, field.unit) == ("°F", "°C"):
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


def _source_field_timestamp(state, observed, attribute):
    """Validate a source timestamp against its own field receipt."""
    raw = state.attributes.get(attribute)
    if observed is None or not isinstance(raw, str) or not 0 < len(raw) <= 64:
        return None
    try:
        measured = datetime.fromisoformat(raw)
        if measured.tzinfo is None or measured.utcoffset() is None or measured > observed:
            return None
        return measured.astimezone(timezone.utc).isoformat()
    except (ValueError, TypeError, OverflowError):
        return None


def source_measured_at(state, observed):
    """Accept only a separate, timezone-aware provider measurement timestamp."""
    return _source_field_timestamp(state, observed, "vehicle_measured_at")


def _coherent_native_coordinates(states, now):
    """One point, not two independently retained coordinates.

    Older source adapters expose neither clock and keep the existing legacy
    contract. Once either coordinate declares a physical-fix or packet-order
    instant, both must declare the same independently validated instant. Packet
    order is only used for pairing; it is not exposed as a vehicle measurement.
    """
    rows = (states.get("latitude"), states.get("longitude"))
    if any(row is None for row in rows):
        return False
    observed = [source_observed_at(row, at=now) for row in rows]
    for attribute in ("vehicle_measured_at", "source_packet_at"):
        if all(row.attributes.get(attribute) is None for row in rows):
            continue
        stamps = [_source_field_timestamp(row, receipt, attribute)
                  for row, receipt in zip(rows, observed)]
        if stamps[0] is None or stamps[0] != stamps[1]:
            return False
    # In the native packet-aware contract, unstamped events still carry an
    # exact local receipt. Two unrelated events are not one coordinate fix.
    # A validated matching physical fix is stronger than local receipt time.
    if all(row.attributes.get(attribute) is None for row in rows
           for attribute in ("source_packet_at", "vehicle_measured_at")):
        if any(row.attributes.get("field_received_at") is not None for row in rows):
            receipts = [_source_field_timestamp(row, min(now, row.last_updated), "field_received_at")
                        for row in rows]
            if receipts[0] is None or receipts[0] != receipts[1]:
                return False
    return True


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


def project_vehicle_presence(state, provider):
    """Only a typed, explicit native vehicle-status contract; no HA inference.

    Source status and receipt stay independent. A retained row remains
    retained; HA's last_updated/last_reported does not renew either clock.
    """
    if provider not in {"pandora", "starline", "zont"} or not source_observation_usable(state):
        return None
    attrs = state.attributes
    online = attrs.get("vehicle_presence_online")
    basis = attrs.get("vehicle_presence_basis")
    if type(online) is not bool or state.state != ("on" if online else "off") or basis != f"{provider}_status":
        return None
    observed = source_observed_at(state)
    stamp = _source_field_timestamp(state, observed, "vehicle_presence_observed_at")
    if stamp is None:
        return None
    if provider == "pandora":
        if stamp != source_measured_at(state, observed):
            return None
    elif stamp != observed.isoformat():
        return None
    result = {"online": online, "basis": basis, "observed_at": stamp}
    if provider == "starline":
        activity = _source_field_timestamp(state, observed, "vehicle_presence_activity_at")
        if activity is None:
            return None
        result["activity_at"] = activity
    return result


def project(state, field, *, display=False, source=SOURCE_DOMAIN, historical=False, include_last_known=False):
    """Display data is not trustworthy vehicle safety evidence."""
    result = {"value": None, "unit": field.unit, "quality": "unavailable",
              "ha_observed_at": None, "vehicle_measured_at": None}
    if state is None or (field.observation_only and
                         (not display or historical or source != PRIMARY_SOURCE_DOMAIN)):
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
        if (field_observation and display and not historical and field == EXTRA["engine_running"]
                and state.attributes.get("measurement_conflict") is True):
            # An explicitly inconsistent source reading is not merely absent.
            result["measurement_conflict"] = True
            # Order this conflict only against the same source's packet
            # clock; neither HA receipt nor physical measurement is that clock.
            packet = _source_field_timestamp(state, observed, "source_packet_at")
            if packet is not None and packet == _source_field_timestamp(state, observed, "measurement_conflict_at"):
                result["measurement_conflict_at"] = packet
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
                if field.choices is not None and raw not in field.choices:
                    raise ValueError
                value = raw
        else:
            actual_unit = state.attributes.get("unit_of_measurement")
            if (source == SOURCE_DOMAIN and display and actual_unit is None
                    and ALL_FIELDS.get(field.suffix) == field
                    and field.suffix in DISPLAY_UNIT_FALLBACK):
                actual_unit = DISPLAY_UNIT_FALLBACK[field.suffix]
            # HA may omit the optional class on legacy entities. Never read a
            # foreign magnitude as this field when the class is explicitly given.
            display_class = {("mV", "V"): "voltage", ("m/s", "km/h"): "speed",
                             ("K", "°C"): "temperature", ("m", "km"): "distance",
                             ("km", "m"): "distance"}.get((actual_unit, field.unit))
            if display_class and state.attributes.get("device_class") not in (None, display_class):
                raise ValueError
            value = normalized_number(raw, actual_unit, field, display_units=(
                display and ALL_FIELDS.get(field.suffix) == field))
            if field.kind == "integer":
                if not value.is_integer():
                    raise ValueError
                value = int(value)
    except (ValueError, TypeError, OverflowError):
        result["quality"] = "invalid"
        return result
    result["value"] = value
    if field_observation and field == BINARY["central_lock"] and not historical:
        origin = state.attributes.get("state_source")
        assumed = state.attributes.get("assumed_state")
        if origin == "derived_from_guard" or assumed is True:
            # One guard signal must not count twice in an automatic Stop.
            # Keep its useful value for other read/condition projections.
            result["assumed_state"] = True
            if display and origin == "derived_from_guard":
                result["state_source"] = origin
        elif display and origin == "provider" and assumed is False:
            result.update(state_source="provider", assumed_state=False)
    if field_observation and display and not historical:
        # Keep the existing wire quality for older readers; this flag only
        # qualifies a retained odometer for presentation.
        if field == NUMERIC["odometer"] and state.attributes.get("last_known") is True:
            result["last_known"] = True
        result["vehicle_measured_at"] = source_measured_at(state, observed)
        # Native packet order is optional, separate from the local observation
        # and a physical measurement. Explicit null/malformed is not the same
        # as an older source that never offered this clock. No permissions or
        # command/physical success are inferred here.
        if "source_packet_at" in state.attributes:
            result["source_packet_at"] = _source_field_timestamp(state, observed, "source_packet_at")
    # The source may merge stale fields or map absent binary values to off.
    result["quality"] = ("stale" if field.observation_only and state.attributes.get("last_known") is True
                         else "unverified")
    return result


def phase_registered(hass, binding):
    """Detect the versioned pair independently of the current sensor values."""
    if exact_phase_source(hass, binding) is None:
        return False
    registry = er.async_get(hass)
    return all(_registered_entity(registry, binding, AUTOSTART_DISPLAY_FIELDS[key]) is not None
               for key in ("remote_start_phase", "remote_start_session"))


def _phase_pair(phase, mode, now):
    # Both rows must come from the same observation. An HA update by itself
    # never refreshes it, and an unknown mode with no receipt proves nothing.
    phase_at = source_observed_at(phase, at=now)
    mode_at = source_observed_at(mode, at=now)
    if phase_at is None or phase_at != mode_at:
        return None, False
    expected = {"off": "off", "starting": "unknown", "on": "on"}
    if phase.state not in expected or mode.state != expected[phase.state]:
        return None, False
    def current(row):
        quality = row.attributes.get("quality")
        return (row.attributes.get("last_known") is False
                and (quality == "unverified" or (row.state == "unknown" and quality == "unknown")))

    def retained(row):
        return row.attributes.get("quality") == "stale" and row.attributes.get("last_known") is True

    last_off = phase.state == "off" and all(current(row) or retained(row) for row in (phase, mode))
    if not all(current(row) for row in (phase, mode)) or now - phase_at >= AUTOSTART_PHASE_FRESHNESS:
        return None, last_off
    return phase.state, last_off


def _autostart_state(hass, binding, key):
    entity = resolve_entity(hass, binding, AUTOSTART_DISPLAY_FIELDS[key])
    return hass.states.get(entity) if entity else None


def _zont_explicit_block(readiness, reason, now):
    # The source supplies a negative capability only. The text pair must
    # come from the same observation to avoid clearing or reusing one half.
    seen = source_observed_at(readiness, at=now)
    return (seen is not None and seen == source_observed_at(reason, at=now)
            and now - seen < AUTOSTART_PHASE_FRESHNESS
            and all(row.attributes.get("quality") == "unverified"
                    and row.attributes.get("last_known") is False for row in (readiness, reason))
            and readiness.state == "blocked"
            and reason.state in {"provider_disabled", "engine_start_not_configured"})


def _zont_start_veto(hass, binding, now):
    """Only explicit known negative evidence restricts Start on the native button path.

    The native source still owns permissions and performs command-time validation.
    Retained state can veto but never proves physical success. A newer explicit
    session OFF supersedes an older ON/starting observation even if HA delivered
    the two entities independently.
    """
    readiness = _autostart_state(hass, binding, "remote_start_readiness")
    reason = _autostart_state(hass, binding, "remote_start_reason")
    if (source_observation_usable(readiness, at=now)
            and source_observation_usable(reason, at=now)
            and source_observed_at(readiness, at=now) == source_observed_at(reason, at=now)
            and readiness.state == "blocked"
            and reason.state in {"provider_disabled", "engine_start_not_configured"}):
        return True
    engine_entity = resolve_entity(hass, binding, EXTRA["engine_running"])
    engine = hass.states.get(engine_entity) if engine_entity else None
    if source_observation_usable(engine, at=now) and engine.state == "on":
        return True
    session = []
    for key, values in (("remote_start_phase", {"off": False, "starting": True, "on": True}),
                        ("remote_start_session", {"off": False, "on": True})):
        row = _autostart_state(hass, binding, key)
        if source_observation_usable(row, at=now) and row.state in values:
            session.append((source_observed_at(row, at=now), values[row.state]))
    # Missing/malformed telemetry is not a veto. On a contradictory equal
    # timestamp, an explicit running/starting indication wins.
    return bool(session and max(session)[1])


def retained_start_proof(hass, binding):
    """Additive exact-offer evidence; never a canonical or fresh state field."""
    target = exact_phase_source(hass, binding)
    if (target is None or phase_provider(target[0]) != "prizrak"
            or getattr(target[0], "command_session_independent", False) is not True
            or getattr(target[0], "tecel_autostart_phase_supported", False) is not True
            or not phase_registered(hass, binding)):
        return None
    read_proof = getattr(target[0], "retained_manual_start_proof", None)
    generation = read_proof(target[1]) if callable(read_proof) else None
    if not isinstance(generation, str) or not generation:
        return None
    phase = _autostart_state(hass, binding, "remote_start_phase")
    mode = _autostart_state(hass, binding, "remote_start_session")
    now = datetime.now(timezone.utc)
    _, last_off = _phase_pair(phase, mode, now)
    seen = source_observed_at(phase, at=now)
    return ({"phase": "off", "session": False, "observed_at": seen.isoformat(), "proof_generation": generation}
            if last_off and seen else None)


def native_cached_phase_current(hass, binding, action):
    """Match the current projected phase; neither half alone authorizes an offer."""
    if action not in {"start", "stop"} or not phase_registered(hass, binding):
        return False
    phase, _ = _phase_pair(_autostart_state(hass, binding, "remote_start_phase"),
                          _autostart_state(hass, binding, "remote_start_session"),
                          datetime.now(timezone.utc))
    return phase == ("off" if action == "start" else "on")


def phase_command(hass, binding, action, *, tecel_adapter=False):
    """Restrict the existing transport; not an authority or a new command."""
    target = exact_phase_source(hass, binding)
    if target is None:
        return False
    tecel = phase_provider(target[0]) == "prizrak"
    now = datetime.now(timezone.utc)
    if not tecel and action == "start":
        # The registered HA button and bound native adapter retain command
        # authority, independently from optional START/OFF telemetry freshness.
        return not _zont_start_veto(hass, binding, now)
    if not phase_registered(hass, binding):
        # Before HA creates the entities use the new Tecel send-time guard.
        return action == "start" if tecel_adapter else True
    phase_state = _autostart_state(hass, binding, "remote_start_phase")
    mode_state = _autostart_state(hass, binding, "remote_start_session")
    phase, last_off = _phase_pair(phase_state, mode_state, now)
    if action == "stop":
        if phase == "on":
            # A native HA button may still show its previous availability. With
            # fresh ON, veto explicitly removed capability, not a transient lock
            # or an unrelated field's age. Old source contracts remain intact.
            supports = getattr(target[0], "supports_command", None)
            return tecel or not callable(supports) or supports(target[1], "AutolaunchOff") is True
        if not tecel and _retained_zont_on(target, phase_state, mode_state, now):
            # Only the bound source can authorize Stop in the absence of a
            # current phase. A ticking deadline is display data, not permission.
            allowed = getattr(target[0], "command_available", None)
            return callable(allowed) and allowed(target[1], "AutolaunchOff") is True
        return False
    # With no vendor observation the new Car adapter may still admit a
    # Start based on separate engine evidence. Never bypass a concrete
    # conflicting pair, and never rely on a button fallback.
    adapter_owns_missing = tecel_adapter and all(
        row is None or row.state in ("unknown", "unavailable") for row in (phase_state, mode_state))
    return last_off or adapter_owns_missing


def _retained_zont_on(target, phase_state, mode_state, now):
    if (target is None or phase_provider(target[0]) != "zont"
            or not all(source_observation_usable(row, at=now) and row.state == "on"
                       for row in (phase_state, mode_state))):
        return False
    return source_observed_at(phase_state, at=now) == source_observed_at(mode_state, at=now)


def _valid_zont_deadline(target, phase_state, mode_state, until, now):
    if (not _retained_zont_on(target, phase_state, mode_state, now)
            or not until or until.get("quality") not in {"unverified", "stale"}
            or not isinstance(until.get("value"), str)):
        return False
    try:
        # Absolute provider deadline; neither an HA read nor wall clock refreshes it.
        deadline = datetime.fromisoformat(until["value"])
        receipt = datetime.fromisoformat(until["ha_observed_at"])
        return (source_observed_at(phase_state, at=now) <= receipt <= now < deadline
                and deadline - receipt <= timedelta(days=1))
    except (ValueError, TypeError, OverflowError):
        return False


def _tecel_timer_continuation(target, phase_state, mode_state, timer, now):
    """Report only a native ticking minute sample; never renew the phase pair or Start/Stop."""
    if (target is None or phase_provider(target[0]) != "prizrak" or not timer
            or timer["quality"] not in ("unverified","stale") or timer["unit"] != "min"
            or type(timer["value"]) is not int or not 1 <= timer["value"] <= 1440
            or phase_state is None or mode_state is None
            or phase_state.state != "on" or mode_state.state != "on"
            or not all(source_observation_usable(row, at=now) for row in (phase_state,mode_state))):
        return None
    at = source_observed_at(phase_state, at=now)
    if at is None or at != source_observed_at(mode_state, at=now):
        return None
    current = getattr(target[0], "active_timer_sample", None)
    if not callable(current):
        return None
    sample = current(target[1])
    if not (isinstance(sample, tuple) and len(sample)==2 and type(sample[0]) is int
            and sample[0] == timer["value"] and isinstance(sample[1], datetime)
            and sample[1].tzinfo is not None and sample[1].isoformat() == timer["ha_observed_at"]):
        return None
    get_reference = getattr(target[0], "active_timer_reference", None)
    if not callable(get_reference):
        return None
    ref = get_reference(target[1])
    if not (isinstance(ref,tuple) and len(ref)==2 and isinstance(ref[0],datetime)
            and ref[0].tzinfo is not None and ref[0] <= sample[1] <= now
            and now-ref[0] < timedelta(minutes=sample[0])):
        return None
    return ref[0]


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
        states = {}
        for key, field in fields.items():
            entity_id = resolve_entity(self.hass, entry.data, field)
            if key in {"engine_running", "fuel_percent"} and (source_domain(entry.data) != PRIMARY_SOURCE_DOMAIN or entity_id is None):
                continue  # preserve the legacy wire shape for sources without this field
            state = self.hass.states.get(entity_id) if entity_id else None
            if key in ("remote_start_phase", "remote_start_session", "remote_start_readiness", "remote_start_reason",
                       "latitude", "longitude"):
                states[key] = state
            result[key] = project(state, field, display=display, source=source_domain(entry.data), include_last_known=include_last_known and not location)
            if key == "connection" and display and not location:
                presence = project_vehicle_presence(state, exact_native_provider(self.hass, entry.data))
                if presence is not None:
                    result[key]["vehicle_presence"] = presence
                    if state.attributes.get("last_known") is True:
                        result[key]["last_known"] = True
        if "remote_start_phase" in result:
            now = datetime.now(timezone.utc)
            target = exact_phase_source(self.hass, entry.data)
            phase, _ = _phase_pair(states.get("remote_start_phase"), states.get("remote_start_session"), now)
            if phase is None:
                # The additive native pair is one observation. Clear an
                # inconsistent pair for both old and new Android readers.
                for key in ("remote_start_phase", "remote_start_session"):
                    result[key] = project(None, fields[key])
            minutes_key = "remote_start_remaining_minutes"
            continuation = phase in (None, "on") and _tecel_timer_continuation(
                target, states.get("remote_start_phase"), states.get("remote_start_session"), result.get(minutes_key), now)
            if continuation:
                result[minutes_key]["tecel_active_timer"] = True
                result[minutes_key]["tecel_timer_reference_at"] = continuation.isoformat()
            elif (minutes_key in result and target is not None and phase_provider(target[0]) == "prizrak"
                    and callable(getattr(target[0], "active_timer_reference", None))):
                # Native adapter does not vouch for the retained HA entity at this instant.
                result[minutes_key] = project(None,fields[minutes_key])
            zont = target is not None and phase_provider(target[0]) == "zont"
            valid_until = _valid_zont_deadline(target, states.get("remote_start_phase"),
                                              states.get("remote_start_session"), result.get("remote_start_until"), now)
            if display and zont and valid_until:
                # The validated absolute deadline can outlive the phase. It is
                # an estimated readout, not a phase or completion signal.
                result["remote_start_until"]["zont_active_deadline"] = True
            if zont and "remote_start_until" in result and not valid_until:
                result["remote_start_until"] = project(None, fields["remote_start_until"])
            if phase != "on":
                for key in ("remote_start_remaining_minutes", "remote_start_until", "remote_start_remaining_seconds"):
                    if key in result and not (key == minutes_key and continuation or key == "remote_start_until" and valid_until):
                        result[key] = project(None, fields[key])
            if target is not None and phase_provider(target[0]) == "zont" and not _zont_explicit_block(
                    states.get("remote_start_readiness"), states.get("remote_start_reason"), now):
                for key in ("remote_start_readiness", "remote_start_reason"):
                    if key in result:
                        result[key] = project(None, fields[key])
        if location:
            pair = (result["latitude"], result["longitude"])
            # Do not compare HA receipt times: sequential publication of one
            # real fix need not share them. Instead validate source clocks of
            # the full coordinate pair, including mixed or malformed clocks.
            native_mismatch = (source_domain(entry.data) == PRIMARY_SOURCE_DOMAIN
                               and not _coherent_native_coordinates(states, datetime.now(timezone.utc)))
            if native_mismatch or any(row["value"] is None for row in pair):
                for row in pair:
                    row["value"] = None
                    if row["quality"] == "unverified":
                        row["quality"] = "unavailable"
        return {"fields": result, "safety_evidence_available": False}
