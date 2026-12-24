"""Private execution ledger. Internal reservation only; never sends a command.

The journal and rate-limit records are independent sections of one atomic
commit. Reservation is not a safety authorization. No network API/service.
"""
from asyncio import Lock
from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path
import re
import stat
from uuid import uuid4
from zoneinfo import ZoneInfo

from homeassistant.core import CoreState
from homeassistant.helpers.storage import Store

from .const import DOMAIN
from .durability import read_private, strict_json, inspect_store, ensure_anchor, save_checked
from .security_store import canonical_uuid

KEY = "rak_ha.execution"
VERSION = 1
MARKER = "execution_server_id"
MAX_JOURNAL = 1000
RETENTION = timedelta(days=90)
START_RETENTION = timedelta(days=3)
MAX_BYTES = 16 * 1024 * 1024
ACTIONS = frozenset({"start", "stop", "guard_on", "guard_off"})
EXTRA_ACTIONS = frozenset({"autolaunch_extend", "trunk_open", "search_on", "search_off", "heater_on", "heater_off", "trunk_close", "heater_extend", "preheat_on", "preheat_off", "fan_on", "fan_off", "video_on", "video_off", "comfort_on", "comfort_off", "alarm_on", "alarm_off", "siren_on", "siren_off", "autolaunch_combined"})
MANUAL_ACTIONS = ACTIONS | EXTRA_ACTIONS
AUTO_JOURNAL_ACTIONS = ACTIONS | {"notify"}
JOURNAL_ACTIONS = MANUAL_ACTIONS | {"notify"}
STATUSES = frozenset({"conditions_not_met", "blocked", "sent", "confirmed", "unknown", "failed"})


class ExecutionError(Exception):
    """Ledger unavailable or invalid."""


class LimitDenied(ExecutionError):
    """A reservation was refused."""


def vehicle_scope(source_id):
    """Stable across removal/re-add of the same supported source device."""
    if not isinstance(source_id, str) or not source_id:
        raise ValueError("Invalid vehicle identity")
    return sha256(("rak-ha-vehicle-v1:" + source_id).encode("utf-8")).hexdigest()


def timestamp(value):
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None or dt.utcoffset() != timedelta(0):
        raise ValueError("UTC timestamp required")
    return dt


def validate(data):
    try:
        if set(data) != {"server_id", "vehicles"}:
            raise ValueError
        canonical_uuid(data["server_id"])
        if not isinstance(data["vehicles"], dict):
            raise ValueError
        for key, vehicle in data["vehicles"].items():
            if not re.fullmatch(r"[a-f0-9]{64}", key):
                raise ValueError
            if set(vehicle) not in ({"last_at", "starts", "journal"},
                                    {"last_at", "starts", "journal", "windows"}):
                raise ValueError
            last = timestamp(vehicle["last_at"])
            starts = [timestamp(t) for t in vehicle["starts"]]
            if (len(starts) > 100 or starts != sorted(starts)
                    or any(t > last for t in starts)
                    or any(b - a < timedelta(hours=1) for a, b in zip(starts, starts[1:]))):
                raise ValueError
            windows = vehicle.get("windows", {})
            if type(windows) is not dict or len(windows) > 10000:
                raise ValueError
            for key, value in windows.items():
                identifier, day = key.split(":", 1)
                canonical_uuid(identifier)
                if date.fromisoformat(day).isoformat() != day or timestamp(value) > last:
                    raise ValueError
            journal = vehicle["journal"]
            if not isinstance(journal, list) or len(journal) > MAX_JOURNAL:
                raise ValueError
            seen = set()
            for row in journal:
                base = {"attempt_id", "at", "action", "origin", "status"}
                if set(row) not in (base, base | {"scenario_id"}):
                    raise ValueError
                if "scenario_id" in row:
                    canonical_uuid(row["scenario_id"])
                    if row["origin"] != "automatic":
                        raise ValueError
                identifier = canonical_uuid(row["attempt_id"])
                if (identifier in seen or timestamp(row["at"]) > last
                        or row["action"] not in JOURNAL_ACTIONS
                        or (row["origin"] == "manual" and row["action"] not in MANUAL_ACTIONS)
                        or (row["origin"] == "automatic" and row["action"] not in AUTO_JOURNAL_ACTIONS)
                        or row["origin"] not in ("manual", "automatic")
                        or row["status"] not in STATUSES):
                    raise ValueError
                seen.add(identifier)
    except Exception:
        raise ExecutionError("Invalid execution ledger") from None


