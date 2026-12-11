"""Closed logical scenario validation, not a scheduler or HA YAML writer.

Candidate input schema for Android creation and safe diagnostics. It does
not authorize execution or establish ownership of a native automation.
"""
from datetime import time
from math import isfinite

NUMERIC_FIELDS = frozenset({
    "speed", "rpm", "battery_voltage", "fuel_level", "temperature",
    "outside_temperature", "engine_temperature", "odometer",
})
BINARY_FIELDS = frozenset({
    "ignition", "connection", "guard", "alarm", "driver_door", "front_pass_door",
    "rear_left_door", "rear_right_door", "trunk", "hood",
})
MAX_SCENARIOS = 10
MAX_CONDITIONS = 10
LEGACY_ACTIONS = frozenset({"start", "stop"})
GUARD_ACTIONS = frozenset({"guard_on", "guard_off"})
SCENARIO_ACTIONS = LEGACY_ACTIONS | GUARD_ACTIONS | {"notify"}
NOTIFICATION_LIMITS = {"title": 120, "message": 1000}


class InvalidScenario(ValueError):
    """Unsupported configuration."""


def require(condition):
    if not condition:
        raise InvalidScenario("Unsupported scenario configuration")


def exact(obj, keys):
    require(type(obj) is dict and set(obj) == set(keys))


def number(value):
    return type(value) in (int, float) and abs(value) <= 1e12 and isfinite(value)


def clock(value):
    require(isinstance(value, str) and len(value) == 5 and value[2] == ":"
            and value[:2].isascii() and value[3:].isascii()
            and value[:2].isdigit() and value[3:].isdigit())
    try:
        return time.fromisoformat(value)
    except ValueError:
        raise InvalidScenario("Invalid local time") from None


def weekdays(values):
    require(type(values) is list and 1 <= len(values) <= 7
            and all(type(v) is int and 0 <= v <= 6 for v in values))
    require(len(set(values)) == len(values))


def validate_trigger(trigger):
    require(type(trigger) is dict)
    kind = trigger.get("type")
    if kind == "time":
        exact(trigger, {"type", "at", "weekdays"})
        clock(trigger["at"])
        weekdays(trigger["weekdays"])
    elif kind == "interval":
        exact(trigger, {"type", "minutes", "start", "end", "weekdays"})
        require(type(trigger["minutes"]) is int and 5 <= trigger["minutes"] <= 1440)
        require(clock(trigger["start"]) != clock(trigger["end"]))
        weekdays(trigger["weekdays"])
    elif kind == "transition":
        exact(trigger, {"type", "field", "from", "to", "hold_seconds"})
        require(trigger["field"] in BINARY_FIELDS
                and type(trigger["from"]) is bool and type(trigger["to"]) is bool
                and trigger["from"] != trigger["to"])
        require(type(trigger["hold_seconds"]) is int and 0 <= trigger["hold_seconds"] <= 86400)
    elif kind == "threshold":
        exact(trigger, {"type", "field", "direction", "value", "hold_seconds"})
        require(trigger["field"] in NUMERIC_FIELDS and number(trigger["value"])
                and trigger["direction"] in ("above", "below"))
        require(type(trigger["hold_seconds"]) is int and 0 <= trigger["hold_seconds"] <= 86400)
    else:
        raise InvalidScenario("Unsupported trigger")


def count_conditions(node, depth=0):
    require(type(node) is dict)
    if "group" in node:
        exact(node, {"group", "children"})
        require(depth < 2 and node["group"] in ("and", "or")
                and type(node["children"]) is list and 1 <= len(node["children"]) <= MAX_CONDITIONS)
        total = sum(count_conditions(child, depth + 1) for child in node["children"])
        require(total <= MAX_CONDITIONS)
        return total
    exact(node, {"field", "operator", "value"})
    field, op, value = node["field"], node["operator"], node["value"]
    require(isinstance(field, str))
    if field in NUMERIC_FIELDS:
        require(op in ("eq", "ne", "gt", "ge", "lt", "le") and number(value))
    elif field in BINARY_FIELDS:
        require(op in ("eq", "ne") and type(value) is bool)
    else:
        raise InvalidScenario("Unsupported field")
    return 1


def validate_notification(params):
    exact(params, NOTIFICATION_LIMITS)
    for key, limit in NOTIFICATION_LIMITS.items():
        value = params[key]
        require(isinstance(value, str) and 0 < len(value.strip()) and len(value) <= limit)
        # Native HA action data may be templated. Only literal text is accepted.
        require(not any(mark in value for mark in ("{{", "{%", "{#")))
        require(all(c.isprintable() or (key == "message" and c == "\n") for c in value))


def validate_scenario(spec, existing_count):
    require(type(existing_count) is int and 0 <= existing_count < MAX_SCENARIOS)
    require(type(spec) is dict and isinstance(spec.get("action"), str)
            and spec["action"] in SCENARIO_ACTIONS)
    keys = {"name", "trigger", "conditions", "action"}
    exact(spec, keys | {"action_params"} if spec["action"] == "notify" else keys)
    if spec["action"] == "notify":
        validate_notification(spec["action_params"])
    require(isinstance(spec["name"], str) and 1 <= len(spec["name"].strip()) <= 100
            and len(spec["name"]) <= 100 and not any(ord(c) < 32 for c in spec["name"]))
    try:
        validate_trigger(spec["trigger"])
        if spec["conditions"] is not None:
            count_conditions(spec["conditions"])
    except (TypeError, KeyError, OverflowError):
        raise InvalidScenario("Invalid scenario fields") from None
    return {"valid": True, "enabled": False, "execution_available": False}


def conditions_met(node, fields, *, accepted_qualities=("valid",)):
    """Evaluate validated logical conditions only; never authorizes a command."""
    if node is None:
        return True
    if "group" in node:
        checks = [conditions_met(child, fields, accepted_qualities=accepted_qualities) for child in node["children"]]
        return all(checks) if node["group"] == "and" else any(checks)
    reading = fields.get(node["field"])
    if not isinstance(reading, dict) or reading.get("quality") not in accepted_qualities:
        return False
    actual, expected, op = reading.get("value"), node["value"], node["operator"]
    if type(expected) is bool:
        if type(actual) is not bool:
            return False
    elif not number(actual):
        return False
    return {"eq": lambda: actual == expected, "ne": lambda: actual != expected,
            "gt": lambda: actual > expected, "ge": lambda: actual >= expected,
            "lt": lambda: actual < expected, "le": lambda: actual <= expected}[op]()
