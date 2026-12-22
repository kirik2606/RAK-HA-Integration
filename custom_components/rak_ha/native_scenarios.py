"""Candidate native HA automation compiler, without any YAML or HTTP writer.

Only a strictly representable subset is compiled. Input is validated logical
fields, and the trusted resolver returns registry-verified entity IDs.
The generated action is NOT registered in the production integration.
"""
import re

from homeassistant.helpers import config_validation as cv

from .scenarios import (InvalidScenario, validate_scenario, validate_notification,
                        SCENARIO_ACTIONS, NUMERIC_FIELDS, BINARY_FIELDS)
from .security_store import canonical_uuid
from .telemetry import FIELDS, DISPLAY_UNIT_FALLBACK, resolve_entity
from .const import PRIMARY_SOURCE_DOMAIN, source_domain

WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
ACTION = "rak_ha.execute_scenario"
INTERVAL_ID = re.compile(r"rak_interval_([0-9]{4})_([0-9]{4})_([0-9]{1,4})_([0-6]{1,7})")


def native_id(scenario_id):
    return "rak_ha_" + canonical_uuid(scenario_id)


def native_unit_matches(state, key):
    """Native comparisons use source numbers, not display-converted values.

    Missing units are accepted only for explicitly mapped numeric source
    fields. An explicitly different unit is never silently discarded.
    Independent automatic safety snapshots remain strict.
    """
    field = FIELDS.get(key)
    if state is None or field is None:
        return False
    unit = state.attributes.get("unit_of_measurement")
    return unit == field.unit or (
        unit is None and key in NUMERIC_FIELDS
        and DISPLAY_UNIT_FALLBACK.get(key) == field.unit
    )


def native_entity(hass, binding, key):
    """Resolve only registry-bound entities with canonical or known absent units."""
    field = FIELDS.get(key)
    if field is None:
        raise InvalidScenario("Unsupported field")
    entity_id = resolve_entity(hass, binding, field)
    state = hass.states.get(entity_id) if entity_id else None
    if (not native_unit_matches(state, key)
            or (source_domain(binding) == PRIMARY_SOURCE_DOMAIN
                and state.attributes.get("unit_of_measurement") != field.unit)):
        raise InvalidScenario("Entity or unit unavailable")
    return entity_id


def condition(node, entity):
    if "group" in node:
        return {"condition": node["group"],
                "conditions": [condition(child, entity) for child in node["children"]]}
    key, op, value = node["field"], node["operator"], node["value"]
    entity_id = entity(key)
    if type(value) is bool:
        state = "on" if value else "off"
        if op == "ne":
            # Never implement inequality via NOT: unknown would pass.
            state = "off" if value else "on"
        return {"condition": "state", "entity_id": entity_id, "state": state}
    if op not in ("gt", "lt"):
        raise InvalidScenario("Numeric condition needs native semantic support")
    return {"condition": "numeric_state", "entity_id": entity_id,
            ("above" if op == "gt" else "below"): value}


def interval_parts(trigger):
    """Native time slots anchored to the start, including midnight."""
    start = int(trigger["start"][:2]) * 60 + int(trigger["start"][3:])
    end = int(trigger["end"][:2]) * 60 + int(trigger["end"][3:])
    duration = (end - start) % 1440
    slots = [(start + offset) % 1440 for offset in range(0, duration, trigger["minutes"])]
    weekdays = trigger["weekdays"]
    identifier = ("rak_interval_" + trigger["start"].replace(":", "") + "_"
                  + trigger["end"].replace(":", "") + "_" + str(trigger["minutes"])
                  + "_" + "".join(str(day) for day in weekdays))
    native = {"trigger": "time", "id": identifier,
              "at": [f"{minute // 60:02d}:{minute % 60:02d}:00" for minute in slots]}
    # The weekday of the window start is authoritative. Generate only this
    # closed template, never accept an arbitrary template from the phone.
    # HA itself schedules the time slots. No custom timer or scheduler.
    days = repr(weekdays)
    if start < end:
        expression = "{{ now().weekday() in " + days + " }}"
    else:
        expression = ("{{ ((now().weekday() - (1 if now().hour * 60 + "
                      "now().minute < " + str(end) + " else 0)) % 7) in " + days + " }}")
    return native, {"condition": "template", "value_template": expression}


