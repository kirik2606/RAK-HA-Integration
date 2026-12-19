"""Synthetic public HA entity contract of rak_car rc.6; disposable CI only."""
from asyncio import Lock
from datetime import datetime, timezone
from types import SimpleNamespace
from homeassistant.helpers import device_registry as dr, entity_registry as er
from . import optional_telemetry, const

async def async_setup_entry(hass, entry):
    registry, entities = dr.async_get(hass), er.async_get(hass)
    for value in ("synthetic-a", "synthetic-b", "rak-only"):
        device = registry.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={("rak_car", value)}, name=value)
        readings = (
            ("sensor", "speed", "0", "km/h"),
            ("sensor", "rpm", "0", "RPM"),
            ("sensor", "battery_voltage", "13.1", "V"),
            ("sensor", "temperature", "20", "°C"),
            ("sensor", "latitude", "51", "°"),
            ("sensor", "longitude", "4", "°"),
            ("binary_sensor", "connection", "on", None),
            ("binary_sensor", "guard", "on", None),
            ("binary_sensor", "central_lock", "off", None),
            ("binary_sensor", "ignition", "off", None),
            ("binary_sensor", "engine_running", "off", None),
            ("sensor", "future_metric", "42", None),
            ("sensor", "heater_state", "Off", None),
            ("sensor", "gps_satellites", "6", None),
            ("sensor", "battery_percent_new", "83", "%"),
            ("sensor", "sim2_balance", "-12.5", None),
            ("sensor", "private_token", "synthetic-never-export", None),
        )
        if value == "synthetic-a":
            readings += (("sensor", "foreign_metric", "17", None),)
        elif value == "synthetic-b":
            readings += (("sensor", "remote_start_remaining_minutes", "18", "min"),)
        elif value == "rak-only":
            readings += (
                ("binary_sensor", "remote_start", "off", None),
                ("binary_sensor", "program_neutral", "off", None),
                ("sensor", "remote_start_remaining_seconds", "0", "s"),
                ("sensor", "remote_start_readiness", "blocked", None),
                ("sensor", "remote_start_reason", "program_neutral_required", None),
            )
        for domain, suffix, raw, unit in readings:
            entity = entities.async_get_or_create(
                domain, "rak_car", f"rak_car_{value}_{suffix}",
                config_entry=entry, device_id=device.id,
                suggested_object_id=f"rak_car_{value.replace('-', '_')}_{suffix}")
            attrs = {"quality": "unverified", "last_known": False,
                     "field_observed_at": datetime.now(timezone.utc).isoformat(),
                     "vehicle_measured_at": None}
            if unit is not None:
                attrs["unit_of_measurement"] = unit
            hass.states.async_set(entity.entity_id, raw, attrs)
        # RAK Car 1.1.0 uses an entry-scoped unique ID and local HA timestamp,
        # without cloud observation metadata for numeric template sensors.
        for sensor_id, definition in entry.options.get("custom_sensors", {}).items():
            if definition["device_id"] != value:
                continue
            entity = entities.async_get_or_create(
                "sensor", "rak_car", f"rak_car_custom_{entry.entry_id}_{sensor_id}",
                config_entry=entry, device_id=device.id,
                suggested_object_id=f"rak_custom_{sensor_id}")
            hass.states.async_set(entity.entity_id, "25" if sensor_id == "a" * 32 else "99",
                                  {"unit_of_measurement": "L"})
    # Synthetic read-only readiness adapter; no provider credentials or network.
    def additional_ready(source, command):
        if source != "rak-only":
            return False
        if command == "TrunkOpen":
            return True
        rpm = hass.states.get("sensor.rak_car_rak_only_rpm")
        return command == "AutolaunchExtend" and rpm is not None and rpm.state == "850"
    extension_lock = Lock()

    async def send_gateway_extension(source, authorize):
        async with extension_lock:
            if not additional_ready(source, "AutolaunchExtend") or authorize() is not True:
                return False
            counts = hass.data.setdefault("rak_ha_foundation_lab.presses", {})
            key = source + ":gateway_extension"
            counts[key] = counts.get(key, 0) + 1
            return True

    def vehicle_refresh_supported(source):
        return source == "rak-only"

    async def request_vehicle_refresh(source, authorize):
        if not vehicle_refresh_supported(source) or authorize() is not True:
            return "unavailable"
        counts = hass.data.setdefault("rak_ha_foundation_lab.presses", {})
        key = source + ":telemetry_refresh"
        counts[key] = counts.get(key, 0) + 1
        return "accepted"

    hass.data.setdefault("rak_car", {})[entry.entry_id] = SimpleNamespace(
        vehicle_refresh_supported=vehicle_refresh_supported,
        async_request_vehicle_refresh=request_vehicle_refresh,
        client=SimpleNamespace(provider="fixture", additional_command_ready=additional_ready,
                               send_gateway_extension=send_gateway_extension),
        catalog=[{"device_id": value} for value in ("synthetic-a", "synthetic-b", "rak-only")])
    await hass.config_entries.async_forward_entry_setups(entry, ["button"])
    return True

async def async_unload_entry(hass, entry):
    result = await hass.config_entries.async_unload_platforms(entry, ["button"])
    if result:
        hass.data.get("rak_car", {}).pop(entry.entry_id, None)
    return result
