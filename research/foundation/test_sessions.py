"""Real P-256 signatures and synthetic sessions. No network endpoint."""
import asyncio
import unittest
from unittest.mock import AsyncMock
from uuid import uuid4

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from custom_components.rak_ha.security_store import SecurityStore, generate
from custom_components.rak_ha.sessions import ConnectionSession, SessionError, auth_message


class SessionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.store = SecurityStore.__new__(SecurityStore)
        self.store.lock = asyncio.Lock()
        self.store._data = generate()
        self.store._save = AsyncMock()
        self.private = ec.generate_private_key(ec.SECP256R1())
        pem = self.private.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
        self.client = await self.store.async_register("car-a", pem.decode("ascii"), ["vehicle.read"])
        self.now = 100
        self.bound = True

    def session(self):
        return ConnectionSession(self.store, lambda entry: self.bound and entry == "car-a",
                                 lambda: self.now)

    def sign(self, challenge, key=None):
        return (key or self.private).sign(auth_message(**challenge), ec.ECDSA(hashes.SHA256()))

    def login(self, session):
        session.authenticate(self.sign(session.challenge(self.client)))

    async def test_access_and_scope(self):
        s = self.session()
        self.assertFalse(s.permits("vehicle.read"))
        self.login(s)
        self.assertEqual(s.authorized_entry("vehicle.read"), "car-a")
        self.assertFalse(s.permits("vehicle.location"))
        self.assertFalse(s.permits("command.start"))
        self.assertFalse(s.permits("unknown"))

    async def test_revocation(self):
        s = self.session()
        self.login(s)
        await self.store.async_revoke(self.client, "car-a")
        self.assertFalse(s.permits("vehicle.read"))
        with self.assertRaises(SessionError):
            self.login(s)

    async def test_wrong_key_and_consumed_nonce(self):
        s = self.session()
        c = s.challenge(self.client)
        with self.assertRaises(SessionError):
            s.authenticate(self.sign(c, ec.generate_private_key(ec.SECP256R1())))
        with self.assertRaises(SessionError):
            s.authenticate(self.sign(c))

    async def test_cross_connection_replay(self):
        first, second = self.session(), self.session()
        c = first.challenge(self.client)
        second.challenge(self.client)
        with self.assertRaises(SessionError):
            second.authenticate(self.sign(c))
        first.authenticate(self.sign(c))
        with self.assertRaises(SessionError):
            first.authenticate(self.sign(c))

    async def test_challenge_expiry(self):
        s = self.session()
        c = s.challenge(self.client)
        self.now += 30
        with self.assertRaises(SessionError):
            s.authenticate(self.sign(c))

    async def test_session_expiry_and_renewal(self):
        s = self.session()
        self.login(s)
        self.now += 900
        self.assertFalse(s.permits("vehicle.read"))
        self.login(s)
        self.assertTrue(s.permits("vehicle.read"))

    async def test_close_and_binding_change(self):
        s = self.session()
        self.login(s)
        self.bound = False
        self.assertFalse(s.permits("vehicle.read"))
        s.close()
        self.bound = True
        with self.assertRaises(SessionError):
            self.login(s)

    async def test_entry_reload_never_resurrects_session(self):
        token = object()
        s = ConnectionSession(self.store, lambda entry: True, lambda: self.now,
                              generation=lambda entry: token)
        self.login(s)
        self.assertTrue(s.permits("vehicle.read"))
        # No request between unload and reload: check a fresh generation.
        token = object()
        self.assertFalse(s.permits("vehicle.read"))
        with self.assertRaises(SessionError):
            s.capabilities()
        self.login(s)
        self.assertTrue(s.permits("vehicle.read"))

    async def test_binding_loss_requires_new_proof(self):
        s = self.session()
        self.login(s)
        self.bound = False
        self.assertFalse(s.permits("vehicle.read"))
        self.bound = True
        self.assertFalse(s.permits("vehicle.read"))

    async def test_unknown_client(self):
        s = self.session()
        c = s.challenge(str(uuid4()))
        with self.assertRaises(SessionError):
            s.authenticate(self.sign(c))

    async def test_storage_unavailable(self):
        s = self.session()
        self.login(s)
        self.store._data = None
        self.assertFalse(s.permits("vehicle.read"))
        with self.assertRaises(SessionError):
            s.challenge(self.client)

if __name__ == "__main__":
    unittest.main(verbosity=2)
