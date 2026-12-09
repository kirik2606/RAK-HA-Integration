"""Synthetic registry source for disposable HA only; never install on real HA."""
from homeassistant.helpers import device_registry as dr

async def async_setup_entry(hass, entry):
    registry = dr.async_get(hass)
    for value in ("synthetic-a", "synthetic-b"):
        registry.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={("prizrak", value)},
            name=value,
        )
    return True

async def async_unload_entry(hass, entry):
    return True
