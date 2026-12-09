"""Development foundation: persistent security state, no external API."""
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryError

from .const import DOMAIN
from .security_store import MARKER, SecurityStore, SecurityStorageError

SECURITY_RUNTIME = "rak_ha.security_runtime"


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    runtime = hass.data.get(SECURITY_RUNTIME)
    if runtime is None:
        runtime = hass.data[SECURITY_RUNTIME] = SecurityStore(hass)
    try:
        server_id = await runtime.async_initialize()
    except SecurityStorageError:
        raise ConfigEntryError("RAK HA security storage requires recovery") from None
    if MARKER not in entry.data:
        hass.config_entries.async_update_entry(entry, data={**entry.data, MARKER: server_id})
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = True
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    entries = hass.data.get(DOMAIN)
    if entries is not None:
        entries.pop(entry.entry_id, None)
        if not entries:
            hass.data.pop(DOMAIN, None)
            hass.data.pop(SECURITY_RUNTIME, None)
    return True