def parse_interval_id(identifier):
    match = INTERVAL_ID.fullmatch(identifier) if isinstance(identifier, str) else None
    if match is None:
        raise InvalidScenario("Unsupported interval identifier")
    start, end, minutes, days = match.groups()
    return {"type": "interval", "start": start[:2] + ":" + start[2:],
            "end": end[:2] + ":" + end[2:], "minutes": int(minutes),
            "weekdays": [int(day) for day in days]}


def stop_conditions(entity):
    """Mandatory HA-native conditions outside the user's AND/OR tree.

    These are the observed HA values, not proof of actual locked/parked state
    or that engine control has not been handed over to the driver.
    """
    speed = entity("speed")
    return {"condition": "and", "conditions": [
        {"condition": "numeric_state", "entity_id": entity("rpm"), "above": 0},
        {"condition": "state", "entity_id": entity("central_lock"), "state": "off"},
        {"condition": "state", "entity_id": entity("guard"), "state": "on"},
        {"condition": "template", "value_template":
            "{{ states('" + speed + "') | float(default=none) == 0 }}"},
    ]}


def compile_native(spec, scenario_id, existing_count, resolver):
    """Return one disabled native automation. No external I/O or execution."""
    validate_scenario(spec, existing_count)
    key = native_id(scenario_id)

    def entity(field):
        try:
            return cv.entity_id(resolver(field))
        except (ValueError, TypeError):
            raise InvalidScenario("Entity unavailable") from None

    trigger = spec["trigger"]
    kind = trigger["type"]
    gate = None
    if kind == "time":
        native = {"trigger": "time", "at": trigger["at"] + ":00",
                  "weekday": [WEEKDAYS[day] for day in trigger["weekdays"]]}
    elif kind == "transition":
        native = {"trigger": "state", "entity_id": entity(trigger["field"]),
                  "from": "on" if trigger["from"] else "off",
                  "to": "on" if trigger["to"] else "off"}
    elif kind == "threshold":
        native = {"trigger": "numeric_state", "entity_id": entity(trigger["field"]),
                  trigger["direction"]: trigger["value"]}
    elif kind == "interval":
        native, gate = interval_parts(trigger)
    else:
        raise InvalidScenario("Unsupported trigger")
    if kind in ("transition", "threshold") and trigger["hold_seconds"]:
        native["for"] = {"seconds": trigger["hold_seconds"]}
    conditions = [] if spec["conditions"] is None else [condition(spec["conditions"], entity)]
    if spec["action"] == "stop":
        conditions.insert(0, stop_conditions(entity))
    if gate is not None:
        conditions.insert(0, gate)
    data = {"scenario_id": scenario_id, "operation": spec["action"]}
    if spec["action"] == "notify":
        data["action_params"] = dict(spec["action_params"])
    return {"id": key, "alias": spec["name"], "triggers": [native],
            "conditions": conditions,
            "actions": [{"action": ACTION, "data": data}],
            "mode": "single", "initial_state": False}


def action_matches(config, scenario_id):
    """Check exact protected action; name/prefix alone never proves ownership."""
    try:
        if config["id"] != native_id(scenario_id):
            return False
        actions = config["actions"]
        if type(actions) is not list or len(actions) != 1:
            return False
        action = actions[0]
        if type(action) is not dict or set(action) != {"action", "data"}:
            return False
        data = action["data"]
        if (config.get("mode") != "single" or action["action"] != ACTION
                or type(data) is not dict or data.get("scenario_id") != scenario_id
                or data.get("operation") not in SCENARIO_ACTIONS):
            return False
        keys = {"scenario_id", "operation"}
        if data["operation"] == "notify":
            keys.add("action_params")
            validate_notification(data.get("action_params"))
        return set(data) == keys
    except (ValueError, TypeError, KeyError):
        return False


