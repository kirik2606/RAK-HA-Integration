"""Bounded read-only source-declared catalog, not a generic HA registry export.

Only the installed RAK Car source's explicitly declared optional sensor types
are eligible. No imports/requests to the source transport, no raw attributes
or caller-supplied entity IDs. The source contract must not declare private
data as public telemetry. Unknown/malformed metadata fails closed.
"""
import json
import re
import sys
from .const import PRIMARY_SOURCE_DOMAIN, source_domain
from .telemetry import ALL_FIELDS, Field, project, resolve_entity

VERSION = 1
MAX_SENSORS = 96
MAX_CATALOG_BYTES = 40000
KEY = re.compile(r"[a-z][a-z0-9_]{0,62}")
PATH = re.compile(r"[A-Za-z][A-Za-z0-9_.]{0,127}")
PRIVATE = frozenset({
    "id", "vin", "serial", "serialno", "imei", "imsi", "iccid", "msisdn",
    "phone", "email", "token", "password", "secret", "credential", "address",
    "account", "username", "login", "user", "deviceid", "clientid", "key",
    "latitude", "longitude", "lat", "lon", "lng", "coordinate", "coordinates",
    "location", "geolocation", "position",
})
KINDS = {"text", "number", "nonnegative", "percent"}


def permitted_name(key, path):
    return (isinstance(key, str) and KEY.fullmatch(key) is not None
            and key not in ALL_FIELDS and isinstance(path, str) and PATH.fullmatch(path) is not None
            and not PRIVATE.intersection(re.split(r"[_.]+", (key + "." + path).lower())))


def valid_name(value):
    return isinstance(value, str) and 0 < len(value.strip()) and len(value) <= 80 and all(c.isprintable() for c in value)


def definitions(optional, sim2, *, location):
    """The source metadata is explicit and typed; never infer type from HA state."""
    candidates = {}
    if isinstance(optional, dict):
        for key, definition in optional.items():
            if not isinstance(definition, (tuple, list)) or len(definition) != 5:
                continue
            name, path, kind, _icon, enabled = definition
            if (not permitted_name(key, path) or not valid_name(name)
                    or not isinstance(kind, str) or kind not in KINDS or type(enabled) is not bool):
                continue
            if (path.split(".")[0] in {"geo", "geo_ext"}
                    or "gps" in key or "glonass" in key or "gnss" in key) and not location:
                continue
            field = Field("sensor", key, "%" if kind == "percent" else None,
                          0 if kind in {"percent", "nonnegative"} else None,
                          100 if kind == "percent" else None,
                          "text" if kind == "text" else "number")
            candidates[key] = (name, field)
    # SIM2 is an explicitly defined optional group with raw/unknown signal scale.
    # No SIM identifiers, phone numbers, or undeclared additional data.
    if isinstance(sim2, dict):
        for key, kind in (("sim2_vendor", "text"), ("sim2_balance", "number"),
                          ("sim2_signal_level", "number")):
            definition = sim2.get(key)
            if not isinstance(definition, (tuple, list)) or len(definition) != 6:
                continue
            name, unit, _class, _icon, path, _state_class = definition
            if unit is not None or not permitted_name(key, path) or not valid_name(name):
                continue
            candidates[key] = (name, Field("sensor", key, kind=kind))
    return candidates


def read_catalog(hass, binding, *, location=False):
    if source_domain(binding) != PRIMARY_SOURCE_DOMAIN:
        return []
    # Entity platforms have loaded these modules before the catalog can have
    # registered members. Do not load another integration or execute source I/O.
    optional_module = sys.modules.get("custom_components.rak_car.optional_telemetry")
    const_module = sys.modules.get("custom_components.rak_car.const")
    fields = definitions(getattr(optional_module, "OPTIONAL_TELEMETRY", None),
                         getattr(const_module, "SIM2_SENSOR_TYPES", None), location=location)
    result = []
    size = 2  # JSON array brackets; ensure_ascii matches the wire serializer.
    for key, (name, field) in sorted(fields.items()):
        entity_id = resolve_entity(hass, binding, field)
        if entity_id is None:
            continue  # Not yet discovered, disabled, or foreign vehicle.
        if len(result) >= MAX_SENSORS:
            break
        state = hass.states.get(entity_id)
        # Text is a bounded provider status from a declared sensor, not HA
        # attributes. Canonical number units are declared, not invented.
        reading = project(state, field, display=True, source=PRIMARY_SOURCE_DOMAIN, include_last_known=True)
        if state is not None and field.kind == "text" and state.attributes.get("unit_of_measurement") is not None:
            reading = {**reading, "value": None, "quality": "invalid"}
            reading.pop("last_known_value", None)
        row = {"id": key, "name": name, "kind": field.kind, "category": "other", **reading}
        size += len(json.dumps(row, ensure_ascii=True).encode("ascii")) + 2
        if size > MAX_CATALOG_BYTES:
            break
        result.append(row)
    return result
