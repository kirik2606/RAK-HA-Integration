"""Restricted journal projection. The caller cannot choose a vehicle."""
from . import EXECUTION_RUNTIME, active_binding
from .const import CONF_SOURCE_ID
from .execution import MANUAL_ACTIONS, ExecutionError, vehicle_scope
from .security_store import canonical_uuid
from .sessions import SessionError

PAGE_SIZE = 100


class Journal:
    def __init__(self, hass):
        self.hass = hass

    def _rows(self, entry_id):
        if not active_binding(self.hass, entry_id):
            raise SessionError("Journal unavailable")
        entry = self.hass.config_entries.async_get_entry(entry_id)
        ledger = self.hass.data.get(EXECUTION_RUNTIME)
        if ledger is None or not ledger.ready:
            raise ExecutionError("Journal unavailable")
        return ledger.journal(vehicle_scope(entry.data[CONF_SOURCE_ID]))

    def command_status(self, session, action, attempt):
        if action not in MANUAL_ACTIONS:
            raise ValueError("Invalid action")
        canonical_uuid(attempt)
        permission = "command." + action
        entry_id = session.authorized_entry(permission)
        for row in self._rows(entry_id):
            if (row["origin"] == "manual" and row["action"] == action
                    and row["attempt_id"] == attempt):
                session.authorized_entry(permission)
                return row
        raise SessionError("Attempt unavailable")

    def scenario_results(self, session, before):
        entry_id = session.authorized_entry("scenario.read")
        rows = [row for row in reversed(self._rows(entry_id))
                if row["origin"] == "automatic"]
        if before:
            canonical_uuid(before)
            for i, row in enumerate(rows):
                if row["attempt_id"] == before:
                    rows = rows[i + 1:]
                    break
            else:
                raise SessionError("Cursor unavailable")
        session.authorized_entry("scenario.read")
        return {"rows": rows[:PAGE_SIZE],
                "next_before": rows[PAGE_SIZE - 1]["attempt_id"] if len(rows) > PAGE_SIZE else None}