def logical_spec(config, scenario_id, resolver):
    """Reverse only the exact, round-trippable native subset.

    HA edits are read from HA, not from a secondary copy of the definition.
    Unsupported syntax is never copied verbatim or exposed to the phone.
    """
    if not action_matches(config, scenario_id):
        raise InvalidScenario("Protected action unavailable")
    expected = {"id", "alias", "triggers", "conditions", "actions", "mode"}
    if set(config) not in (expected, expected | {"initial_state"}):
        raise InvalidScenario("Unsupported native configuration")
    if "initial_state" in config and type(config["initial_state"]) is not bool:
        raise InvalidScenario("Unsupported native initial state")
    fields = {}
    for key in sorted(NUMERIC_FIELDS | BINARY_FIELDS):
        try:
            entity_id = cv.entity_id(resolver(key))
        except (ValueError, TypeError):
            continue
        fields.setdefault(entity_id, []).append(key)

    def field(entity_id):
        matches = fields.get(entity_id, [])
        if len(matches) != 1:
            raise InvalidScenario("Native entity not uniquely mapped")
        return matches[0]

    def read_condition(node):
        kind = node["condition"]
        if kind in ("and", "or"):
            return {"group": kind, "children": [read_condition(x) for x in node["conditions"]]}
        key = field(node["entity_id"])
        if kind == "state" and key in BINARY_FIELDS and node["state"] in ("on", "off"):
            return {"field": key, "operator": "eq", "value": node["state"] == "on"}
        if kind == "numeric_state" and key in NUMERIC_FIELDS:
            if ("above" in node) == ("below" in node):
                raise InvalidScenario("Unsupported numeric condition")
            op, bound = ("gt", "above") if "above" in node else ("lt", "below")
            return {"field": key, "operator": op, "value": node[bound]}
        raise InvalidScenario("Unsupported native condition")

    try:
        triggers = config["triggers"]
        conditions = config["conditions"]
        if type(triggers) is not list or len(triggers) != 1 or type(conditions) is not list or len(conditions) > 3:
            raise InvalidScenario("Unsupported native structure")
        trigger = triggers[0]
        kind = trigger["trigger"]
        hold = trigger.get("for", {}).get("seconds", 0)
        if kind == "time" and "id" in trigger:
            logical = parse_interval_id(trigger["id"])
            if not conditions:
                raise InvalidScenario("Interval gate missing")
            # Full native configuration will be round-trip checked below.
            conditions = conditions[1:]
        elif kind == "time":
            logical = {"type": "time", "at": trigger["at"][:5],
                       "weekdays": [WEEKDAYS.index(day) for day in trigger["weekday"]]}
        elif kind == "state":
            if trigger["from"] not in ("on", "off") or trigger["to"] not in ("on", "off"):
                raise InvalidScenario("Unsupported state transition")
            logical = {"type": "transition", "field": field(trigger["entity_id"]),
                       "from": trigger["from"] == "on", "to": trigger["to"] == "on",
                       "hold_seconds": hold}
        elif kind == "numeric_state":
            if ("above" in trigger) == ("below" in trigger):
                raise InvalidScenario("Unsupported numeric trigger")
            direction = "above" if "above" in trigger else "below"
            logical = {"type": "threshold", "field": field(trigger["entity_id"]),
                       "direction": direction, "value": trigger[direction], "hold_seconds": hold}
        else:
            raise InvalidScenario("Unsupported native trigger")
        if config["actions"][0]["data"]["operation"] == "stop":
            if not conditions or conditions[0] != stop_conditions(
                    lambda key: cv.entity_id(resolver(key))):
                raise InvalidScenario("Mandatory stop conditions missing or changed")
            conditions = conditions[1:]
        if len(conditions) > 1:
            raise InvalidScenario("Unsupported native conditions")
        spec = {"name": config["alias"], "trigger": logical,
                "conditions": read_condition(conditions[0]) if conditions else None,
                "action": config["actions"][0]["data"]["operation"]}
        if spec["action"] == "notify":
            spec["action_params"] = dict(config["actions"][0]["data"]["action_params"])
        rebuilt = compile_native(spec, scenario_id, 0, resolver)
        actual = dict(config)
        actual["initial_state"] = False
        if rebuilt != actual:
            raise InvalidScenario("Native configuration is not losslessly representable")
        return spec
    except (ValueError, TypeError, KeyError, IndexError, AttributeError, RecursionError, OverflowError):
        raise InvalidScenario("Unsupported native configuration") from None
