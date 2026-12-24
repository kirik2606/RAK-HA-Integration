"""Connection-owned, coalescing live telemetry subscription.

A bounded wait request delivers updates without concurrent access to TLS.
No raw HA events, attributes, or unbounded queue are retained. The next
request after a disconnect must establish a new subscription and snapshot.
"""
import asyncio
from time import monotonic

from homeassistant.core import callback
from homeassistant.helpers.event import async_track_state_change_event

from . import active_binding
from .telemetry import LOCATION, TelemetryUnavailable, display_fields, resolve_entity
from .sessions import SessionError

WAIT_SECONDS = 3
CHECK_INTERVAL = 0.25


class _AuthorizationBusy(TelemetryUnavailable):
    """Retry this read; no data was inspected or returned during a save."""


class Subscription:
    def __init__(self, hass, telemetry, session, scope):
        if scope not in ("state", "location"):
            raise ValueError("Unsupported scope")
        self.hass = hass
        self.telemetry = telemetry
        self.session = session
        self.scope = scope
        self.permission = "vehicle.read" if scope == "state" else "vehicle.location"
        self.entry_id = session.authorized_entry(self.permission)
        session.authorized_entry("vehicle.events")
        self.closed = False
        self.sequence = 0
        self.dirty = asyncio.Event()
        self.mapping = self._mapping()
        self.remove_listener = async_track_state_change_event(
            hass, list(set(self.mapping.values()) - {None}), self._changed)
        try:
            self.previous = self._snapshot()
        except BaseException:
            self.close()
            raise

    def _commit_pending(self):
        check = getattr(self.session, "authorization_write_pending", None)
        return callable(check) and check() is True

    def _authorize(self):
        if self.closed:
            raise SessionError("Subscription closed")
        if (self.session.authorized_entry(self.permission) != self.entry_id
                or self.session.authorized_entry("vehicle.events") != self.entry_id):
            raise SessionError("Subscription denied")

    def _mapping(self):
        self._authorize()
        if not active_binding(self.hass, self.entry_id):
            raise TelemetryUnavailable
        entry = self.hass.config_entries.async_get_entry(self.entry_id)
        fields = LOCATION if self.scope == "location" else display_fields(self.hass, entry.data)
        return {key: resolve_entity(self.hass, entry.data, field)
                for key, field in fields.items()}

    def _snapshot(self):
        self._authorize()
        if self._mapping() != self.mapping:
            raise TelemetryUnavailable("Registry changed; subscribe again")
        result = self.telemetry.snapshot(self.entry_id, location=self.scope == "location", display=True)
        self._authorize()
        return result

    @callback
    def _changed(self, _event):
        # Never retain the event or its raw state/attributes.
        if self._commit_pending():
            self.dirty.set()  # A marker only; the consumer re-authorizes before reading.
            return
        try:
            self._authorize()
        except SessionError:
            self.close()
            return
        self.dirty.set()

    def initial(self):
        self._authorize()
        return {"sequence": self.sequence, "kind": "snapshot", "scope": self.scope,
                **self.previous}

    async def next(self):
        """One consumer; coalesce bursts to the latest normalized values."""
        deadline = monotonic() + WAIT_SECONDS
        try:
            while True:
                if self._commit_pending():
                    # Poll within this original long-read budget; do not spin
                    # on a dirty event, serve an old grant, or destroy a session.
                    remaining = deadline - monotonic()
                    if remaining <= 0:
                        raise _AuthorizationBusy("Authorization storage is busy")
                    await asyncio.sleep(min(CHECK_INTERVAL, remaining))
                    continue
                self._authorize()
                # Expiry of source freshness is itself a projection change,
                # even if HA has not yet published a new state event.
                remaining = deadline - monotonic()
                if self.dirty.is_set() or remaining <= 0:
                    self.dirty.clear()
                    current = self._snapshot()
                    delta = {key: value for key, value in current["fields"].items()
                             if value != self.previous["fields"][key]}
                    self.previous = current
                    if delta:
                        self.sequence += 1
                        self._authorize()
                        return {"sequence": self.sequence, "kind": "delta",
                                "scope": self.scope, "fields": delta,
                                "coalesced": True, "safety_evidence_available": False}
                elif self._mapping() != self.mapping:
                    # _snapshot already validated on delivery and timeout.
                    # Keep the same registry check on every waiting heartbeat.
                    raise TelemetryUnavailable("Registry changed; subscribe again")
                if remaining <= 0:
                    self._authorize()
                    return {"sequence": self.sequence, "kind": "idle", "scope": self.scope}
                try:
                    await asyncio.wait_for(self.dirty.wait(), min(remaining, CHECK_INTERVAL))
                except TimeoutError:
                    pass
        except _AuthorizationBusy:
            raise  # retain listener; next request repeats the full ACL/registry check
        except BaseException:
            self.close()
            raise

    def close(self):
        if not self.closed:
            self.closed = True
            self.remove_listener()
            self.previous = None
            self.dirty.set()
