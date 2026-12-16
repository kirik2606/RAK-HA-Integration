"""Redacted current capability status; no addresses, identifiers or credentials."""
from . import GATEWAY_RUNTIME, PAIRING_RUNTIME, SECURITY_RUNTIME, active_binding
from .native_management import autonomous_ready
from .const import source_domain
from .source_commands import closed_session_device, explicit_command_target, COMMAND_FIELDS
from .telemetry import resolve_entity
from . import EXECUTION_RUNTIME


async def async_get_config_entry_diagnostics(hass, config_entry):
    bound = active_binding(hass, config_entry.entry_id)
    runtime = hass.data.get(SECURITY_RUNTIME)
    ready = bool(bound and runtime is not None and runtime.ready
                 and hass.data.get(GATEWAY_RUNTIME) is not None)
    gateway = hass.data.get(GATEWAY_RUNTIME)
    source = config_entry.data
    manual = {}
    for action, field in COMMAND_FIELDS.items():
        entity = resolve_entity(hass, source, field) if bound else None
        state = hass.states.get(entity) if entity else None
        manual[action] = {"entity_present": state is not None,
                          "ordinary_button_available": bool(state is not None and state.state not in {"unknown", "unavailable"}),
                          "source_manual_adapter_available": bool(bound and explicit_command_target(hass, source, action) is not None)}
    ledger = hass.data.get(EXECUTION_RUNTIME)
    return {
        "source_domain": source_domain(source),
        "source_closed_session": bool(bound and closed_session_device(hass, source) is not None),
        "manual_ledger_ready": bool(ledger is not None and ledger.ready),
        "source_command_checks": manual,
        "stage": "api_v2",
        "local_https_port": gateway.listener.port if gateway else None,
        "local_https_available": bool(gateway and gateway.listener.origin()),
        "local_https_failure": gateway.listener.failure if gateway else "not_started",
        "binding_available": bound,
        "pairing_available": bool(ready and hass.data.get(PAIRING_RUNTIME) is not None),
        "api_available": ready,
        # Entry diagnostics have no authenticated phone context, so cannot
        # assert any phone's manual command permission.
        "commands_available": False,
        "scenarios_available": bool(ready and autonomous_ready(hass, config_entry.entry_id)),
    }
