"""Internal pairing state machine; not a network protocol or HA admin UI.

All entry/permission choices originate from the trusted administrator.
The channel value must be supplied by the future authenticated transport,
never accepted as an arbitrary client field. No endpoint calls this yet.
"""
from asyncio import Lock
from base64 import urlsafe_b64encode
from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
from hashlib import sha256
from hmac import compare_digest
import json
import secrets
from time import monotonic
from uuid import uuid4

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from .addresses import valid_address
from .security_store import PERMISSIONS

TTL = 300
MAX_PENDING = 32


class PairingError(Exception):
    """Generic refusal, without secret material."""


def b64(value):
    return urlsafe_b64encode(value).decode("ascii").rstrip("=")


def proof_message(server_id, invitation_id, challenge, channel, public_der):
    """Experimental transcript; freeze wire format only after transport tests."""
    return json.dumps(
        ["RAK-HA-pairing-lab-v1", server_id, invitation_id, challenge,
         b64(channel), b64(sha256(public_der).digest())],
        separators=(",", ":"), ensure_ascii=True,
    ).encode("ascii")


@dataclass(slots=True)
class Invitation:
    entry_id: str
    permissions: frozenset
    digest: bytes
    deadline: float
    server_id: str
    public_key: str | None = None
    public_der: bytes | None = None
    challenge: str | None = None
    channel: bytes | None = None
    verified: bool = False
    code: str | None = None
    client_id: str | None = None


class Pairing:
    def __init__(self, store, binding_valid, clock=monotonic):
        self.store = store
        self.binding_valid = binding_valid
        self.clock = clock
        self.pending = {}
        self.lock = Lock()

    def _prune(self):
        now = self.clock()
        for key in list(self.pending):
            if self.pending[key].deadline <= now:
                del self.pending[key]

    def _get(self, key):
        self._prune()
        item = self.pending.get(key)
        if item is None or not self.store.ready or not self.binding_valid(item.entry_id):
            raise PairingError("Pairing unavailable")
        return item

    async def issue(self, entry_id, local_url, external_url="", permissions=()):
        """Only for a trusted admin UI; no route is registered."""
        async with self.lock:
            self._prune()
            if (not self.store.ready or not self.binding_valid(entry_id)
                    or not (local_url or external_url)
                    or (local_url and not valid_address(local_url, external=True))
                    or (external_url and not valid_address(external_url, external=True))
                    or not set(permissions) <= PERMISSIONS
                    or len(self.pending) >= MAX_PENDING):
                raise PairingError("Pairing unavailable")
            # At most one outstanding invitation per vehicle.
            for key, item in list(self.pending.items()):
                if item.entry_id == entry_id:
                    del self.pending[key]
            server_id, public_der = self.store.identity()
            key = str(uuid4())
            secret = secrets.token_urlsafe(32)
            self.pending[key] = Invitation(
                entry_id, frozenset(permissions), sha256(secret.encode()).digest(),
                self.clock() + TTL, server_id)
            return {
                "pairing_version": 2, "server_id": server_id,
                "server_public_key": b64(public_der),
                "local_url": local_url, "external_url": external_url,
                "invitation_id": key, "invitation": secret,
                "expires_at": (datetime.now(timezone.utc) + timedelta(seconds=TTL)).isoformat(),
            }

    async def begin(self, key, secret, public_der, channel):
        async with self.lock:
            item = self._get(key)
            if (item.challenge is not None or not isinstance(secret, str)
                    or len(secret) > 128 or not secret.isascii() or not isinstance(public_der, bytes)
                    or len(public_der) > 256 or not isinstance(channel, bytes)
                    or len(channel) != 32
                    or not compare_digest(item.digest, sha256(secret.encode()).digest())):
                raise PairingError("Pairing unavailable")
            try:
                public = serialization.load_der_public_key(public_der)
                if (not isinstance(public, ec.EllipticCurvePublicKey)
                        or not isinstance(public.curve, ec.SECP256R1)
                        or public.public_bytes(serialization.Encoding.DER,
                            serialization.PublicFormat.SubjectPublicKeyInfo) != public_der):
                    raise ValueError
            except (ValueError, TypeError):
                raise PairingError("Pairing unavailable") from None
            item.public_der = public_der
            item.public_key = public.public_bytes(
                serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode("ascii")
            item.channel = channel
            item.challenge = secrets.token_urlsafe(32)
            return item.challenge

    async def prove(self, key, signature, channel):
        async with self.lock:
            item = self._get(key)
            if (item.challenge is None or item.verified
                    or not isinstance(channel, bytes) or channel != item.channel
                    or not isinstance(signature, bytes) or len(signature) > 80):
                raise PairingError("Pairing unavailable")
            # One proof attempt. A failed signature consumes the invitation.
            try:
                public = serialization.load_der_public_key(item.public_der)
                public.verify(signature, proof_message(
                    item.server_id, key, item.challenge, channel, item.public_der),
                    ec.ECDSA(hashes.SHA256()))
            except (InvalidSignature, ValueError, TypeError):
                del self.pending[key]
                raise PairingError("Pairing unavailable") from None
            item.verified = True
            item.client_id = str(uuid4())
            item.code = f"{secrets.randbelow(1000000):06d}"
            return item.code

    async def approve(self, key, entry_id, code):
        """Trusted admin action only; compare the code shown by the phone."""
        async with self.lock:
            item = self._get(key)
            if (not item.verified or item.entry_id != entry_id
                    or not isinstance(code, str) or len(code) != 6
                    or not code.isascii() or not compare_digest(item.code, code)):
                raise PairingError("Pairing unavailable")
            del self.pending[key]
            return await self.store.async_register(
                item.entry_id, item.public_key, item.permissions, client_id=item.client_id)

    async def cancel_entry(self, entry_id):
        async with self.lock:
            for key, item in list(self.pending.items()):
                if item.entry_id == entry_id:
                    del self.pending[key]

    async def verified_client_id(self, key, channel):
        """Return the reserved ID only to the same proven connection."""
        async with self.lock:
            item = self._get(key)
            if not item.verified or item.channel != channel:
                raise PairingError("Pairing unavailable")
            return item.client_id
