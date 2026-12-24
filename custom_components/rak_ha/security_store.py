"""Persistent identity and deny-by-default permission schema.

Internal registration and revocation only; no external endpoints.
"""
from asyncio import Lock
from copy import deepcopy
from pathlib import Path
import re
from uuid import UUID, uuid4

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from homeassistant.core import CoreState
from homeassistant.helpers.storage import Store

from .const import DOMAIN
from .durability import read_private, strict_json, inspect_store, ensure_anchor, save_checked

KEY = "rak_ha.security"
VERSION = 1
MARKER = "security_server_id"
PERMISSIONS = frozenset({
    "vehicle.read", "vehicle.history", "vehicle.events", "vehicle.location",
    "command.guard_on", "command.guard_off", "command.start", "command.stop",
    "command.autolaunch_extend", "command.trunk_open", "command.search_on",
    "command.search_off", "command.heater_on", "command.heater_off",
    "command.trunk_close", "command.heater_extend", "command.preheat_on", "command.preheat_off", "command.fan_on", "command.fan_off", "command.video_on", "command.video_off", "command.comfort_on", "command.comfort_off", "command.alarm_on", "command.alarm_off",
    "command.siren_on", "command.siren_off", "command.autolaunch_combined",
    "scenario.read", "scenario.create", "scenario.delete", "scenario.control",
})


class SecurityStorageError(Exception):
    """Security state is missing, invalid or not durably saved."""


def canonical_uuid(value):
    if not isinstance(value, str) or str(UUID(value)) != value:
        raise ValueError("invalid identifier")
    return value


def validate(data):
    """Strictly validate the initial schema; reject unknown versions/fields."""
    try:
        base = {"server_id", "private_key", "clients"}
        if not isinstance(data, dict) or set(data) not in (base, base | {"native_grants"}):
            raise ValueError
        grants = data.get("native_grants", {})
        if type(grants) is not dict:
            raise ValueError
        for entry_id, row in grants.items():
            if (not isinstance(entry_id, str) or not 1 <= len(entry_id) <= 128
                    or type(row) is not dict or set(row) != {"grant_id", "admin_id", "refresh_id"}):
                raise ValueError
            canonical_uuid(row["grant_id"])
            if any(not isinstance(row[k], str) or not re.fullmatch(r"[a-f0-9]{32}", row[k])
                   for k in ("admin_id", "refresh_id")):
                raise ValueError
        canonical_uuid(data["server_id"])
        private = serialization.load_pem_private_key(data["private_key"].encode("ascii"), password=None)
        if not isinstance(private, ec.EllipticCurvePrivateKey) or not isinstance(private.curve, ec.SECP256R1):
            raise ValueError
        if not isinstance(data["clients"], dict):
            raise ValueError
        keys = set()
        for client_id, client in data["clients"].items():
            canonical_uuid(client_id)
            if set(client) != {"entry_id", "public_key", "permissions", "revoked"}:
                raise ValueError
            if not isinstance(client["entry_id"], str) or not client["entry_id"]:
                raise ValueError
            public = serialization.load_pem_public_key(client["public_key"].encode("ascii"))
            if not isinstance(public, ec.EllipticCurvePublicKey) or not isinstance(public.curve, ec.SECP256R1):
                raise ValueError
            fingerprint = public.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
            if fingerprint in keys:
                raise ValueError
            keys.add(fingerprint)
            permissions = client["permissions"]
            if (not isinstance(permissions, list)
                    or any(not isinstance(p, str) or p not in PERMISSIONS for p in permissions)
                    or len(set(permissions)) != len(permissions)
                    or type(client["revoked"]) is not bool):
                raise ValueError
    except Exception:
        raise SecurityStorageError("Invalid security state") from None


