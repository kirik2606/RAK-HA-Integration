"""Read-only discovery and immutable binding of supported HA devices."""
from dataclasses import dataclass

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr

from .const import (CONF_DEVICE_ID, CONF_SOURCE_ENTRY, CONF_SOURCE_ID,
                    CONF_SOURCE_DOMAIN, SOURCE_DOMAIN, SOURCE_DOMAINS)


def source_domain(data):
    """Existing entries without a domain are bound only to the legacy source."""
    value = data.get(CONF_SOURCE_DOMAIN, SOURCE_DOMAIN)
    return value if isinstance(value, str) and value in SOURCE_DOMAINS else None


@dataclass(frozen=True, slots=True)
class Binding:
    device_id: str
    source_entry: str
    source_id: str
    source_domain: str = SOURCE_DOMAIN

    @property
    def unique_id(self) -> str:
        # Keep existing unique IDs byte-for-byte; config entry IDs distinguish sources.
        return f"{len(self.source_entry)}:{self.source_entry}:{self.source_id}"

    def as_data(self) -> dict[str, str]:
        result = {
            CONF_DEVICE_ID: self.device_id,
            CONF_SOURCE_ENTRY: self.source_entry,
            CONF_SOURCE_ID: self.source_id,
        }
        if self.source_domain != SOURCE_DOMAIN:
            result[CONF_SOURCE_DOMAIN] = self.source_domain
        return result


def discover(hass: HomeAssistant) -> dict[str, tuple[Binding, str]]:
    """Only loaded allowlisted domains and unambiguous exact registry identities."""
    registry = dr.async_get(hass)
    entries = {
        entry.entry_id: entry
        for domain in sorted(SOURCE_DOMAINS)
        for entry in hass.config_entries.async_entries(domain)
        if entry.state is ConfigEntryState.LOADED and entry.domain == domain
    }
    result = {}
    seen = set()
    for entry_id, entry in entries.items():
        for device in dr.async_entries_for_config_entry(registry, entry_id):
            if device.id in seen:
                continue
            seen.add(device.id)
            if device.disabled_by is not None:
                continue
            if device.is_composite_device or device.config_entry_id != entry_id:
                continue
            identifiers = [
                (domain, value) for domain, value in device.identifiers
                if domain in SOURCE_DOMAINS and value
            ]
            if len(identifiers) != 1 or identifiers[0][0] != entry.domain:
                continue
            binding = Binding(device.id, entry_id, identifiers[0][1], entry.domain)
            label = device.name_by_user or device.name or device.id
            if entry.domain != SOURCE_DOMAIN:
                label += " (RAK Car)"
            result[device.id] = (binding, label)
    # Both providers speak to the same underlying source; never authorize
    # either when both loaded entries claim the same vehicle identifier.
    domains_by_id = {}
    for binding, _ in result.values():
        domains_by_id.setdefault(binding.source_id, set()).add(binding.source_domain)
    return {key: pair for key, pair in result.items()
            if len(domains_by_id[pair[0].source_id]) == 1}


def binding_available(hass: HomeAssistant, data) -> bool:
    """Never reassign a missing or changed binding to another device."""
    candidate = discover(hass).get(data.get(CONF_DEVICE_ID))
    if candidate is None:
        return False
    binding = candidate[0]
    return (binding.source_domain == source_domain(data)
            and binding.device_id == data.get(CONF_DEVICE_ID)
            and binding.source_entry == data.get(CONF_SOURCE_ENTRY)
            and binding.source_id == data.get(CONF_SOURCE_ID))
