"""One guarded action called by native HA automations; no scheduler."""
import asyncio
from copy import deepcopy
from math import isfinite
import json

import probatio

from homeassistant.components.automation.const import DATA_COMPONENT
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.service import async_register_admin_service
from homeassistant.helpers.trace import trace_get

from .const import (DOMAIN, CONF_AUTONOMOUS_ALLOWED, CONF_SOURCE_ID,
                    PRIMARY_SOURCE_DOMAIN, source_domain)
from .security_store import canonical_uuid
from .commands import automatic_source_reason
from .execution import ExecutionError, LimitDenied, vehicle_scope
from .source_commands import resolve_command, command_session_independent
from .native_scenarios import native_id, native_entity, native_unit_matches, logical_spec
from .scenarios import InvalidScenario, SCENARIO_ACTIONS, LEGACY_ACTIONS
from .telemetry import Telemetry, TelemetryUnavailable, source_observation_usable
from .scenarios import conditions_met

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
    # HA's YAML loader attaches source-location metadata to nested
    # list/dict/string subclasses. The closed wire-model validator expects
    # plain JSON values, as returned by the native configuration HTTP API.
    # Convert only a bounded JSON-shaped native definition; never use the
    # phone's configuration, evaluate templates, or relax action ownership.
    if entity.raw_blueprint_inputs is not None:
        return None
    config = plain_native_config(entity.raw_config)
    return (entity_id, config) if config is not None else None


def plain_native_config(config):
    if not isinstance(config, dict):
        return None
    try:
        # Refuse non-string mapping keys, ambiguous/non-JSON scalar types,
        # and nonfinite numbers rather than letting JSON coerce them.
        def check(value, depth=0):
            if depth > 16:
                raise ValueError
            if isinstance(value, dict):
                if any(not isinstance(key, str) for key in value):
                    raise ValueError
                for item in value.values():
                    check(item, depth + 1)
            elif isinstance(value, list):
                for item in value:
                    check(item, depth + 1)
            elif value is not None and not isinstance(value, (str, bool, int, float)):
                raise ValueError
        check(config)
        encoded = json.dumps(config, allow_nan=False)
        if len(encoded.encode("utf-8")) > 65536:
            return None
        return json.loads(encoded)
    except (ValueError, TypeError, RecursionError, OverflowError):
        return None


def native_trigger_matches(trace, entity_id, spec, resolver, *, rak_car=False):
    """Only HA's active trigger trace, never a caller-provided trigger flag.

    HA handles time, conditions and dwell. A forced automation.trigger has
    platform=None, and an unavailable/unknown state is not a transition.
    """
    try:
        if not isinstance(trace, dict):
            return False
        elements = trace.get("trigger/0", [])
        if len(elements) != 1:
            return False
        variables = elements[0].as_dict()["changed_variables"]
        trigger = variables["trigger"]
        if variables["this"]["entity_id"] != entity_id:
            return False
        rule = spec["trigger"]
        kind = rule["type"]
        platform = trigger["platform"]
        if kind in ("time", "interval"):
            return platform == "time"
        if trigger.get("entity_id") != resolver(rule["field"]):
            return False
        old, new = trigger["from_state"], trigger["to_state"]
        if old is None or new is None or old.entity_id != new.entity_id or old.entity_id != trigger["entity_id"]:
            return False
        if rak_car and not all(source_observation_usable(state, at=new.last_updated)
                               for state in (old, new)):
            return False
        if kind == "transition":
            return (platform == "state" and old.state == ("on" if rule["from"] else "off")
                    and new.state == ("on" if rule["to"] else "off"))
        if kind == "threshold" and platform == "numeric_state":
            if not all(native_unit_matches(state, rule["field"]) for state in (old, new)):
                return False
            before, after = float(old.state), float(new.state)
            if not isfinite(before) or not isfinite(after):
                return False
            bound = rule["value"]
            return before <= bound < after if rule["direction"] == "above" else before >= bound > after
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError, InvalidScenario):
        pass
    return False


