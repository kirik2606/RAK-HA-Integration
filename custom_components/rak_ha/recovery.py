"""Explicit known-backup recovery barrier, separate from normal updates."""
from asyncio import Lock
from contextlib import AsyncExitStack
import os
from pathlib import Path

from .durability import inspect_store, read_anchor, read_private, sync_dir, write_new

MARKER_NAME = "rak_ha.recovery.pending"
MARKER_DATA = b"RAK HA administrator recovery hold\n"


class RecoveryError(Exception):
    """The recovery hold could not be changed safely."""


class RecoveryGate:
    def __init__(self, hass):
        self.hass = hass
        self.path = Path(hass.config.path(".storage", MARKER_NAME))
        self.lock = Lock()
        self.paused = True
        self.initialized = False

    async def async_initialize(self):
        async with self.lock:
            if not self.initialized:
                self.paused = await self.hass.async_add_executor_job(os.path.lexists, self.path)
                self.initialized = True

    def _ensure_marker(self):
        if not os.path.lexists(self.path):
            write_new(self.path, MARKER_DATA)
        if read_private(self.path, 128) != MARKER_DATA:
            raise OSError("Invalid recovery marker")

    async def async_pause(self):
        async with self.lock:
            # Close authorization before any I/O. A failed write is not
            # reported as success; the current process remains paused.
            self.paused = True
            # Existing sessions/offers must not become active again even
            # if they sent nothing during the hold.
            from .const import DOMAIN
            entries = self.hass.data.get(DOMAIN, {})
            for entry_id in tuple(entries):
                entries[entry_id] = object()
            try:
                await self.hass.async_add_executor_job(self._ensure_marker)
            except Exception:
                raise RecoveryError("Recovery hold could not be persisted") from None

    def _verify_and_clear(self, stores, server_id):
        if read_private(self.path, 128) != MARKER_DATA:
            raise OSError("Invalid recovery marker")
        for store, reader, expected in stores:
            data = inspect_store(store.path, reader)
            if (data is None or data.get("server_id") != server_id
                    or data != expected or read_anchor(store.path) != server_id):
                raise ValueError("Recovery store mismatch")
        self.path.unlink()
        try:
            sync_dir(self.path.parent)
        except OSError:
            # Best effort: preserve a durable barrier if the directory
            # could not be synced. The process remains closed regardless.
            try:
                self._ensure_marker()
            except OSError:
                pass
            raise

    async def async_rotate_key(self, security, pairing):
        """Require a durable recovery hold; never resume automatically."""
        async with self.lock:
            if not self.initialized or not self.paused or security is None or not security.ready:
                raise RecoveryError("Recovery hold required")
            if self.hass.data.get("rak_ha.manual_command_busy"):
                raise RecoveryError("Command in progress")
            try:
                await self.hass.async_add_executor_job(self._ensure_marker)
                if pairing is not None:
                    from .const import DOMAIN
                    for entry in self.hass.config_entries.async_entries(DOMAIN):
                        await pairing.cancel_entry(entry.entry_id)
                await security.async_rotate_key()
            except Exception:
                raise RecoveryError("Server key rotation failed") from None

    async def async_resume(self, security, ledger, ownership):
        """Administrator has explicitly reviewed restored rights and limits."""
        from .security_store import read_envelope
        from .execution import read_disk as read_execution
        from .scenario_ownership import read_disk as read_scenarios
        async with self.lock:
            if not self.paused or not self.initialized:
                raise RecoveryError("No recovery hold")
            if any(store is None for store in (security, ledger, ownership)):
                raise RecoveryError("Recovery stores unavailable")
            async with AsyncExitStack() as stack:
                for store in (security, ledger, ownership):
                    await stack.enter_async_context(store.lock)
                if (not all(store.ready for store in (security, ledger, ownership))
                        or self.hass.data.get("rak_ha.manual_command_busy")):
                    raise RecoveryError("Recovery stores or commands unavailable")
                try:
                    server_id = security.identity()[0]
                    stores = [
                        (security.store, read_envelope, security._data),
                        (ledger.store, read_execution, ledger._data),
                        (ownership.store, read_scenarios, ownership._data),
                    ]
                    await self.hass.async_add_executor_job(
                        self._verify_and_clear, stores, server_id)
                except Exception:
                    raise RecoveryError("Recovery validation failed") from None
                self.paused = False
