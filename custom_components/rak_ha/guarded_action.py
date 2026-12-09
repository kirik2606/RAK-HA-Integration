"""Native action boundary: fail closed until trigger and vehicle evidence are proven.

This service is a real HA action, but it never sends a vehicle command in
the current development build. Direct calls and automation.trigger cannot
turn missing evidence into permission or create fabricated journal results.
"""
import probatio

from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.service import async_register_admin_service

from .const import DOMAIN
from .security_store import canonical_uuid
from .commands import automatic_motion_reason
from .telemetry import Telemetry, TelemetryUnavailable

SERVICE = "execute_scenario"


def register_guarded_action(hass):
    async def execute(call):
        try:
            canonical_uuid(call.data["scenario_id"])
        except (ValueError, TypeError):
            raise HomeAssistantError("RAK HA scenario unavailable") from None
        from . import SCENARIO_RUNTIME, active_binding
        ownership = hass.data.get(SCENARIO_RUNTIME)
        if ownership is not None and ownership.ready:
            for entry in hass.config_entries.async_entries(DOMAIN):
                if not active_binding(hass, entry.entry_id):
                    continue
                binding = {**entry.data, "entry_id": entry.entry_id}
                if call.data["scenario_id"] not in ownership.identifiers(binding):
                    continue
                try:
                    snapshot = Telemetry(hass).snapshot(entry.entry_id)
                except TelemetryUnavailable:
                    raise HomeAssistantError("RAK HA execution blocked: motion unknown") from None
                reason = automatic_motion_reason(snapshot)
                if reason is not None:
                    raise HomeAssistantError("RAK HA execution blocked: " + reason)
                break
        # A service call context, UUID or user-provided action is not proof
        # of the trigger, enabled config or trustworthy vehicle telemetry.
        raise HomeAssistantError("RAK HA execution blocked: source and trigger evidence not verified")

    async_register_admin_service(
        hass, DOMAIN, SERVICE, execute,
        schema=probatio.Schema({
            probatio.Required("scenario_id"): str,
            probatio.Required("operation"): probatio.In(("start", "stop")),
        }, extra=probatio.PREVENT_EXTRA),
    )