async def run_native_start(hass, ledger, scope, identifier, spec, check):
    """One HA service call, durable reservation, shared manual/auto exclusion.

    check() returns (reason, entity_id) after validating the live binding,
    native configuration, independent permission and movement.
    """
    busy = hass.data.setdefault("rak_ha.manual_command_busy", set())
    if scope in busy:
        raise HomeAssistantError("RAK HA execution blocked: busy")
    busy.add(scope)
    try:
        reason, target = check()
        if reason is not None:
            await ledger.async_record_blocked(scope, spec["action"], "automatic", scenario_id=identifier)
            raise HomeAssistantError("RAK HA execution blocked: " + reason)
        action = spec["action"]
        if action not in SCENARIO_ACTIONS:
            raise HomeAssistantError("RAK HA execution blocked: unsupported automatic operation")
        trigger = spec["trigger"] if spec["trigger"]["type"] == "interval" else None
        try:
            if action == "start":
                attempt = await ledger.async_reserve_auto_start(scope, scenario_id=identifier, trigger=trigger)
            elif action == "stop":
                attempt = await ledger.async_reserve_auto_stop(scope, scenario_id=identifier, trigger=trigger)
            else:
                attempt = await ledger.async_reserve_auto_other(
                    scope, scenario_id=identifier, action=action, trigger=trigger)
        except LimitDenied:
            await ledger.async_record_blocked(scope, action, "automatic", scenario_id=identifier)
            raise HomeAssistantError("RAK HA execution blocked: " + action + " limit") from None
        reason, current_target = check()
        if reason is not None or current_target != target:
            await ledger.async_finish(scope, attempt, "blocked")
            raise HomeAssistantError("RAK HA execution blocked: changed state")
        try:
            async with asyncio.timeout(10):
                if action == "notify":
                    # Fixed service and scenario-specific ID. Repeated events
                    # update the same notification, not arbitrary HA targets.
                    await hass.services.async_call("persistent_notification", "create",
                        {**spec["action_params"], "notification_id": "rak_ha_" + identifier},
                        blocking=True)
                else:
                    await hass.services.async_call("button", "press", {"entity_id": target}, blocking=True)
        except Exception:
            # Unknown was persisted before transmission. Never repeat.
            raise HomeAssistantError("RAK HA command outcome unknown") from None
        await ledger.async_finish(scope, attempt, "sent")
    except ExecutionError:
        raise HomeAssistantError("RAK HA execution ledger unavailable") from None
    finally:
        busy.discard(scope)


