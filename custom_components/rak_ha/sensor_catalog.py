"""Bounded read-only source-declared catalog, not a generic HA registry export.

Only the installed RAK Car source's explicitly declared optional types and
administrator-configured numeric sensors of the bound vehicle are eligible. No imports/requests to the source transport, no raw attributes
or caller-supplied entity IDs. The source contract must not declare private
data as public telemetry. Unknown/malformed metadata fails closed.
"""
import json
import re
import sys
from collections.abc import Mapping
from homeassistant.config_entries import ConfigEntryState
from homeassistant.helpers import entity_registry as er
from .const import (PRIMARY_SOURCE_DOMAIN, CONF_DEVICE_ID, CONF_SOURCE_ENTRY,
                    CONF_SOURCE_ID, source_domain)
from .telemetry import (AGGREGATE_FIELDS, ALL_FIELDS, AUTOSTART_RESERVED_FIELDS, Field,
                        project, resolve_entity, normalized_number)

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
            and key not in ALL_FIELDS and key not in AUTOSTART_RESERVED_FIELDS and key not in AGGREGATE_FIELDS
            and isinstance(path, str) and PATH.fullmatch(path) is not None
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


CUSTOM_UUID = re.compile(r"[0-9a-f]{32}")


def custom_rows(hass, binding, *, location):
    """Export local calculated readings, never cloud observation evidence.

    An HA administrator explicitly assigns a custom sensor to a car. Because
    arbitrary Jinja inputs can include location, require location permission
    in addition to the extended snapshot's vehicle.read authorization.
    Do not execute templates or disclose their sources, entity IDs or attributes.
    """
    if not location:
        return
    entry_id = binding.get(CONF_SOURCE_ENTRY)
    entry = hass.config_entries.async_get_entry(entry_id)
    if (entry is None or entry.domain != PRIMARY_SOURCE_DOMAIN
            or entry.state is not ConfigEntryState.LOADED):
        return
    definitions = entry.options.get("custom_sensors", {})
    if not isinstance(definitions, Mapping):
        return
    registry = er.async_get(hass)
    for sensor_id, definition in sorted(definitions.items(), key=lambda item: str(item[0])):
        if (not isinstance(sensor_id, str) or not CUSTOM_UUID.fullmatch(sensor_id)
                or not isinstance(definition, Mapping)
                or definition.get("device_id") != binding.get(CONF_SOURCE_ID)):
            continue
        name = definition.get("name")
        unit = definition.get("unit") or None
        if not isinstance(name, str) or not name.strip() or len(name) > 100 or not name.isprintable():
            continue
        # Android bounds names and units in UTF-16 code units.
        name = name.strip().encode("utf-16-le")[:160].decode("utf-16-le", errors="ignore")
        if unit is not None and (not isinstance(unit, str) or not unit.isprintable()
                                 or not unit.strip() or len(unit.encode("utf-16-le")) > 48):
            continue
        unique_id = f"rak_car_custom_{entry_id}_{sensor_id}"
        entity_id = registry.async_get_entity_id("sensor", PRIMARY_SOURCE_DOMAIN, unique_id)
        item = registry.async_get(entity_id) if entity_id else None
        if (item is None or item.disabled_by is not None
                or item.platform != PRIMARY_SOURCE_DOMAIN or item.domain != "sensor"
                or item.unique_id != unique_id or item.config_entry_id != entry_id
                or item.device_id != binding.get(CONF_DEVICE_ID)):
            continue
        key = f"custom_{sensor_id}"
        row = {"id": key, "name": name, "kind": "number", "category": "other",
               "value": None, "unit": unit, "quality": "unavailable",
               "ha_observed_at": None, "vehicle_measured_at": None}
        state = hass.states.get(entity_id)
        if state is not None:
            row["ha_observed_at"] = state.last_updated.isoformat()
            if state.state == "unknown":
                row["quality"] = "unknown"
            elif state.state != "unavailable":
                try:
                    row["value"] = normalized_number(
                        state.state, state.attributes.get("unit_of_measurement"),
                        Field("sensor", key, unit))
                    row["quality"] = "unverified"
                except (ValueError, TypeError, OverflowError):
                    row["quality"] = "invalid"
        yield row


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
    for row in custom_rows(hass, binding, location=location):
        if len(result) >= MAX_SENSORS:
            break
        size += len(json.dumps(row, ensure_ascii=True).encode("ascii")) + 2
        if size > MAX_CATALOG_BYTES:
            break
        result.append(row)
    return result