def read_disk(path):
    path = Path(path)
    try:
        raw = read_private(path, MAX_BYTES)
    except FileNotFoundError:
        if path.is_symlink() or any(path.parent.glob(path.name + ".corrupt.*")):
            raise ExecutionError("Private store requires recovery") from None
        return None
    except (OSError, ValueError):
        raise ExecutionError("Private store requires recovery") from None
    try:
        if len(raw) > MAX_BYTES:
            raise ValueError
        envelope = strict_json(raw)
        if (envelope["key"] != KEY or type(envelope["version"]) is not int
                or envelope["version"] != VERSION
                or envelope.get("minor_version", 1) != 1):
            raise ValueError
        validate(envelope["data"])
        return envelope["data"]
    except Exception:
        raise ExecutionError("Ledger requires recovery") from None


def prune(vehicle, now):
    vehicle["journal"] = [
        row for row in vehicle["journal"] if timestamp(row["at"]) >= now - RETENTION
    ][-MAX_JOURNAL:]
    vehicle["windows"] = {key: value for key, value in vehicle.get("windows", {}).items()
                          if timestamp(value) >= now - START_RETENTION}
    # Keep several days, including DST and timezone boundary changes.
    vehicle["starts"] = [
        value for value in vehicle["starts"] if timestamp(value) >= now - START_RETENTION
    ]


def prepare_vehicle(data, scope, now):
    if not re.fullmatch(r"[a-f0-9]{64}", scope):
        raise ValueError("Invalid vehicle scope")
    if now.tzinfo is None:
        raise ValueError("UTC time required")
    now = now.astimezone(timezone.utc)
    vehicle = data["vehicles"].setdefault(scope, {
        "last_at": now.isoformat(), "starts": [], "journal": [],
    })
    if now < timestamp(vehicle["last_at"]):
        raise LimitDenied("Clock moved backwards")
    vehicle["last_at"] = now.isoformat()
    prune(vehicle, now)
    return vehicle, now


def reserve_start(data, scope, now, zone, *, scenario_id=None, trigger=None):
    vehicle, now = prepare_vehicle(data, scope, now)
    window_key = None
    if scenario_id is not None:
        canonical_uuid(scenario_id)
    if trigger is not None:
        if scenario_id is None:
            raise ValueError("Scenario ID required")
        from .trigger_evidence import interval_window
        day = interval_window(trigger, now.astimezone(zone))
        if day is None:
            raise LimitDenied("Outside interval window")
        window_key = scenario_id + ":" + day
        if window_key in vehicle["windows"]:
            raise LimitDenied("Window already used")
    starts = [timestamp(t) for t in vehicle["starts"]]
    if starts and now - starts[-1] < timedelta(hours=1):
        raise LimitDenied("Minimum interval")
    local_day = now.astimezone(zone).date()
    if sum(t.astimezone(zone).date() == local_day for t in starts) >= 2:
        raise LimitDenied("Daily start limit")
    attempt = str(uuid4())
    vehicle["starts"].append(now.isoformat())
    if window_key is not None:
        vehicle["windows"][window_key] = now.isoformat()
    # Unknown from the first durable reservation: interruption never grants
    # another attempt. There is deliberately no command transmission here.
    vehicle["journal"].append({
        "attempt_id": attempt, "at": now.isoformat(), "action": "start",
        "origin": "automatic", "status": "unknown",
    })
    if scenario_id is not None:
        vehicle["journal"][-1]["scenario_id"] = scenario_id
    prune(vehicle, now)
    return attempt


