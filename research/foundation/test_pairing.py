"""Internal pairing tests. No network, real car, administrator UI or APK."""
import asyncio
from copy import deepcopy
import unittest
from unittest.mock import AsyncMock

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from custom_components.rak_ha.pairing import Pairing, PairingError, proof_message
from custom_components.rak_ha.security_store import SecurityStore, SecurityStorageError, generate


class TestPairing(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.store = SecurityStore.__new__(SecurityStore)
        self.store.lock = asyncio.Lock()
        self.store._data = generate()
        self.store._save = AsyncMock()
        self.now = 100
        self.available = True
        self.pairing = Pairing(self.store, lambda entry: self.available and entry == "car-a", lambda: self.now)
        self.private = ec.generate_private_key(ec.SECP256R1())
        self.public = self.private.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
        self.channel = b"x" * 32

    async def issue(self):
        return await self.pairing.issue("car-a", "https://192.168.0.2:8443",
                                        "https://example.invalid", ("vehicle.read",))

    async def begin(self, qr):
        return await self.pairing.begin(qr["invitation_id"], qr["invitation"],
                                        self.public, self.channel)

    def signature(self, qr, challenge, private=None):
        return (private or self.private).sign(
            proof_message(qr["server_id"], qr["invitation_id"], challenge,
                          self.channel, self.public), ec.ECDSA(hashes.SHA256()))

    async def verified(self):
        qr = await self.issue()
        challenge = await self.begin(qr)
        code = await self.pairing.prove(qr["invitation_id"], self.signature(qr, challenge), self.channel)
        return qr, code

    async def test_persistent_management_grant_is_scoped_and_revocable(self):
        admin, refresh = "a" * 32, "b" * 32
        self.assertIsNone(self.store.native_grant("car-a"))
        await self.store.async_set_native_grant("car-a", admin, refresh)
        original = self.store.native_grant("car-a")
        self.assertEqual(original[1:], (admin, refresh))
        self.assertIsNone(self.store.native_grant("car-b"))
        await self.store.async_set_native_grant("car-a", admin, refresh)
        self.assertNotEqual(original[0], self.store.native_grant("car-a")[0])
        await self.store.async_set_native_grant("car-a")
        self.assertIsNone(self.store.native_grant("car-a"))

    async def test_approval_scope_and_revocation(self):
        qr, code = await self.verified()
        self.assertEqual(self.store._data["clients"], {})
        self.store._save.assert_not_awaited()
        with self.assertRaises(PairingError):
            await self.pairing.approve(qr["invitation_id"], "car-b", code)
        client = await self.pairing.approve(qr["invitation_id"], "car-a", code)
        self.assertTrue(self.store.permits(client, "car-a", "vehicle.read"))
        self.assertFalse(self.store.permits(client, "car-b", "vehicle.read"))
        self.assertFalse(self.store.permits(client, "car-a", "vehicle.location"))
        self.assertFalse(await self.store.async_revoke(client, "car-b"))
        self.assertTrue(await self.store.async_revoke(client, "car-a"))
        self.assertFalse(self.store.permits(client, "car-a", "vehicle.read"))
        with self.assertRaises(PairingError):
            await self.pairing.approve(qr["invitation_id"], "car-a", code)

    async def test_expiry(self):
        qr = await self.issue()
        self.now += 300
        with self.assertRaises(PairingError):
            await self.begin(qr)

    async def test_wrong_signature(self):
        qr = await self.issue()
        challenge = await self.begin(qr)
        wrong = ec.generate_private_key(ec.SECP256R1())
        with self.assertRaises(PairingError):
            await self.pairing.prove(qr["invitation_id"], self.signature(qr, challenge, wrong), self.channel)
        with self.assertRaises(PairingError):
            await self.begin(qr)

    async def test_channel_and_proof_replay(self):
        qr = await self.issue()
        challenge = await self.begin(qr)
        sig = self.signature(qr, challenge)
        with self.assertRaises(PairingError):
            await self.pairing.prove(qr["invitation_id"], sig, b"y"*32)
        await self.pairing.prove(qr["invitation_id"], sig, self.channel)
        with self.assertRaises(PairingError):
            await self.pairing.prove(qr["invitation_id"], sig, self.channel)

    async def test_parallel_claim(self):
        qr = await self.issue()
        results = await asyncio.gather(self.begin(qr), self.begin(qr), return_exceptions=True)
        self.assertEqual(sum(isinstance(x, str) for x in results), 1)

    async def test_before_proof_and_bad_code(self):
        qr = await self.issue()
        with self.assertRaises(PairingError):
            await self.pairing.approve(qr["invitation_id"], "car-a", "000000")
        qr, code = await self.verified()
        with self.assertRaises(PairingError):
            await self.pairing.approve(qr["invitation_id"], "car-a", code+"x")
        self.store._save.assert_not_awaited()

    async def test_write_failure(self):
        qr, code = await self.verified()
        self.store._save.side_effect = SecurityStorageError("synthetic failure")
        with self.assertRaises(SecurityStorageError):
            await self.pairing.approve(qr["invitation_id"], "car-a", code)
        self.assertFalse(self.store.ready)
        self.assertFalse(self.store.permits("any", "car-a", "vehicle.read"))

    async def test_missing_binding(self):
        qr = await self.issue()
        self.available = False
        with self.assertRaises(PairingError):
            await self.begin(qr)

    async def test_restart_and_cancel(self):
        qr = await self.issue()
        restarted = Pairing(self.store, lambda entry: True)
        with self.assertRaises(PairingError):
            await restarted.begin(qr["invitation_id"], qr["invitation"], self.public, self.channel)
        await self.pairing.cancel_entry("car-a")
        with self.assertRaises(PairingError):
            await self.begin(qr)

    async def test_reissue_invalidates_previous(self):
        first = await self.issue()
        second = await self.issue()
        with self.assertRaises(PairingError):
            await self.begin(first)
        self.assertIsInstance(await self.begin(second), str)


if __name__ == "__main__":
    unittest.main(verbosity=2)
