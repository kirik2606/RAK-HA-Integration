"""Read-only resolution of the four supported source commands.

No HA service is called here. A matched registry entity and an HA state are
not proof that the vehicle can safely execute the requested command.
"""
from . import active_binding
from .telemetry import Field, TelemetryUnavailable, resolve_entity

COMMAND_FIELDS = {
    "guard_on": Field("button", "guard_on"),
    "guard_off": Field("button", "guard_off"),
    "start": Field("button", "autolaunch_on"),
    "stop": Field("button", "autolaunch_off"),
}


def resolve_command(hass, entry_id, action):
    if not isinstance(action, str) or action not in COMMAND_FIELDS:
        raise ValueError("Unsupported command")
    if not active_binding(hass, entry_id):
        raise TelemetryUnavailable
    entry = hass.config_entries.async_get_entry(entry_id)
    return resolve_entity(hass, entry.data, COMMAND_FIELDS[action])


class CommandInspection:
    def __init__(self, hass):
        self.hass = hass

    def check(self, session, action):
        if not isinstance(action, str) or action not in COMMAND_FIELDS:
            raise ValueError("Unsupported command")
        permission = "command." + action
        entry_id = session.authorized_entry(permission)
        entity_id = resolve_command(self.hass, entry_id, action)
        state = self.hass.states.get(entity_id) if entity_id else None
        if state is None or state.state == "unavailable":
            reason = "command_entity_unavailable"
        else:
            # Unknown is a normal last-pressed value for a button. It is
            # never used as evidence of connectivity or vehicle safety.
            reason = "source_evidence_unverified"
        session.authorized_entry(permission)
        # Keep the actual service and entity ID entirely inside HA.
        return {"action": action, "available": False,
                "reason": reason, "execution_available": False}
