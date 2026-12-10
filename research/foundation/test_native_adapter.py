"""Authorization boundary tests with an inert fake native transport."""
import asyncio
from copy import deepcopy
import unittest
from unittest.mock import AsyncMock
from uuid import uuid4

from custom_components.rak_ha.native_adapter import NativeScenarioAdapter
from custom_components.rak_ha.scenario_ownership import ScenarioOwnership, OwnershipError
from custom_components.rak_ha.sessions import SessionError
from custom_components.rak_ha.scenarios import InvalidScenario


class Session:
    def __init__(self):
        self.permissions = set()
        self.entry = "entry"

    def authorized_entry(self, permission):
        if permission not in self.permissions:
            raise SessionError("denied")
        return self.entry


class Transport:
    def __init__(self):
        self.configs = {}
        self.states = {}
        self.calls = []
        self.after_get = None

    async def get(self, key):
        if self.after_get:
            self.after_get()
        return deepcopy(self.configs.get(key))

    async def create(self, key, config):
        self.calls.append(("create", key))
        self.configs[key] = deepcopy(config)
        self.states[key] = True  # Native new automation default without initial_state.

    async def delete(self, key):
        self.calls.append(("delete", key))
        del self.configs[key]
        self.states.pop(key, None)

    async def enabled(self, key):
        return self.states[key]

    async def turn_off(self, key):
        self.calls.append(("off", key))
        self.states[key] = False

    async def turn_on(self, key):
        self.calls.append(("on", key))
        self.states[key] = True


class AdapterTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.store = ScenarioOwnership.__new__(ScenarioOwnership)
        self.store.lock = asyncio.Lock()
        self.store._data = {"server_id": str(uuid4()), "scenarios": {}}
        self.store._save = AsyncMock()
        self.session = Session()
        self.native = Transport()
        self.binding = {"entry_id": "entry", "device_id": "device", "source_id": "synthetic"}
        self.adapter = NativeScenarioAdapter(self.store, self.native,
            lambda entry: self.binding if entry == "entry" else None,
            lambda binding, field: ("binary_sensor." if field == "ignition" else "sensor.") + "synthetic_" + field)
        self.spec = {"name": "Synthetic", "trigger": {"type": "time",
                     "at": "08:00", "weekdays": [0]}, "conditions": None, "action": "start"}

    async def create(self):
        self.session.permissions = {"scenario.create"}
        return (await self.adapter.create(self.session, self.spec))["scenario_id"]

    async def test_independent_permissions(self):
        with self.assertRaises(SessionError):
            await self.adapter.create(self.session, self.spec)
        identifier = await self.create()
        for call in (lambda: self.adapter.list(self.session),
                     lambda: self.adapter.delete(self.session, identifier),
                     lambda: self.adapter.control(self.session, identifier, False)):
            with self.assertRaises(SessionError):
                await call()
        self.session.permissions = {"scenario.read"}
        self.assertEqual((await self.adapter.list(self.session))[0]["scenario_id"], identifier)
        self.session.permissions = {"scenario.control"}
        result = await self.adapter.control(self.session, identifier, True)
        self.assertTrue(result["enabled"])
        self.assertFalse(result["execution_available"])
        await self.adapter.control(self.session, identifier, False)
        self.session.permissions = {"scenario.delete"}
        await self.adapter.delete(self.session, identifier)
        self.assertEqual([x[0] for x in self.native.calls], ["create", "off", "on", "off", "delete"])

    async def test_dynamic_catalog_permissions_and_legacy_boundary(self):
        self.session.permissions = {"scenario.create", "scenario.read", "scenario.control"}
        catalog = self.adapter.schema(self.session, "scenario.create")
        actions = {a["id"]: a for a in catalog["actions"]}
        self.assertEqual(catalog["schema_version"], 1)
        self.assertFalse(actions["guard_off"]["available"])
        self.assertTrue(actions["notify"]["available"])
        spec = {**self.spec, "action": "guard_off"}
        with self.assertRaises(SessionError):
            await self.adapter.create(self.session, spec, extended=True)
        self.assertEqual(self.native.calls, [])
        self.session.permissions.add("command.guard_off")
        self.assertTrue(next(a for a in self.adapter.schema(self.session, "scenario.create")["actions"]
                             if a["id"] == "guard_off")["available"])
        with self.assertRaises(InvalidScenario):
            await self.adapter.create(self.session, spec)
        identifier = (await self.adapter.create(self.session, spec, extended=True))["scenario_id"]
        self.assertFalse((await self.adapter.get(self.session, identifier))["supported"])
        self.assertEqual((await self.adapter.get(self.session, identifier, extended=True))["spec"], spec)
        with self.assertRaises(InvalidScenario):
            await self.adapter.control(self.session, identifier, True)
        self.session.permissions.remove("command.guard_off")
        with self.assertRaises(SessionError):
            await self.adapter.control(self.session, identifier, True, extended=True)
        self.session.permissions.add("command.guard_off")
        self.assertTrue((await self.adapter.control(self.session, identifier, True, extended=True))["enabled"])
        self.session.permissions.remove("command.guard_off")
        self.assertFalse((await self.adapter.control(self.session, identifier, False))["enabled"])

    async def test_existing_initial_state_is_not_rewritten(self):
        identifier = await self.create()
        config = next(iter(self.native.configs.values()))
        config["initial_state"] = False
        self.session.permissions = {"scenario.control"}
        with self.assertRaises(OwnershipError):
            await self.adapter.control(self.session, identifier, True)
        self.assertIs(config["initial_state"], False)
        self.assertEqual([x[0] for x in self.native.calls], ["create", "off"])

    async def test_copy_requires_read_and_create(self):
        original = await self.create()
        with self.assertRaises(SessionError):
            await self.adapter.copy(self.session, original, "Copy")
        self.session.permissions = {"scenario.read"}
        with self.assertRaises(SessionError):
            await self.adapter.copy(self.session, original, "Copy")
        self.session.permissions.add("scenario.create")
        copied = await self.adapter.copy(self.session, original, "Copy")
        self.assertNotEqual(copied["scenario_id"], original)
        self.assertFalse(copied["enabled"])
        detail = await self.adapter.get(self.session, copied["scenario_id"])
        self.assertTrue(detail["supported"])
        self.assertEqual(detail["spec"]["name"], "Copy")
        self.assertEqual(detail["spec"]["trigger"], self.spec["trigger"])

    async def test_unsupported_ha_edit_never_copied(self):
        original = await self.create()
        self.session.permissions = {"scenario.read", "scenario.create"}
        config = next(iter(self.native.configs.values()))
        config["triggers"][0]["enabled"] = False
        detail = await self.adapter.get(self.session, original)
        self.assertFalse(detail["supported"])
        self.assertIsNone(detail["spec"])
        with self.assertRaises(InvalidScenario):
            await self.adapter.copy(self.session, original, "Copy")
        self.assertEqual(len(self.native.calls), 2)

    async def test_revocation_during_read(self):
        identifier = await self.create()
        self.session.permissions = {"scenario.delete"}
        self.native.after_get = self.session.permissions.clear
        with self.assertRaises(SessionError):
            await self.adapter.delete(self.session, identifier)
        self.assertEqual(len(self.native.calls), 2)

    async def test_foreign_binding_and_tombstone(self):
        identifier = await self.create()
        self.session.permissions = {"scenario.delete", "scenario.read"}
        self.session.entry = "other"
        with self.assertRaises(SessionError):
            await self.adapter.delete(self.session, identifier)
        self.session.entry = "entry"
        config = deepcopy(next(iter(self.native.configs.values())))
        await self.adapter.delete(self.session, identifier)
        self.native.configs[config["id"]] = config
        self.assertEqual(await self.adapter.list(self.session), [])
        with self.assertRaises(SessionError):
            await self.adapter.delete(self.session, identifier)


if __name__ == "__main__":
    unittest.main(verbosity=2)
