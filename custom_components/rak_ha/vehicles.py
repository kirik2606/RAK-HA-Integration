"""Read-only discovery and immutable binding of supported HA devices."""
from dataclasses import dataclass

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr

from .const import CONF_DEVICE_ID, CONF_SOURCE_ENTRY, CONF_SOURCE_ID, SOURCE_DOMAIN


@dataclass(frozen=True, slots=True)
class Binding:
    device_id: str
    source_entry: str
    source_id: str

    @property
    def unique_id(self) -> str:
        # Length-prefixed first component avoids ambiguous composite IDs.
        return f"{len(self.source_entry)}:{self.source_entry}:{self.source_id}"

    def as_data(self) -> dict[str, str]:
        return {
            CONF_DEVICE_ID: self.device_id,
            CONF_SOURCE_ENTRY: self.source_entry,
            CONF_SOURCE_ID: self.source_id,
        }


def discover(hass: HomeAssistant) -> dict[str, tuple[Binding, str]]:
    """Only unambiguous devices of a loaded supported source are candidates."""
    registry = dr.async_get(hass)
    entries = {
        entry.entry_id: entry
        for entry in hass.config_entries.async_entries(SOURCE_DOMAIN)
        if entry.state is ConfigEntryState.LOADED
    }
    result = {}
    seen = set()
    for entry_id in entries:
        for device in dr.async_entries_for_config_entry(registry, entry_id):
            if device.id in seen:
                continue
            seen.add(device.id)
            if device.disabled_by is not None:
                continue
            # Include unloaded source entries when testing ambiguity.
            source_entries = [
                candidate
                for candidate in device.config_entries
                if (entry := hass.config_entries.async_get_entry(candidate))
                and entry.domain == SOURCE_DOMAIN
            ]
            identifiers = [
                value for domain, value in device.identifiers
                if domain == SOURCE_DOMAIN and value
            ]
            if len(source_entries) != 1 or len(identifiers) != 1:
                continue
            if source_entries[0] != entry_id:
                continue
            binding = Binding(device.id, entry_id, identifiers[0])
            # Show the user's own device name only in the authenticated HA UI.
            label = device.name_by_user or device.name or device.id
            result[device.id] = (binding, label)
    return result


def binding_available(hass: HomeAssistant, data) -> bool:
    """Never reassign a missing or changed binding to another device."""
    candidate = discover(hass).get(data.get(CONF_DEVICE_ID))
    if candidate is None:
        return False
    return candidate[0].as_data() == {
        CONF_DEVICE_ID: data.get(CONF_DEVICE_ID),
        CONF_SOURCE_ENTRY: data.get(CONF_SOURCE_ENTRY),
        CONF_SOURCE_ID: data.get(CONF_SOURCE_ID),
    }
