"""Exact-bound gateway admission for a read-only provider refresh."""
from collections.abc import Awaitable, Callable, Mapping
from time import monotonic
from typing import NamedTuple

from . import active_binding, SECURITY_RUNTIME
from .const import (CONF_DEVICE_ID, CONF_SOURCE_ENTRY, CONF_SOURCE_ID,
                    PRIMARY_SOURCE_DOMAIN, source_domain)
from .sessions import ConnectionSession, SessionError

FOLLOW_UP_INTERVAL = 10
_STATUSES = frozenset({"accepted", "reused", "deferred", "unavailable"})


class _Target(NamedTuple):
    entry_id: str
    device_record: str
    source_entry: str
    source_id: str
    coordinator_identity: int
    client_identity: int
    client: object
    resets_idle: bool
    provider_device: str | int
    send: Callable[..., Awaitable[str]]


class VehicleRefresh:
    """Shared across all HTTPS sessions; source owns account cadence and I/O."""

    def __init__(self, hass, *, clock=monotonic, running=lambda: True):
        self.hass = hass
        self.clock = clock
        self.running = running
        self.admitting = set()
        self.next_attempt = {}

    def _target(self, session, *, check_support=True):
        return self._target_entry(session.authorized_entry("vehicle.read"), check_support=check_support)

    def _target_entry(self, entry_id, *, check_support):
        if not active_binding(self.hass, entry_id):
            return None
        entry = self.hass.config_entries.async_get_entry(entry_id)
        if entry is None or source_domain(entry.data) != PRIMARY_SOURCE_DOMAIN:
            return None
        data = entry.data
        coordinator = self.hass.data.get(PRIMARY_SOURCE_DOMAIN, {}).get(data[CONF_SOURCE_ENTRY])
        send = getattr(coordinator, "async_request_vehicle_refresh", None)
        supports = getattr(coordinator, "vehicle_refresh_supported", None)
        if not callable(send) or not callable(supports):
            return None  # Older Car, no arbitrary HA service fallback.
        catalog = getattr(coordinator, "catalog", None)
        if not isinstance(catalog, (list, tuple)):
            return None
        matches = [device["device_id"] for device in catalog
                   if (isinstance(device, Mapping) and type(device.get("device_id")) in (str, int)
                       and str(device["device_id"]) == data[CONF_SOURCE_ID])]
        if len(matches) != 1:
            return None
        if check_support:
            try:
                if supports(matches[0]) is not True:
                    return None
            except Exception:
                return None  # An optional source capability must not break state loading.
        client = getattr(coordinator, "client", None)
        resets_idle = (getattr(client, "tecel_autostart_phase_supported", False) is True
                       and getattr(client, "provider", None) in (None, "prizrak")
                       and getattr(client, "vehicle_refresh_resets_idle", False) is True)
        return _Target(entry_id, data[CONF_DEVICE_ID], data[CONF_SOURCE_ENTRY],
                       data[CONF_SOURCE_ID], id(coordinator), id(client), client,
                       resets_idle, matches[0], send)

    def available(self, session):
        try:
            return self._target(session) is not None
        except SessionError:
            return False

    def resets_idle(self, session):
        """One exact-bound opt-in, not guessed from a version or HA entity."""
        try:
            target = self._target(session)
            return target is not None and target.resets_idle
        except SessionError:
            return False

    async def request(self, session):
        """Admission status, not a promise of fresher or changed telemetry."""
        target = self._target(session)
        if target is None:
            return "unavailable"
        read_check = session.admitted_vehicle_read() if isinstance(session, ConnectionSession) else None
        now = self.clock()
        self.next_attempt = {key: when for key, when in self.next_attempt.items() if when > now}
        key = target.entry_id
        # Protocol already rejects a repeated request ID. The upgraded Tecel
        # adapter needs every distinct authorized gesture to reset its idle
        # deadline, even when a prior refresh is still being admitted. The
        # source, not this gateway, owns actual cloud I/O/coalescence and
        # throttling. Other providers and older Car retain the existing gate.
        if not target.resets_idle:
            if key in self.admitting or key in self.next_attempt:
                return "deferred"
            self.admitting.add(key)
            self.next_attempt[key] = now + FOLLOW_UP_INTERVAL

        def authorize():
            try:
                # The Car task calls this synchronously before cloud I/O,
                # possibly after the initiating request has already returned.
                if not self.running():
                    return False
                if read_check is not None:
                    return (self.hass.data.get(SECURITY_RUNTIME) is session.store and read_check()
                            and self._target_entry(target.entry_id, check_support=False) == target)
                return self._target(session, check_support=False) == target
            except SessionError:
                return False

        try:
            if target.resets_idle and authorize() is not True:
                return "unavailable"
            status = await target.send(target.provider_device, authorize)
        except Exception:
            return "unavailable"
        finally:
            if not target.resets_idle:
                self.admitting.discard(key)
        return status if type(status) is str and status in _STATUSES else "unavailable"
