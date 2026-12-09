"""Durable scenario ownership metadata, not automation configuration.

No HTTP/YAML writer, no scheduling, no autonomous authorization. Tombstones
are retained and never reactivate. A trusted future adapter must verify the
current native configuration, authorization and binding before every use.
"""
from asyncio import Lock
from copy import deepcopy
import json
from pathlib import Path
import re
import stat
from uuid import uuid4

from homeassistant.core import CoreState
from homeassistant.helpers.storage import Store

from .const import DOMAIN
from .durability import read_private, strict_json, inspect_store, ensure_anchor, save_checked
from .execution import vehicle_scope
from .security_store import canonical_uuid

KEY = "rak_ha.scenario_ownership"
MARKER = "scenario_ownership_server_id"
VERSION = 1
MAX_BYTES = 4 * 1024 * 1024
MAX_PER_VEHICLE = 10


class OwnershipError(Exception):
    """Ownership cannot be established."""


def binding_key(binding):
    return {"entry_id": binding["entry_id"], "device_id": binding["device_id"],
            "scope": vehicle_scope(binding["source_id"])}


def validate(data):
    try:
        if type(data) is not dict or set(data) != {"server_id", "scenarios"}:
            raise ValueError
        canonical_uuid(data["server_id"])
        if type(data["scenarios"]) is not dict:
            raise ValueError
        counts = {}
        for identifier, row in data["scenarios"].items():
            canonical_uuid(identifier)
            if set(row) != {"entry_id", "device_id", "scope", "status"}:
                raise ValueError
            if (not all(isinstance(row[k], str) and 0 < len(row[k]) <= 128
                        for k in ("entry_id", "device_id"))
                    or not re.fullmatch(r"[a-f0-9]{64}", row["scope"])
                    or row["status"] not in ("pending", "active", "revoked")):
                raise ValueError
            if row["status"] != "revoked":
                counts[row["scope"]] = counts.get(row["scope"], 0) + 1
                if counts[row["scope"]] > MAX_PER_VEHICLE:
                    raise ValueError
    except Exception:
        raise OwnershipError("Invalid scenario metadata") from None


def read_disk(path):
    path = Path(path)
    try:
        raw = read_private(path, MAX_BYTES)
    except FileNotFoundError:
        if path.is_symlink() or any(path.parent.glob(path.name + ".corrupt.*")):
            raise OwnershipError("Private store requires recovery") from None
        return None
    except (OSError, ValueError):
        raise OwnershipError("Private store requires recovery") from None
    try:
        if len(raw) > MAX_BYTES:
            raise ValueError
        envelope = strict_json(raw)
        if (envelope["key"] != KEY or type(envelope["version"]) is not int
                or envelope["version"] != VERSION or envelope.get("minor_version", 1) != 1):
            raise ValueError
        validate(envelope["data"])
        return envelope["data"]
    except Exception:
        raise OwnershipError("Metadata requires recovery") from None


