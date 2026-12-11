"""Bounded read-only Recorder adapter. No independent history database."""
from datetime import datetime, timedelta, timezone
from functools import partial

from homeassistant.components.recorder import get_instance, is_entity_recorded
from homeassistant.components.recorder.history import state_changes_during_period
from homeassistant.helpers import device_registry as dr, entity_registry as er

from . import active_binding
from .const import CONF_DEVICE_ID, source_domain
from .telemetry import DISPLAY_FIELDS, LOCATION, TelemetryUnavailable, project, resolve_entity

MAX_POINTS = 200
MAX_WINDOW = timedelta(days=31)


def parse_period(start, end):
    try:
        a, b = datetime.fromisoformat(start), datetime.fromisoformat(end)
        if a.tzinfo is None or b.tzinfo is None:
            raise ValueError
        a, b = a.astimezone(timezone.utc), b.astimezone(timezone.utc)
        if not a < b or b - a > MAX_WINDOW or b > datetime.now(timezone.utc) + timedelta(seconds=5):
            raise ValueError
        return a, b
    except (ValueError, TypeError, OverflowError):
        raise ValueError("Invalid history range") from None


class History:
    def __init__(self, hass):
        self.hass = hass

    def available(self):
        try:
            get_instance(self.hass)
            return True
        except KeyError:
            return False

    def _binding(self, entry_id, field):
        if not active_binding(self.hass, entry_id):
            raise TelemetryUnavailable
        entry = self.hass.config_entries.async_get_entry(entry_id)
        entity_id = resolve_entity(self.hass, entry.data, field)
        if entity_id is None:
            raise TelemetryUnavailable
        entity = er.async_get(self.hass).async_get(entity_id)
        device = dr.async_get(self.hass).async_get(entry.data[CONF_DEVICE_ID])
        if entity is None or device is None:
            raise TelemetryUnavailable
        # Recorder indexes by entity_id. Conservatively exclude everything
        # before the current registry records were created/last modified.
        # This is not a full historical ownership ledger.
        cutoff = max(entity.created_at, entity.modified_at,
                     device.created_at, device.modified_at)
        return entity_id, entity.id, device.id, cutoff, source_domain(entry.data)

    async def read(self, entry_id, key, start, end):
        field = DISPLAY_FIELDS.get(key) or LOCATION.get(key)
        if field is None:
            raise ValueError("Unsupported history field")
        start, end = parse_period(start, end)
        binding = self._binding(entry_id, field)
        entity_id, _, _, cutoff, source = binding
        effective_start = max(start, cutoff)
        result = {
            "field": key, "points": [], "truncated": False, "next_start": None,
            "ownership_cutoff": cutoff.isoformat(),
            "range_limited_by_ownership": start < cutoff,
            "sample_type": "ha_state_changes",
        }
        try:
            recorder = get_instance(self.hass)
            if not is_entity_recorded(self.hass, entity_id):
                raise TelemetryUnavailable
            if effective_start >= end:
                return result
            rows = await recorder.async_add_executor_job(partial(
                state_changes_during_period, self.hass, effective_start, end,
                entity_id, no_attributes=False, limit=MAX_POINTS + 1,
                include_start_time_state=False,
            ))
        except TelemetryUnavailable:
            raise
        except Exception:
            raise TelemetryUnavailable from None
        # A concurrent registry edit, rebind, disable, or removal invalidates
        # the entire result.
        if self._binding(entry_id, field) != binding:
            raise TelemetryUnavailable
        if not is_entity_recorded(self.hass, entity_id):
            raise TelemetryUnavailable
        states = rows.get(entity_id, [])
        if any(not effective_start < state.last_updated < end for state in states):
            raise TelemetryUnavailable
        if len(states) > MAX_POINTS:
            result["truncated"] = True
            if states[MAX_POINTS - 1].last_updated < states[MAX_POINTS].last_updated:
                result["next_start"] = states[MAX_POINTS - 1].last_updated.isoformat()
        result["points"] = [project(state, field, display=True, source=source, historical=True) for state in states[:MAX_POINTS]]
        return result
