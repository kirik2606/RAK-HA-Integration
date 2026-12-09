"""Restricted native automation adapter candidate.

The transport is an internal dependency, not supplied by the phone. It
must use native HA authorization and config API, and is not wired into
the production gateway. No second YAML writer, scheduler or update API.
"""
from .native_scenarios import compile_native, native_id, action_matches, logical_spec
from .scenario_ownership import OwnershipError
from .scenarios import validate_scenario, InvalidScenario
from .sessions import SessionError
from .security_store import canonical_uuid


class NativeScenarioAdapter:
    def __init__(self, ownership, transport, binding_for, resolver):
        self.ownership = ownership
        self.transport = transport
        self.binding_for = binding_for
        self.resolver = resolver

    def _binding(self, session, permission):
        entry = session.authorized_entry(permission)
        binding = self.binding_for(entry)
        if binding is None or binding.get("entry_id") != entry:
            raise SessionError("Scenario unavailable")
        return binding

    def _check(self, session, permission, binding):
        if self._binding(session, permission) != binding:
            raise SessionError("Scenario unavailable")

    async def _owned(self, session, permission, identifier):
        canonical_uuid(identifier)
        binding = self._binding(session, permission)
        if identifier not in self.ownership.identifiers(binding):
            raise SessionError("Scenario unavailable")
        config = await self.transport.get(native_id(identifier))
        self._check(session, permission, binding)
        if not self.ownership.owns(identifier, binding, config):
            raise SessionError("Scenario unavailable")
        return binding, config

    async def list(self, session):
        permission = "scenario.read"
        binding = self._binding(session, permission)
        result = []
        for identifier in self.ownership.identifiers(binding):
            config = await self.transport.get(native_id(identifier))
            self._check(session, permission, binding)
            if not self.ownership.owns(identifier, binding, config):
                continue
            enabled = await self.transport.enabled(native_id(identifier))
            self._check(session, permission, binding)
            if not self.ownership.owns(identifier, binding, config):
                continue
            name = config.get("alias")
            result.append({"scenario_id": identifier,
                           "name": name[:100] if isinstance(name, str) else "",
                           "enabled": enabled if type(enabled) is bool else None,
                           "execution_available": False})
        return result

    async def get(self, session, identifier):
        binding, config = await self._owned(session, "scenario.read", identifier)
        try:
            spec = logical_spec(config, identifier, lambda field: self.resolver(binding, field))
        except InvalidScenario:
            spec = None
        enabled = await self.transport.enabled(native_id(identifier))
        self._check(session, "scenario.read", binding)
        if not self.ownership.owns(identifier, binding, config):
            raise SessionError("Scenario unavailable")
        return {"scenario_id": identifier, "supported": spec is not None, "spec": spec,
                "enabled": enabled if type(enabled) is bool else None,
                "execution_available": False}

    async def copy(self, session, identifier, name):
        binding, config = await self._owned(session, "scenario.read", identifier)
        self._check(session, "scenario.create", binding)
        spec = logical_spec(config, identifier, lambda field: self.resolver(binding, field))
        spec["name"] = name
        return await self._create(session, spec, binding, copying=True)

    async def create(self, session, spec):
        binding = self._binding(session, "scenario.create")
        return await self._create(session, spec, binding)

    async def _create(self, session, spec, binding, *, copying=False):
        permission = "scenario.create"

        def check():
            self._check(session, permission, binding)
            if copying:
                self._check(session, "scenario.read", binding)

        check()
        # Validate before reserving; reserve performs the authoritative limit
        # including pending objects, under the metadata store lock.
        validate_scenario(spec, 0)
        from uuid import uuid4
        compile_native(spec, str(uuid4()), 0,
                       lambda field: self.resolver(binding, field))
        identifier = await self.ownership.reserve(binding)
        check()
        config = compile_native(spec, identifier, 0,
                                lambda field: self.resolver(binding, field))
        # Never upsert an existing ID, even in the improbable event of collision.
        if await self.transport.get(native_id(identifier)) is not None:
            raise OwnershipError("Native identifier already present")
        check()
        await self.transport.create(native_id(identifier), config)
        check()
        saved = await self.transport.get(native_id(identifier))
        check()
        if saved != config:
            raise OwnershipError("Native creation not verified")
        enabled = await self.transport.enabled(native_id(identifier))
        check()
        if enabled is not False:
            raise OwnershipError("Disabled creation not verified")
        await self.ownership.acknowledge_created(identifier, binding, saved)
        check()
        return {"scenario_id": identifier, "enabled": False}

    async def delete(self, session, identifier):
        permission = "scenario.delete"
        binding, config = await self._owned(session, permission, identifier)
        # Tombstone before native DELETE. If deletion is uncertain, it cannot
        # regain ownership. No retries and no write outside native HA.
        await self.ownership.revoke(identifier, binding)
        self._check(session, permission, binding)
        await self.transport.delete(native_id(identifier))
        self._check(session, permission, binding)
        return {"scenario_id": identifier, "deleted": True}

    async def control(self, session, identifier, enabled):
        permission = "scenario.control"
        if type(enabled) is not bool:
            raise ValueError("Invalid enabled state")
        binding, config = await self._owned(session, permission, identifier)
        # Enable is not ready: initial_state persists in native config and the
        # protected execution path is not yet verified. Disable is safe.
        if enabled:
            raise OwnershipError("Enable unavailable")
        self._check(session, permission, binding)
        await self.transport.turn_off(native_id(identifier))
        self._check(session, permission, binding)
        return {"scenario_id": identifier, "enabled": False}
