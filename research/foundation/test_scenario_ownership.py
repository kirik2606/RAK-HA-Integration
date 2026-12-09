"""Metadata ownership tests. Never writes automation configuration."""
import asyncio
import unittest
from unittest.mock import AsyncMock
from uuid import uuid4

from custom_components.rak_ha.scenario_ownership import ScenarioOwnership, OwnershipError
from custom_components.rak_ha.native_scenarios import native_id


class OwnershipTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.store = ScenarioOwnership.__new__(ScenarioOwnership)
        self.store.lock = asyncio.Lock()
        self.store._data = {"server_id": str(uuid4()), "scenarios": {}}
        self.store._save = AsyncMock()
        self.binding = {"entry_id": "entry", "device_id": "device", "source_id": "synthetic"}

    def config(self, identifier):
        return {"id": native_id(identifier), "mode": "single", "actions": [
            {"action": "rak_ha.execute_scenario",
             "data": {"scenario_id": identifier, "operation": "start"}}]}

    async def test_tombstone_and_scope(self):
        identifier = await self.store.reserve(self.binding)
        config = self.config(identifier)
        self.assertFalse(self.store.owns(identifier, self.binding, config))
        await self.store.acknowledge_created(identifier, self.binding, config)
        self.assertTrue(self.store.owns(identifier, self.binding, config))
        foreign = {**self.binding, "device_id": "other"}
        self.assertFalse(self.store.owns(identifier, foreign, config))
        with self.assertRaises(OwnershipError):
            await self.store.revoke(identifier, foreign)
        await self.store.revoke(identifier, self.binding)
        self.assertFalse(self.store.owns(identifier, self.binding, config))
        with self.assertRaises(OwnershipError):
            await self.store.acknowledge_created(identifier, self.binding, config)

    async def test_native_removal_denies_before_durable_write(self):
        identifier = await self.store.reserve(self.binding)
        config = self.config(identifier)
        await self.store.acknowledge_created(identifier, self.binding, config)
        self.store.mark_native_removed(identifier)
        self.assertFalse(self.store.owns(identifier, self.binding, config))
        self.assertNotIn(identifier, self.store.identifiers(self.binding))
        await self.store.async_record_native_removed(identifier)
        self.assertEqual(self.store._data["scenarios"][identifier]["status"], "revoked")
        self.assertFalse(self.store.owns(identifier, self.binding, config))
        with self.assertRaises(OwnershipError):
            await self.store.acknowledge_created(identifier, self.binding, config)

    async def test_limit_includes_pending(self):
        ids = [await self.store.reserve(self.binding) for _ in range(10)]
        with self.assertRaises(OwnershipError):
            await self.store.reserve({**self.binding, "entry_id": "new-entry"})
        await self.store.revoke(ids[0], self.binding)
        self.assertNotIn(await self.store.reserve(self.binding), ids)

    async def test_modified_action_and_failed_write(self):
        identifier = await self.store.reserve(self.binding)
        config = self.config(identifier)
        config["actions"].append({"action": "button.press"})
        with self.assertRaises(OwnershipError):
            await self.store.acknowledge_created(identifier, self.binding, config)
        self.store._save.side_effect = OwnershipError("synthetic")
        with self.assertRaises(OwnershipError):
            await self.store.revoke(identifier, self.binding)
        self.assertFalse(self.store.ready)
        self.assertFalse(self.store.owns(identifier, self.binding, self.config(identifier)))


if __name__ == "__main__":
    unittest.main(verbosity=2)
