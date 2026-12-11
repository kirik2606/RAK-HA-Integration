"""Read-only discovery and immutable binding of supported HA devices."""
from dataclasses import dataclass

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr

from .const import (CONF_DEVICE_ID, CONF_SOURCE_ENTRY, CONF_SOURCE_ID,
                    CONF_SOURCE_DOMAIN, SOURCE_DOMAIN, SOURCE_DOMAINS,
                    SOURCE_LABELS, DOMAIN, source_domain)


@dataclass(frozen=True, slots=True)
class Binding:
    device_id: str
    source_entry: str
    source_id: str
    domain: str = SOURCE_DOMAIN

    @property
    def unique_id(self) -> str:
        # Keep the existing identity; HA entry IDs are globally unique.
        return f"{len(self.source_entry)}:{self.source_entry}:{self.source_id}"

    def as_data(self) -> dict[str, str]:
        data = {
            CONF_DEVICE_ID: self.device_id,
            CONF_SOURCE_ENTRY: self.source_entry,
            CONF_SOURCE_ID: self.source_id,
        }
        # Preserve the exact persisted shape for existing legacy bindings.
        if self.domain != SOURCE_DOMAIN:
            data[CONF_SOURCE_DOMAIN] = self.domain
        return data


def discover(hass: HomeAssistant) -> dict[str, tuple[Binding, str]]:
    """Only unambiguous devices of a loaded supported source are candidates."""
    registry = dr.async_get(hass)
    result = {}
    seen = set()
    for domain in SOURCE_DOMAINS:
        for entry in hass.config_entries.async_entries(domain):
            if entry.state is not ConfigEntryState.LOADED or entry.domain != domain:
                continue
            entry_id = entry.entry_id
            for device in dr.async_entries_for_config_entry(registry, entry_id):
                if device.id in seen or device.disabled_by is not None:
                    continue
                if device.is_composite_device or device.config_entry_id != entry_id:
                    continue
                identifiers = [
                    (source, value) for source, value in device.identifiers
                    if source in SOURCE_DOMAINS and isinstance(value, str) and value
                ]
                if len(identifiers) != 1 or identifiers[0][0] != domain:
                    continue
                binding = Binding(device.id, entry_id, identifiers[0][1], domain)
                label = device.name_by_user or device.name or device.id
                result[device.id] = (binding, f"{label} · {SOURCE_LABELS[domain]}")
                seen.add(device.id)
    return result


def source_conflict(hass, data, *, entry_id=None):
    """One gateway per cloud vehicle ID, including restored/disabled entries.

    Multiple loaded upstreams may be visible for explicit selection, but an
    existing gateway reserves the vehicle until removed. Exclude only the
    exact current gateway at runtime. Never select or transfer another one.
    """
    source_id = data.get(CONF_SOURCE_ID)
    if not isinstance(source_id, str) or not source_id:
        return True
    return any(entry.entry_id != entry_id and entry.data.get(CONF_SOURCE_ID) == source_id
               for entry in hass.config_entries.async_entries(DOMAIN))


def binding_available(hass: HomeAssistant, data) -> bool:
    """Never reassign a missing or changed binding to another device."""
    candidate = discover(hass).get(data.get(CONF_DEVICE_ID))
    if candidate is None:
        return False
    binding = candidate[0]
    return (binding.domain == source_domain(data)
            and binding.device_id == data.get(CONF_DEVICE_ID)
            and binding.source_entry == data.get(CONF_SOURCE_ENTRY)
            and binding.source_id == data.get(CONF_SOURCE_ID))
