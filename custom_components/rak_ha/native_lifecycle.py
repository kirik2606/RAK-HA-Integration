"""Observe native HA registry deletions, without writing automation config.

Native reload of an existing automation does not remove its registry record.
A remove event for a previously mapped native ID denies ownership immediately
and records a durable tombstone. No timers, service calls or restart.
"""
import asyncio
import logging

from homeassistant.core import callback
from homeassistant.helpers import entity_registry as er

from .scenario_ownership import OwnershipError
from .security_store import canonical_uuid

_LOGGER = logging.getLogger(__name__)


def identifier_for(row):
    if (row is None or row.domain != "automation" or row.platform != "automation"
            or not isinstance(row.unique_id, str)
            or not row.unique_id.startswith("rak_ha_")):
        return None
    try:
        return canonical_uuid(row.unique_id.removeprefix("rak_ha_"))
    except ValueError:
        return None


class NativeDeletionObserver:
    def __init__(self, hass, ownership):
        self.hass = hass
        self.ownership = ownership
        self.registry = er.async_get(hass)
        self.mapping = {}
        self.tasks = set()
        for row in self.registry.entities.values():
            identifier = identifier_for(row)
            if identifier is not None:
                self.mapping[row.entity_id] = identifier
        self.unsubscribe = hass.bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, self.changed)

    @callback
    def changed(self, event):
        data = event.data
        entity_id = data["entity_id"]
        if data["action"] == "remove":
            previous = self.mapping.pop(entity_id, None)
            if previous is not None:
                self._invalidate(previous)
            return
        if data["action"] not in ("create", "update"):
            return
        old_id = data.get("old_entity_id", entity_id)
        previous = self.mapping.pop(old_id, None)
        current = identifier_for(self.registry.async_get(entity_id))
        if previous is not None and previous != current:
            self._invalidate(previous)
        if current is not None:
            self.mapping[entity_id] = current

    @callback
    def _invalidate(self, identifier):
        self.ownership.mark_native_removed(identifier)
        task = self.hass.async_create_task(self._persist(identifier))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def _persist(self, identifier):
        try:
            await self.ownership.async_record_native_removed(identifier)
        except OwnershipError:
            # Keep the in-memory denial; do not log UUIDs or restore a grant.
            _LOGGER.error("Could not persist native scenario revocation; recovery required")

    async def close(self):
        self.unsubscribe()
        if self.tasks:
            await asyncio.gather(*tuple(self.tasks), return_exceptions=True)
