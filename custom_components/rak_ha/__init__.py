"""Development foundation: persistent security state, no external API."""
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryError

from .const import DOMAIN
from .pairing import Pairing
from .execution import ExecutionLedger, ExecutionError, MARKER as EXECUTION_MARKER
from .vehicles import binding_available
from .security_store import MARKER, SecurityStore, SecurityStorageError

SECURITY_RUNTIME = "rak_ha.security_runtime"
PAIRING_RUNTIME = "rak_ha.pairing_runtime"
EXECUTION_RUNTIME = "rak_ha.execution_runtime"


def active_binding(hass, entry_id):
    entry = hass.config_entries.async_get_entry(entry_id)
    return bool(entry and entry.domain == DOMAIN
                and entry.state is ConfigEntryState.LOADED
                and entry_id in hass.data.get(DOMAIN, {})
                and binding_available(hass, entry.data))


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    runtime = hass.data.get(SECURITY_RUNTIME)
    if runtime is None:
        runtime = hass.data[SECURITY_RUNTIME] = SecurityStore(hass)
    try:
        server_id = await runtime.async_initialize()
    except SecurityStorageError:
        raise ConfigEntryError("RAK HA security storage requires recovery") from None
    ledger = hass.data.get(EXECUTION_RUNTIME)
    if ledger is None:
        ledger = hass.data[EXECUTION_RUNTIME] = ExecutionLedger(hass)
    try:
        await ledger.async_initialize(server_id)
    except ExecutionError:
        raise ConfigEntryError("RAK HA execution ledger requires recovery") from None
    if MARKER not in entry.data or EXECUTION_MARKER not in entry.data:
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, MARKER: server_id, EXECUTION_MARKER: server_id})
    if PAIRING_RUNTIME not in hass.data:
        hass.data[PAIRING_RUNTIME] = Pairing(runtime, lambda entry_id: active_binding(hass, entry_id))
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = True
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    entries = hass.data.get(DOMAIN)
    if entries is not None:
        entries.pop(entry.entry_id, None)
        pairing = hass.data.get(PAIRING_RUNTIME)
        if pairing is not None:
            await pairing.cancel_entry(entry.entry_id)
        if not entries:
            hass.data.pop(DOMAIN, None)
            hass.data.pop(PAIRING_RUNTIME, None)
            hass.data.pop(SECURITY_RUNTIME, None)
            hass.data.pop(EXECUTION_RUNTIME, None)
    return True
