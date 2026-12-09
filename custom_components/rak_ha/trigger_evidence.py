"""Pure evidence helpers for native-trigger integration, never schedules work.

Inputs must come from trusted source instrumentation. Current HA projection
does not satisfy that requirement. No timer, HA event listener or executor.
"""
from datetime import datetime, timedelta
from math import isfinite

from .scenarios import clock, number, validate_trigger


class TransitionEvidence:
    def __init__(self, trigger, *, max_gap):
        validate_trigger(trigger)
        if trigger["type"] not in ("transition", "threshold"):
            raise ValueError("State trigger required")
        if type(max_gap) not in (int, float) or not isfinite(max_gap) or max_gap <= 0:
            raise ValueError("Invalid maximum observation gap")
        self.trigger = dict(trigger)
        self.max_gap = max_gap
        self.reset()

    def reset(self):
        self.previous = None
        self.last = None
        self.pending = None
        self.fired = False

    def _target(self, value):
        t = self.trigger
        if t["type"] == "transition":
            return value == t["to"]
        return value > t["value"] if t["direction"] == "above" else value < t["value"]

    def observe(self, value, *, quality, observed, connected):
        """Return true only for a valid-to-valid crossing and proven dwell.

        observed is a monotonic trusted measurement time. A restart, gap,
        reconnect, stale or unknown sample resets continuity. Identical
        timestamps do not prove a new measurement.
        """
        binary = self.trigger["type"] == "transition"
        if (quality != "valid" or connected is not True
                or (type(value) is not bool if binary else not number(value))
                or type(observed) not in (int, float) or not isfinite(observed)):
            self.reset()
            return False
        if self.last is not None and observed <= self.last:
            if observed < self.last or value != self.previous:
                self.reset()
            return False
        if self.last is None or observed - self.last > self.max_gap:
            self.reset()
            self.previous, self.last = value, observed
            return False
        crossing = not self._target(self.previous) and self._target(value)
        self.previous, self.last = value, observed
        if not self._target(value):
            self.pending = None
            self.fired = False
            return False
        if crossing:
            self.pending = observed
            self.fired = False
        if (self.pending is not None and not self.fired
                and observed - self.pending >= self.trigger["hold_seconds"]):
            self.fired = True
            return True
        return False


def interval_window(trigger, local_now):
    """Identify a window by its starting local date, including midnight.

    This does not decide when to run or persist an execution reservation.
    DST repeated local times share a window key.
    """
    validate_trigger(trigger)
    if (trigger["type"] != "interval" or not isinstance(local_now, datetime)
            or local_now.utcoffset() is None):
        raise ValueError("Aware local time required")
    start, end = clock(trigger["start"]), clock(trigger["end"])
    current = local_now.time()
    day = local_now.date()
    if start < end:
        if not start <= current < end:
            return None
    elif current >= start:
        pass
    elif current < end:
        day -= timedelta(days=1)
    else:
        return None
    return day.isoformat() if day.weekday() in trigger["weekdays"] else None
