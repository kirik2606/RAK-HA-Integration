"""Single native HA action boundary; Home Assistant owns all scheduling.

The loaded automation, not a second stored definition, is the source of
truth. An administrative grant is necessary but never substitutes for
vehicle evidence. Direct calls and forced automation triggers cannot
currently establish trustworthy trigger and vehicle evidence.
"""
import probatio

from homeassistant.components.automation.const import DATA_COMPONENT
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.service import async_register_admin_service

from .const import DOMAIN, CONF_AUTONOMOUS_ALLOWED
from .security_store import canonical_uuid
from .commands import automatic_motion_reason
from .native_scenarios import native_id, native_entity, logical_spec
from .scenarios import InvalidScenario
from .telemetry import Telemetry, TelemetryUnavailable

SERVICE = "execute_scenario"


def native_definition(hass, identifier):
    """Read the actual loaded HA automation; no separate YAML or scheduler."""
    key = native_id(identifier)
    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id("automation", "automation", key)
    if entity_id is None:
        return None
    row = registry.async_get(entity_id)
    state = hass.states.get(entity_id)
    component = hass.data.get(DATA_COMPONENT)
    entity = component.get_entity(entity_id) if component is not None else None
    if (row is None or row.platform != "automation" or row.unique_id != key
            or row.disabled_by is not None or state is None
            or state.state != "on" or state.attributes.get("id") != key
            or entity is None or entity.unique_id != key):
        return None
    config = entity.raw_config
    return config if type(config) is dict else None


def register_guarded_action(hass):
    async def execute(call):
        try:
            identifier = canonical_uuid(call.data["scenario_id"])
        except (ValueError, TypeError):
            raise HomeAssistantError("RAK HA scenario unavailable") from None
        from . import SCENARIO_RUNTIME, active_binding
        ownership = hass.data.get(SCENARIO_RUNTIME)
        if ownership is None or not ownership.ready:
            raise HomeAssistantError("RAK HA scenario unavailable")
        config = native_definition(hass, identifier)
        for entry in hass.config_entries.async_entries(DOMAIN):
            if not active_binding(hass, entry.entry_id):
                continue
            binding = {**entry.data, "entry_id": entry.entry_id}
            if not ownership.owns(identifier, binding, config):
                continue
            if entry.options.get(CONF_AUTONOMOUS_ALLOWED) is not True:
                raise HomeAssistantError("RAK HA execution blocked: autonomous permission not granted")
            try:
                spec = logical_spec(config, identifier, lambda field: native_entity(hass, binding, field))
            except InvalidScenario:
                raise HomeAssistantError("RAK HA execution blocked: unsupported native configuration") from None
            if spec["action"] != call.data["operation"]:
                raise HomeAssistantError("RAK HA execution blocked: operation mismatch")
            try:
                snapshot = Telemetry(hass).snapshot(entry.entry_id)
            except TelemetryUnavailable:
                raise HomeAssistantError("RAK HA execution blocked: motion unknown") from None
            reason = automatic_motion_reason(snapshot)
            if reason is not None:
                raise HomeAssistantError("RAK HA execution blocked: " + reason)
            # Do not infer a real native trigger or safe remote-start context
            # from an arbitrary service call. No command until established.
            raise HomeAssistantError("RAK HA execution blocked: source and trigger evidence not verified")
        raise HomeAssistantError("RAK HA scenario unavailable")

    async_register_admin_service(
        hass, DOMAIN, SERVICE, execute,
        schema=probatio.Schema({
            probatio.Required("scenario_id"): str,
            probatio.Required("operation"): probatio.In(("start", "stop")),
        }, extra=probatio.PREVENT_EXTRA),
    )
