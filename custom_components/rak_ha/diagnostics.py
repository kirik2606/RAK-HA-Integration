"""Redacted current capability status; no addresses, identifiers or credentials."""
from . import GATEWAY_RUNTIME, PAIRING_RUNTIME, SECURITY_RUNTIME, active_binding
from .native_management import autonomous_ready


async def async_get_config_entry_diagnostics(hass, config_entry):
    bound = active_binding(hass, config_entry.entry_id)
    runtime = hass.data.get(SECURITY_RUNTIME)
    ready = bool(bound and runtime is not None and runtime.ready
                 and hass.data.get(GATEWAY_RUNTIME) is not None)
    return {
        "stage": "api_v1",
        "binding_available": bound,
        "pairing_available": bool(ready and hass.data.get(PAIRING_RUNTIME) is not None),
        "api_available": ready,
        # Entry diagnostics have no authenticated phone context, so cannot
        # assert any phone's manual command permission.
        "commands_available": False,
        "scenarios_available": bool(ready and autonomous_ready(hass, config_entry.entry_id)),
    }
