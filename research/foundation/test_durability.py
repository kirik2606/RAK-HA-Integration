"""Fault injection for private store crash barriers; no vehicle."""
import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from uuid import uuid4

from custom_components.rak_ha.durability import (
    anchor_path, ensure_anchor, inspect_store, pending_path,
    read_private, save_checked, strict_json,
)


class Hass:
    async def async_add_executor_job(self, fn, *args):
        return await asyncio.to_thread(fn, *args)


class FakeStore:
    def __init__(self, path):
        self.path = path
        self.mode = "normal"

    async def async_save(self, data):
        if self.mode == "error":
            raise OSError("synthetic write failure")
        if self.mode == "silent":
            return
        if self.mode == "cancel":
            raise asyncio.CancelledError
        self.path.write_text(json.dumps(data), encoding="utf-8")
        self.path.chmod(0o600)


def read(path):
    try:
        return strict_json(read_private(path, 4096))
    except FileNotFoundError:
        return None


class StoreTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "synthetic-store"
        self.store = FakeStore(self.path)
        self.hass = Hass()
        self.data = {"server_id": str(uuid4()), "value": "original"}

    async def write(self, data):
        await save_checked(self.hass, self.store, data, read)

    async def test_complete_and_anchor(self):
        await self.write(self.data)
        ensure_anchor(self.path, self.data["server_id"])
        self.assertEqual(inspect_store(self.path, read), self.data)
        self.assertFalse(pending_path(self.path).exists())
        self.path.unlink()
        self.assertTrue(anchor_path(self.path).exists())
        with self.assertRaises(ValueError):
            inspect_store(self.path, read)

    async def test_silent_store_failure_denies_reload(self):
        await self.write(self.data)
        self.store.mode = "silent"
        with self.assertRaises(OSError):
            await self.write({**self.data, "value": "new"})
        self.assertEqual(read(self.path), self.data)
        self.assertTrue(pending_path(self.path).exists())
        with self.assertRaises(OSError):
            inspect_store(self.path, read)
        with self.assertRaises(OSError):
            await self.write(self.data)

    async def test_exception_and_cancellation_leave_marker(self):
        for mode, error in (("error", OSError), ("cancel", asyncio.CancelledError)):
            with self.subTest(mode=mode):
                self.store.mode = mode
                with self.assertRaises(error):
                    await self.write(self.data)
                with self.assertRaises(OSError):
                    inspect_store(self.path, read)
                # Isolated fixture only: never automatic production recovery.
                pending_path(self.path).unlink()

    async def test_strict_read(self):
        self.path.write_bytes(b'{"x":1,"x":2}')
        self.path.chmod(0o600)
        with self.assertRaises(ValueError):
            read(self.path)
        self.path.chmod(0o644)
        with self.assertRaises(OSError):
            read(self.path)
        self.path.unlink()
        self.path.symlink_to("/dev/null")
        with self.assertRaises(OSError):
            read(self.path)


if __name__ == "__main__":
    unittest.main(verbosity=2)