def read_envelope(path):
    """Read only: do not let an invalid file become a new identity."""
    path = Path(path)
    try:
        raw = read_private(path, 1024 * 1024)
    except FileNotFoundError:
        if path.is_symlink() or any(path.parent.glob(path.name + ".corrupt.*")):
            raise SecurityStorageError("Private store requires recovery") from None
        return None
    except (OSError, ValueError):
        raise SecurityStorageError("Private store requires recovery") from None
    try:
        envelope = strict_json(raw)
        if (envelope["key"] != KEY or type(envelope["version"]) is not int
                or envelope["version"] != VERSION
                or type(envelope.get("minor_version", 1)) is not int
                or envelope.get("minor_version", 1) != 1):
            raise ValueError
        validate(envelope["data"])
        return envelope["data"]
    except Exception:
        raise SecurityStorageError("Security state requires recovery") from None


def generate():
    key = ec.generate_private_key(ec.SECP256R1())
    return {
        "server_id": str(uuid4()),
        "private_key": key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption()).decode("ascii"),
        "clients": {},
        "native_grants": {},
    }


class SecurityStore:
    """One HA-wide store. All writes serialized; no secrets in config entries."""

    # While an atomic store write is pending, no old data is authoritative.
    # This marker distinguishes retryable contention from failed durability.
    writing = False

    def __init__(self, hass):
        self.hass = hass
        self.store = Store(hass, VERSION, KEY, private=True, atomic_writes=True)
        self.lock = Lock()
        self._data = None

    async def async_initialize(self):
        async with self.lock:
            self._read_epochs().clear()
            self._data = None
            try:
                disk = await self.hass.async_add_executor_job(inspect_store, self.store.path, read_envelope)
                markers = [
                    entry.data[MARKER] for entry in self.hass.config_entries.async_entries(DOMAIN)
                    if MARKER in entry.data
                ]
                if disk is None:
                    if markers:
                        raise SecurityStorageError("Existing identity is missing")
                    data = await self.hass.async_add_executor_job(generate)
                    await self._save(data)
                    disk = data
                if any(marker != disk["server_id"] for marker in markers):
                    raise SecurityStorageError("Server identity mismatch")
                await self.hass.async_add_executor_job(ensure_anchor, self.store.path, disk["server_id"])
                self._data = deepcopy(disk)
                return disk["server_id"]
            except SecurityStorageError:
                raise
            except Exception:
                raise SecurityStorageError("Cannot load security state") from None

    async def _save(self, data):
        if self.hass.state is CoreState.stopping:
            raise SecurityStorageError("Home Assistant is stopping")
        validate(data)
        try:
            await save_checked(self.hass, self.store, data, read_envelope)
        except Exception:
            raise SecurityStorageError("Private store write requires recovery") from None

    @property
    def ready(self):
        return self._data is not None

    def _read_epochs(self):
        # Ephemeral: queued reads never survive a restart or reinitialization.
        if not hasattr(self, "_vehicle_read_epochs"):
            self._vehicle_read_epochs = {}
        return self._vehicle_read_epochs

    def read_epoch(self, client_id):
        return self._read_epochs().setdefault(client_id, object())

    def permits(self, client_id, entry_id, permission):
        """Internal authorization predicate, currently no registered clients."""
        if self._data is None or permission not in PERMISSIONS:
            return False
        client = self._data["clients"].get(client_id)
        return bool(client and not client["revoked"] and client["entry_id"] == entry_id
                    and permission in client["permissions"])

    def identity(self):
        if self._data is None:
            raise SecurityStorageError("Security state unavailable")
        key = serialization.load_pem_private_key(
            self._data["private_key"].encode("ascii"), password=None)
        return self._data["server_id"], key.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)

    async def async_register(self, entry_id, public_key, permissions, *, client_id=None):
        """Trusted internal caller only, after explicit administrator approval."""
        async with self.lock:
            if self._data is None:
                raise SecurityStorageError("Security state unavailable")
            data = deepcopy(self._data)
            client_id = str(uuid4()) if client_id is None else canonical_uuid(client_id)
            if client_id in data["clients"]:
                raise SecurityStorageError("Client identity already exists")
            data["clients"][client_id] = {
                "entry_id": entry_id, "public_key": public_key,
                "permissions": sorted(permissions), "revoked": False,
            }
            validate(data)
            await self._commit(data)
            return client_id

    async def async_revoke(self, client_id, entry_id):
        """Revocation is scoped to the original vehicle binding."""
        async with self.lock:
            if self._data is None:
                raise SecurityStorageError("Security state unavailable")
            client = self._data["clients"].get(client_id)
            if client is None or client["entry_id"] != entry_id:
                return False
            if client["revoked"]:
                return True
            data = deepcopy(self._data)
            self._read_epochs().pop(client_id, None)
            data["clients"][client_id]["revoked"] = True
            await self._commit(data)
            return True

    async def _commit(self, data):
        # Deny access while writing; any write failure/cancellation leaves
        # this instance unavailable rather than trusting stale permissions.
        self.writing = True
        self._data = None
        try:
            await self._save(data)
            self._data = deepcopy(data)
        finally:
            self.writing = False

    async def async_tls_context(self, addresses=()):
        """Create a TLS context for the persisted key; never export the key."""
        from .tls_identity import server_context

        async with self.lock:
            if self._data is None:
                raise SecurityStorageError("Security state unavailable")
            return await self.hass.async_add_executor_job(
                server_context, self._data["private_key"], tuple(addresses))

    def client_identity(self, client_id):
        """Return the public key and immutable binding of a non-revoked client."""
        if self._data is None:
            return None
        client = self._data["clients"].get(client_id)
        if client is None or client["revoked"]:
            return None
        return client["entry_id"], client["public_key"]

    def list_clients(self, entry_id):
        """Only active clients in the selected binding; never return keys."""
        if self._data is None:
            raise SecurityStorageError("Security state unavailable")
        return {
            client_id: tuple(client["permissions"])
            for client_id, client in self._data["clients"].items()
            if client["entry_id"] == entry_id and not client["revoked"]
        }

    def native_grant(self, entry_id):
        """Private HA-session reference, never returned to a phone."""
        if self._data is None:
            return None
        row = self._data.get("native_grants", {}).get(entry_id)
        return (row["grant_id"], row["admin_id"], row["refresh_id"]) if row else None

    async def async_set_native_grant(self, entry_id, admin_id=None, refresh_id=None):
        """Persist/revoke explicit delegation; no HA token material stored."""
        async with self.lock:
            if self._data is None:
                raise SecurityStorageError("Security state unavailable")
            data = deepcopy(self._data)
            grants = data.setdefault("native_grants", {})
            if admin_id is None and refresh_id is None:
                if entry_id not in grants:
                    return
                del grants[entry_id]
            else:
                grants[entry_id] = {"grant_id": str(uuid4()), "admin_id": admin_id,
                                    "refresh_id": refresh_id}
            validate(data)
            await self._commit(data)

    async def async_rotate_key(self):
        """Trusted recovery operation: preserve identity and revoke all clients."""
        async with self.lock:
            if self._data is None:
                raise SecurityStorageError("Security state unavailable")
            data = deepcopy(self._data)
            key = ec.generate_private_key(ec.SECP256R1())
            data["private_key"] = key.private_bytes(
                serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption()).decode("ascii")
            self._read_epochs().clear()
            for client in data["clients"].values():
                client["revoked"] = True
            # Service authorization is independent of the rotated pairing key.
            # Revoked phones cannot use it, and the recovery hold remains active.
            await self._commit(data)

    async def async_change_permissions(self, client_id, entry_id, permissions):
        """Internal administrator operation. Revoked clients cannot be restored."""
        async with self.lock:
            if self._data is None:
                raise SecurityStorageError("Security state unavailable")
            client = self._data["clients"].get(client_id)
            if client is None or client["entry_id"] != entry_id or client["revoked"]:
                return False
            data = deepcopy(self._data)
            grants = sorted(permissions)
            data["clients"][client_id]["permissions"] = grants
            validate(data)
            if "vehicle.read" not in grants:
                self._read_epochs().pop(client_id, None)
            await self._commit(data)
            return True