class ScenarioOwnership:
    def __init__(self, hass):
        self.hass = hass
        self.store = Store(hass, VERSION, KEY, private=True, atomic_writes=True)
        self.lock = Lock()
        self._data = None
        self._observed_removals = set()

    @property
    def ready(self):
        return self._data is not None

    async def async_initialize(self, server_id):
        async with self.lock:
            self._data = None
            try:
                data = await self.hass.async_add_executor_job(inspect_store, self.store.path, read_disk)
                markers = [entry.data[MARKER]
                           for entry in self.hass.config_entries.async_entries(DOMAIN)
                           if MARKER in entry.data]
                if data is None:
                    if markers:
                        raise OwnershipError("Existing metadata missing")
                    data = {"server_id": server_id, "scenarios": {}}
                    await self._save(data)
                if data["server_id"] != server_id or any(m != server_id for m in markers):
                    raise OwnershipError("Metadata identity mismatch")
                await self.hass.async_add_executor_job(ensure_anchor, self.store.path, data["server_id"])
                self._data = deepcopy(data)
            except OwnershipError:
                raise
            except Exception:
                raise OwnershipError("Metadata unavailable") from None

    async def _save(self, data):
        if self.hass.state is CoreState.stopping:
            raise OwnershipError("Home Assistant is stopping")
        validate(data)
        try:
            await save_checked(self.hass, self.store, data, read_disk)
        except Exception:
            raise OwnershipError("Private store write requires recovery") from None

    async def _commit(self, data):
        validate(data)
        self._data = None
        await self._save(data)
        self._data = deepcopy(data)

    def _record(self, identifier, binding):
        if self._data is None:
            raise OwnershipError("Metadata unavailable")
        canonical_uuid(identifier)
        key = binding_key(binding)
        row = self._data["scenarios"].get(identifier)
        if row is None or any(row[k] != value for k, value in key.items()):
            raise OwnershipError("Scenario unavailable")
        return row

    async def reserve(self, binding):
        """Create a fresh ID before native POST; unresolved writes consume a slot."""
        async with self.lock:
            if self._data is None:
                raise OwnershipError("Metadata unavailable")
            key = binding_key(binding)
            rows = self._data["scenarios"]
            if sum(row["scope"] == key["scope"] and row["status"] != "revoked"
                   for row in rows.values()) >= MAX_PER_VEHICLE:
                raise OwnershipError("Scenario limit")
            identifier = str(uuid4())
            while identifier in rows:
                identifier = str(uuid4())
            data = deepcopy(self._data)
            data["scenarios"][identifier] = {**key, "status": "pending"}
            await self._commit(data)
            return identifier

    async def acknowledge_created(self, identifier, binding, config):
        """Trusted adapter only, after independently verified native creation."""
        from .native_scenarios import action_matches
        async with self.lock:
            row = self._record(identifier, binding)
            if (identifier in getattr(self, "_observed_removals", ())
                    or row["status"] != "pending" or not action_matches(config, identifier)):
                raise OwnershipError("Scenario creation unavailable")
            data = deepcopy(self._data)
            data["scenarios"][identifier]["status"] = "active"
            await self._commit(data)

    async def revoke(self, identifier, binding):
        """Durable tombstone BEFORE delete; never restore on uncertain outcome."""
        async with self.lock:
            row = self._record(identifier, binding)
            if row["status"] == "revoked":
                return
            data = deepcopy(self._data)
            data["scenarios"][identifier]["status"] = "revoked"
            await self._commit(data)

    def owns(self, identifier, binding, config):
        """An ownership check only, NOT permission to run or mutate."""
        from .native_scenarios import action_matches
        try:
            return (identifier not in getattr(self, "_observed_removals", ())
                    and self._record(identifier, binding)["status"] == "active"
                    and action_matches(config, identifier))
        except (OwnershipError, ValueError, TypeError):
            return False

    def identifiers(self, binding):
        """Active IDs only, scoped to the exact binding."""
        if self._data is None:
            raise OwnershipError("Metadata unavailable")
        key = binding_key(binding)
        return tuple(identifier for identifier, row in self._data["scenarios"].items()
                     if row["status"] == "active"
                     and identifier not in getattr(self, "_observed_removals", ())
                     and all(row[k] == value for k, value in key.items()))


    def mark_native_removed(self, identifier):
        """Synchronous denial before scheduling the durable tombstone."""
        canonical_uuid(identifier)
        if not hasattr(self, "_observed_removals"):
            self._observed_removals = set()
        self._observed_removals.add(identifier)

    async def async_record_native_removed(self, identifier):
        """Trusted registry observer only. Do not write native configuration."""
        canonical_uuid(identifier)
        async with self.lock:
            if self._data is None:
                raise OwnershipError("Metadata unavailable")
            row = self._data["scenarios"].get(identifier)
            if row is not None and row["status"] != "revoked":
                data = deepcopy(self._data)
                data["scenarios"][identifier]["status"] = "revoked"
                await self._commit(data)
            # If no record exists, this was an unrelated registry entity.
            # A revoked record is now enforced by persistent metadata.
            self._observed_removals.discard(identifier)
