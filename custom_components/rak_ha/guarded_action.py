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

SERVICE = "execute_scenario"


def register_guarded_action(hass):
    async def execute(call):
        try:
            canonical_uuid(call.data["scenario_id"])
        except (ValueError, TypeError):
            raise HomeAssistantError("RAK HA scenario unavailable") from None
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