def reserve_stop(data, scope, now, zone, *, scenario_id, trigger=None):
    """Reserve one remote-start cancellation; no start quota consumption."""
    return reserve_other(data, scope, now, zone, scenario_id=scenario_id,
                         action="stop", trigger=trigger)


def reserve_other(data, scope, now, zone, *, scenario_id, action, trigger=None):
    """Fixed non-start actions share durable interval-window reservation."""
    if action not in ("stop", "guard_on", "guard_off", "notify"):
        raise ValueError("Unsupported operation")
    canonical_uuid(scenario_id)
    vehicle, now = prepare_vehicle(data, scope, now)
    if trigger is not None:
        from .trigger_evidence import interval_window
        day = interval_window(trigger, now.astimezone(zone))
        if day is None:
            raise LimitDenied("Outside interval window")
        window_key = scenario_id + ":" + day
        if window_key in vehicle["windows"]:
            raise LimitDenied("Window already used")
        vehicle["windows"][window_key] = now.isoformat()
    attempt = str(uuid4())
    vehicle["journal"].append({
        "attempt_id": attempt, "at": now.isoformat(), "action": action,
        "origin": "automatic", "status": "unknown", "scenario_id": scenario_id,
    })
    prune(vehicle, now)
    return attempt


class ExecutionLedger:
    # While an atomic store write is pending, no old data is authoritative.
    # This marker distinguishes retryable contention from failed durability.
    writing = False

    def __init__(self, hass):
        self.hass = hass
        self.store = Store(hass, VERSION, KEY, private=True, atomic_writes=True)
        self.lock = Lock()
        self._data = None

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
                        raise ExecutionError("Existing ledger missing")
                    data = {"server_id": server_id, "vehicles": {}}
                    await self._save(data)
                if data["server_id"] != server_id or any(m != server_id for m in markers):
                    raise ExecutionError("Ledger identity mismatch")
                await self.hass.async_add_executor_job(ensure_anchor, self.store.path, data["server_id"])
                self._data = deepcopy(data)
            except ExecutionError:
                raise
            except Exception:
                raise ExecutionError("Ledger unavailable") from None

    async def _save(self, data):
        if self.hass.state is CoreState.stopping:
            raise ExecutionError("Home Assistant is stopping")
        validate(data)
        try:
            await save_checked(self.hass, self.store, data, read_disk)
        except Exception:
            raise ExecutionError("Private store write requires recovery") from None

    async def _commit(self, data):
        self.writing = True
        self._data = None
        try:
            await self._save(data)
            self._data = deepcopy(data)
        finally:
            self.writing = False

    async def async_wait_for_commit(self):
        if self.writing:
            async with self.lock:
                pass  # The caller must re-evaluate durable state and its own authority.

    async def async_reserve_auto_start(self, scope, *, now=None, scenario_id=None, trigger=None):
        """Trusted internal caller only; never grants permission to execute."""
        async with self.lock:
            if self._data is None:
                raise ExecutionError("Ledger unavailable")
            data = deepcopy(self._data)
            try:
                zone = ZoneInfo(self.hass.config.time_zone)
            except Exception:
                raise ExecutionError("Time zone unavailable") from None
            attempt = reserve_start(data, scope, now or datetime.now(timezone.utc), zone,
                                    scenario_id=scenario_id, trigger=trigger)
            await self._commit(data)
            return attempt

    async def async_reserve_auto_stop(self, scope, *, scenario_id, trigger=None, now=None):
        async with self.lock:
            if self._data is None:
                raise ExecutionError("Ledger unavailable")
            data = deepcopy(self._data)
            try:
                zone = ZoneInfo(self.hass.config.time_zone)
            except Exception:
                raise ExecutionError("Time zone unavailable") from None
            attempt = reserve_stop(data, scope, now or datetime.now(timezone.utc), zone,
                                   scenario_id=scenario_id, trigger=trigger)
            await self._commit(data)
            return attempt

    async def async_reserve_auto_other(self, scope, *, scenario_id, action, trigger=None, now=None):
        async with self.lock:
            if self._data is None:
                raise ExecutionError("Ledger unavailable")
            data = deepcopy(self._data)
            try:
                zone = ZoneInfo(self.hass.config.time_zone)
            except Exception:
                raise ExecutionError("Time zone unavailable") from None
            attempt = reserve_other(data, scope, now or datetime.now(timezone.utc), zone,
                                    scenario_id=scenario_id, action=action, trigger=trigger)
            await self._commit(data)
            return attempt

    async def async_record_blocked(self, scope, action, origin, *, now=None, scenario_id=None):
        """Record a refusal, without consuming a start attempt."""
        if (action not in JOURNAL_ACTIONS or origin not in ("manual", "automatic")
                or (origin == "manual" and action not in MANUAL_ACTIONS)
                or (origin == "automatic" and action not in AUTO_JOURNAL_ACTIONS)):
            raise ValueError("Unsupported operation")
        if scenario_id is not None:
            canonical_uuid(scenario_id)
            if origin != "automatic":
                raise ValueError("Scenario origin mismatch")
        async with self.lock:
            if self._data is None:
                raise ExecutionError("Ledger unavailable")
            data = deepcopy(self._data)
            vehicle, now = prepare_vehicle(data, scope, now or datetime.now(timezone.utc))
            attempt = str(uuid4())
            vehicle["journal"].append({
                "attempt_id": attempt, "at": now.isoformat(), "action": action,
                "origin": origin, "status": "blocked",
            })
            if scenario_id is not None:
                vehicle["journal"][-1]["scenario_id"] = scenario_id
            prune(vehicle, now)
            await self._commit(data)
            return attempt

    def journal(self, scope, *, now=None):
        """Internal reader only. Retention applies even before a cleanup write."""
        if self._data is None:
            raise ExecutionError("Ledger unavailable")
        vehicle = deepcopy(self._data["vehicles"].get(scope))
        if vehicle is None:
            return []
        now = now or datetime.now(timezone.utc)
        if now < timestamp(vehicle["last_at"]):
            raise ExecutionError("Clock moved backwards")
        prune(vehicle, now)
        return vehicle["journal"]

    async def async_reserve_manual(self, scope, action, *, now=None):
        """Reserve before sending. Server-generated ID, no retry path."""
        if action not in MANUAL_ACTIONS:
            raise ValueError("Unsupported command")
        async with self.lock:
            if self._data is None:
                raise ExecutionError("Ledger unavailable")
            data = deepcopy(self._data)
            vehicle, now = prepare_vehicle(data, scope, now or datetime.now(timezone.utc))
            attempt = str(uuid4())
            vehicle["journal"].append({
                "attempt_id": attempt, "at": now.isoformat(), "action": action,
                "origin": "manual", "status": "unknown",
            })
            prune(vehicle, now)
            await self._commit(data)
            return attempt

    async def async_finish(self, scope, attempt, status):
        """Only the executor can mark a reserved attempt as sent or blocked.

        'sent' means the adapter accepted the call, never physical confirmation.
        A timeout or interruption leaves the durable record unknown.
        """
        if status not in ("sent", "blocked"):
            raise ValueError("Unsupported outcome")
        canonical_uuid(attempt)
        async with self.lock:
            if self._data is None:
                raise ExecutionError("Ledger unavailable")
            data = deepcopy(self._data)
            vehicle = data["vehicles"].get(scope)
            if vehicle is None:
                raise ExecutionError("Attempt unavailable")
            for row in vehicle["journal"]:
                if row["attempt_id"] == attempt and row["status"] == "unknown":
                    row["status"] = status
                    await self._commit(data)
                    return
            raise ExecutionError("Attempt unavailable")