def register_guarded_action(hass):
    async def execute(call):
        try:
            identifier = canonical_uuid(call.data["scenario_id"])
        except (ValueError, TypeError):
            raise HomeAssistantError("RAK HA scenario unavailable") from None
        from . import SCENARIO_RUNTIME, EXECUTION_RUNTIME, active_binding, binding_generation
        ownership = hass.data.get(SCENARIO_RUNTIME)
        ledger = hass.data.get(EXECUTION_RUNTIME)
        if ownership is None or not ownership.ready or ledger is None or not ledger.ready:
            raise HomeAssistantError("RAK HA scenario unavailable")
        loaded = native_definition(hass, identifier)
        if loaded is None:
            raise HomeAssistantError("RAK HA scenario unavailable")
        entity_id, config = loaded
        for entry in hass.config_entries.async_entries(DOMAIN):
            if not active_binding(hass, entry.entry_id):
                continue
            binding = {**entry.data, "entry_id": entry.entry_id}
            if not ownership.owns(identifier, binding, config):
                continue
            if entry.options.get(CONF_AUTONOMOUS_ALLOWED) is not True:
                raise HomeAssistantError("RAK HA execution blocked: autonomous permission not granted")
            resolver = lambda field: native_entity(hass, binding, field)
            try:
                spec = logical_spec(config, identifier, resolver)
            except InvalidScenario:
                raise HomeAssistantError("RAK HA execution blocked: unsupported native configuration") from None
            if (spec["action"] != call.data["operation"]
                    or spec.get("action_params") != call.data.get("action_params")):
                raise HomeAssistantError("RAK HA execution blocked: operation mismatch")
            rak_car = source_domain(binding) == PRIMARY_SOURCE_DOMAIN
            if not native_trigger_matches(trace_get(clear=False), entity_id, spec, resolver,
                                          rak_car=rak_car):
                raise HomeAssistantError("RAK HA execution blocked: native trigger required")
            generation = binding_generation(hass, entry.entry_id)
            expected_config = deepcopy(config)
            scope = vehicle_scope(entry.data[CONF_SOURCE_ID])

            def check():
                current = hass.config_entries.async_get_entry(entry.entry_id)
                if (current is None or generation is None or binding_generation(hass, entry.entry_id) is not generation
                        or current.options.get(CONF_AUTONOMOUS_ALLOWED) is not True
                        or hass.data.get(SCENARIO_RUNTIME) is not ownership
                        or hass.data.get(EXECUTION_RUNTIME) is not ledger or not ledger.ready
                        or native_definition(hass, identifier) != (entity_id, expected_config)
                        or not ownership.owns(identifier, binding, expected_config)):
                    return "authorization_changed", None
                try:
                    # Recheck native entity bindings/units before and after the
                    # durable reservation. Do not reinterpret a changed unit.
                    try:
                        if logical_spec(expected_config, identifier, resolver) != spec:
                            return "native_configuration_changed", None
                    except InvalidScenario:
                        return "native_configuration_changed", None
                    if rak_car:
                        # Native HA conditions can see cached values. Recheck the
                        # current trigger and condition tree using usable local
                        # observations before and after the durable reservation.
                        fields = Telemetry(hass).snapshot(entry.entry_id)["fields"]
                        rule = spec["trigger"]
                        if rule["type"] in ("transition", "threshold"):
                            row = fields.get(rule["field"], {})
                            value = row.get("value")
                            if row.get("quality") != "unverified":
                                return "trigger_observation_unavailable", None
                            if rule["type"] == "transition":
                                matches = type(value) is bool and value == rule["to"]
                            else:
                                matches = (type(value) in (int, float) and
                                    (value > rule["value"] if rule["direction"] == "above"
                                     else value < rule["value"]))
                            if not matches:
                                return "trigger_observation_changed", None
                        # Accept only checked local observations, without
                        # upgrading their quality or claiming physical freshness.
                        if not conditions_met(spec["conditions"], fields,
                                              accepted_qualities=("unverified",)):
                            return "condition_observation_unavailable", None
                    if spec["action"] == "notify":
                        if not hass.services.has_service("persistent_notification", "create"):
                            return "notification_unavailable", None
                        return None, "persistent_notification.create"
                    # Reject duplicate known-state commands; start/stop retain movement veto.
                    if spec["action"] in LEGACY_ACTIONS or spec["action"] in ("guard_on", "guard_off"):
                        snapshot = Telemetry(hass).snapshot(entry.entry_id)
                        reason = automatic_source_reason(snapshot, spec["action"],
                            session_independent=command_session_independent(hass, binding))
                        if reason is not None:
                            return reason, None
                    target = resolve_command(hass, entry.entry_id, spec["action"])
                    state = hass.states.get(target) if target else None
                    if state is None or state.state == "unavailable" or not hass.services.has_service("button", "press"):
                        return "command_entity_unavailable", None
                    return None, target
                except TelemetryUnavailable:
                    return "vehicle_unavailable", None

            await run_native_start(hass, ledger, scope, identifier, spec, check)
            return
        raise HomeAssistantError("RAK HA scenario unavailable")

    async_register_admin_service(
        hass, DOMAIN, SERVICE, execute,
        schema=probatio.Schema({
            probatio.Required("scenario_id"): str,
            probatio.Required("operation"): probatio.In(sorted(SCENARIO_ACTIONS)),
            probatio.Optional("action_params"): dict,
        }, extra=probatio.PREVENT_EXTRA),
    )
