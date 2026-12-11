"""Synthetic public HA entity contract of rak_car rc.6; disposable CI only."""
from datetime import datetime, timezone
from homeassistant.helpers import device_registry as dr, entity_registry as er

async def async_setup_entry(hass, entry):
    registry, entities = dr.async_get(hass), er.async_get(hass)
    for value in ("synthetic-a", "synthetic-b", "rak-only"):
        device = registry.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={("rak_car", value)}, name=value)
        for domain, suffix, raw, unit in (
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
        ):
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
    await hass.config_entries.async_forward_entry_setups(entry, ["button"])
    return True

async def async_unload_entry(hass, entry):
    return await hass.config_entries.async_unload_platforms(entry, ["button"])
