"""Redacted capability status; no addresses, identifiers or credentials."""
from .vehicles import binding_available


async def async_get_config_entry_diagnostics(hass, config_entry):
    return {
        "stage": "foundation",
        "binding_available": binding_available(hass, config_entry.data),
        "pairing_available": False,
        "api_available": False,
        "commands_available": False,
        "scenarios_available": False,
    }
