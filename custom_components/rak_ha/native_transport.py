"""Experimental native HA transport for the isolated loopback CI environment.

No production setup, persistent credential, custom YAML writer, arbitrary URL,
service or full HA lifecycle operation. A real authenticated administrator
must explicitly supply a temporary grant. The caller must enforce object
ownership and the phone's independent permissions before each operation.
"""
import asyncio
from dataclasses import dataclass
import json
from time import monotonic, time

from aiohttp import ClientSession, ClientTimeout, DummyCookieJar
from homeassistant.auth.models import TOKEN_TYPE_NORMAL
from homeassistant.helpers import entity_registry as er

from .native_scenarios import action_matches, native_id
from .scenario_ownership import OwnershipError
from .security_store import canonical_uuid

BASE = "http://127.0.0.1:8123"
CONFIG = "/api/config/automation/config/"
MAX_RESPONSE = 65536
GRANT_SECONDS = 300


@dataclass(frozen=True, slots=True)
class NativeGrant:
    entry_id: str
    admin_id: str
    refresh_id: str
    deadline: float

    @classmethod
    def from_admin(cls, hass, entry_id, user, refresh_id):
        if not user.is_active or not user.is_admin or not refresh_id:
            raise OwnershipError("Native authorization unavailable")
        grant = cls(entry_id, user.id, refresh_id, monotonic() + GRANT_SECONDS)
        grant.refresh(hass)
        return grant

    def refresh(self, hass):
        if monotonic() >= self.deadline:
            raise OwnershipError("Native authorization unavailable")
        refresh = hass.auth.async_get_refresh_token(self.refresh_id)
        if (refresh is None or refresh.user.id != self.admin_id
                or not refresh.user.is_active or not refresh.user.is_admin
                or refresh.token_type != TOKEN_TYPE_NORMAL
                or (refresh.expire_at is not None and time() >= refresh.expire_at)):
            raise OwnershipError("Native authorization unavailable")
        return refresh


def scenario_uuid(key):
    if not isinstance(key, str) or not key.startswith("rak_ha_"):
        raise OwnershipError("Native identifier unavailable")
    try:
        identifier = canonical_uuid(key.removeprefix("rak_ha_"))
    except ValueError:
        raise OwnershipError("Native identifier unavailable") from None
    if native_id(identifier) != key:
        raise OwnershipError("Native identifier unavailable")
    return identifier


class LoopbackNativeTransport:
    """Fixed native endpoints only. Internal use in disposable HA CI."""

    def __init__(self, hass, grant, live):
        self.hass = hass
        self.grant = grant
        self.live = live

    def _refresh(self):
        if not self.live():
            raise OwnershipError("Native authorization unavailable")
        return self.grant.refresh(self.hass)

    async def _request(self, method, path, *, body=None, missing=False):
        refresh = self._refresh()
        try:
            token = self.hass.auth.async_create_access_token(refresh, "127.0.0.1")
            # No redirects or environment proxy. Never return credentials.
            async with ClientSession(trust_env=False, cookie_jar=DummyCookieJar(),
                                     timeout=ClientTimeout(total=10)) as client:
                async with client.request(method, BASE + path, json=body,
                                          headers={"Authorization": "Bearer " + token},
                                          allow_redirects=False) as response:
                    if response.status == 404 and missing:
                        self._refresh()
                        return None
                    if response.status != 200:
                        raise OwnershipError("Native operation unavailable")
                    raw = bytearray()
                    async for chunk in response.content.iter_chunked(8192):
                        raw.extend(chunk)
                        if len(raw) > MAX_RESPONSE:
                            raise OwnershipError("Native response too large")
                    result = json.loads(raw)
            self._refresh()
            return result
        except OwnershipError:
            raise
        except Exception:
            raise OwnershipError("Native operation unavailable") from None

    async def get(self, key):
        scenario_uuid(key)
        result = await self._request("GET", CONFIG + key, missing=True)
        if result is not None and (type(result) is not dict or result.get("id") != key):
            raise OwnershipError("Native identifier mismatch")
        return result

    async def create(self, key, config):
        identifier = scenario_uuid(key)
        if not action_matches(config, identifier) or config.get("initial_state") is not False:
            raise OwnershipError("Native creation unavailable")
        result = await self._request("POST", CONFIG + key, body=config)
        if result != {"result": "ok"}:
            raise OwnershipError("Native creation unverified")

    async def delete(self, key):
        scenario_uuid(key)
        result = await self._request("DELETE", CONFIG + key)
        if result != {"result": "ok"}:
            raise OwnershipError("Native deletion unverified")

    def _entity(self, key):
        scenario_uuid(key)
        registry = er.async_get(self.hass)
        entity_id = registry.async_get_entity_id("automation", "automation", key)
        if entity_id is None:
            return None
        row = registry.async_get(entity_id)
        state = self.hass.states.get(entity_id)
        if (row is None or row.platform != "automation" or row.unique_id != key
                or row.disabled_by is not None or state is None
                or state.attributes.get("id") != key or state.state not in ("on", "off")):
            return None
        return state

    async def enabled(self, key):
        scenario_uuid(key)
        # Read-only bounded convergence, never retry a mutation.
        for _ in range(25):
            self._refresh()
            state = self._entity(key)
            if state is not None:
                return state.state == "on"
            await asyncio.sleep(0.2)
        raise OwnershipError("Native state unavailable")

    async def turn_off(self, key):
        self._refresh()
        state = self._entity(key)
        if state is None:
            raise OwnershipError("Native state unavailable")
        await self._request("POST", "/api/services/automation/turn_off",
                            body={"entity_id": state.entity_id})
        if await self.enabled(key) is not False:
            raise OwnershipError("Native disable unverified")
