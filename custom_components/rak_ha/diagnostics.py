"""Redacted current capability status; no addresses, identifiers or credentials."""
from . import GATEWAY_RUNTIME, PAIRING_RUNTIME, SECURITY_RUNTIME, active_binding


async def async_get_config_entry_diagnostics(hass, config_entry):
    bound = active_binding(hass, config_entry.entry_id)
    runtime = hass.data.get(SECURITY_RUNTIME)
    ready = bool(bound and runtime is not None and runtime.ready
                 and hass.data.get(GATEWAY_RUNTIME) is not None)
    return {
        "stage": "development_read_api",
        "binding_available": bound,
        "pairing_available": bool(ready and hass.data.get(PAIRING_RUNTIME) is not None),
        "api_available": ready,
        "commands_available": False,
        "scenarios_available": False,
    }
