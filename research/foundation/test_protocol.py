"""Strict operation dispatcher with synthetic key authentication and permissions."""
import asyncio
import base64
import json
import ssl
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from custom_components.rak_ha.pairing import Pairing, proof_message, b64
from custom_components.rak_ha.security_store import SecurityStore, generate, PERMISSIONS
from custom_components.rak_ha.sessions import auth_message
from custom_components.rak_ha.protocol import Protocol, decode_request, ProtocolError


class ProtocolTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.store = SecurityStore.__new__(SecurityStore)
        self.store.lock = asyncio.Lock()
        self.store._data = generate()
        self.store._save = AsyncMock()
        self.binding = lambda entry: entry == "car-a"
        self.pairing = Pairing(self.store, self.binding)
        self.private = ec.generate_private_key(ec.SECP256R1())
        self.public = self.private.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
        self.protocol = None

    async def asyncTearDown(self):
        if self.protocol is not None:
            self.protocol.close()

    async def connect(self, qr):
        if self.protocol is not None:
            self.protocol.close()
        self.assertEqual(qr["pairing_version"], 2)
        self.protocol = Protocol(self.pairing, self.store, self.binding)
        self.rid = 0

    async def call(self, op, **args):
        self.rid += 1
        response = await self.protocol.dispatch(json.dumps({"id": self.rid, "op": op, **args}).encode("utf-8"))
        self.assertEqual(response["id"], self.rid)
        return response

    def sign(self, value):
        return b64(self.private.sign(value, ec.ECDSA(hashes.SHA256())))

    async def login(self, client):
        challenge = (await self.call("auth.challenge", client_id=client))["result"]
        return await self.call("auth.prove", signature=self.sign(auth_message(**challenge)))

    async def test_full_pair_reconnect_and_revoke(self):
        qr = await self.pairing.issue("car-a", "https://192.168.0.2:8443",
                                      permissions=["vehicle.read"])
        await self.connect(qr)
        self.assertFalse((await self.call("capabilities"))["ok"])
        self.assertFalse((await self.call("vehicle.refresh"))["ok"])
        begin = (await self.call("pair.begin", invitation_id=qr["invitation_id"],
                                invitation=qr["invitation"], public_key=b64(self.public)))["result"]
        channel = base64.urlsafe_b64decode(begin["channel"] + "=" * (-len(begin["channel"]) % 4))
        sig = self.sign(proof_message(qr["server_id"], qr["invitation_id"], begin["challenge"],
                                      channel, self.public))
        proof = (await self.call("pair.prove", invitation_id=qr["invitation_id"],
                                 signature=sig))["result"]
        client = proof["client_id"]
        self.assertTrue(proof["approval_required"])
        self.assertFalse((await self.login(client))["ok"])
        self.store._save.assert_not_awaited()
        # The phone may disconnect before the administrator confirms.
        self.protocol.close()
        self.assertEqual(await self.pairing.approve(qr["invitation_id"], "car-a", proof["code"]), client)
        await self.connect(qr)
        self.assertTrue((await self.login(client))["ok"])
        caps = (await self.call("capabilities"))["result"]
        self.assertEqual(caps["permissions"], ["vehicle.read"])
        self.assertFalse(caps["commands_available"])
        self.assertFalse(caps["vehicle_data_available"])
        self.assertFalse(caps["vehicle_refresh_available"])
        self.assertIs(caps["vehicle_refresh_resets_idle"], False)
        self.assertEqual((await self.call("vehicle.refresh"))["result"], {"status": "unavailable"})
        refresh = SimpleNamespace(available=Mock(return_value=True), request=AsyncMock(return_value="accepted"))
        self.protocol.vehicle_refresh = refresh
        old = (await self.call("capabilities"))["result"]
        self.assertIs(old["vehicle_refresh_available"], True)
        self.assertIs(old["vehicle_refresh_resets_idle"], False)
        refresh.resets_idle = Mock(return_value=True)
        self.assertIs((await self.call("capabilities"))["result"]["vehicle_refresh_resets_idle"], True)
        refresh.resets_idle.assert_called_once_with(self.protocol.session)
        self.assertEqual((await self.call("vehicle.refresh"))["result"], {"status": "accepted"})
        refresh.request.assert_awaited_once_with(self.protocol.session)
        await self.store.async_change_permissions(client, "car-a", [])
        caps = (await self.call("capabilities"))["result"]
        self.assertEqual(caps["permissions"], [])
        self.assertFalse(caps["vehicle_refresh_available"])
        self.assertIs(caps["vehicle_refresh_resets_idle"], False)
        self.assertFalse((await self.call("vehicle.refresh"))["ok"])
        refresh.request.assert_awaited_once()
        await self.store.async_revoke(client, "car-a")
        self.assertFalse((await self.call("capabilities"))["ok"])
        self.assertFalse((await self.login(client))["ok"])

    async def test_extended_catalog_requires_read_and_separate_location(self):
        from unittest.mock import Mock
        qr = await self.pairing.issue("car-a", "https://192.168.0.2:8443",
                                      permissions=["vehicle.read", "vehicle.location"])
        await self.connect(qr)
        self.protocol.telemetry = Mock()
        self.protocol.telemetry.extended_snapshot.return_value = {"fields": {}, "sensors": [], "sensor_catalog_version": 1}
        self.assertFalse((await self.call("vehicle.state_extended"))["ok"])
        self.protocol.telemetry.extended_snapshot.assert_not_called()
        begin = (await self.call("pair.begin", invitation_id=qr["invitation_id"],
                                invitation=qr["invitation"], public_key=b64(self.public)))["result"]
        channel = base64.urlsafe_b64decode(begin["channel"] + "=" * (-len(begin["channel"]) % 4))
        sig = self.sign(proof_message(qr["server_id"], qr["invitation_id"], begin["challenge"],
                                      channel, self.public))
        proof = (await self.call("pair.prove", invitation_id=qr["invitation_id"], signature=sig))["result"]
        client = proof["client_id"]
        await self.pairing.approve(qr["invitation_id"], "car-a", proof["code"])
        self.assertTrue((await self.login(client))["ok"])
        self.assertTrue((await self.call("vehicle.state_extended"))["ok"])
        self.protocol.telemetry.extended_snapshot.assert_called_with("car-a", location_allowed=True)
        await self.store.async_change_permissions(client, "car-a", ["vehicle.read"])
        self.assertTrue((await self.call("vehicle.state_extended"))["ok"])
        self.protocol.telemetry.extended_snapshot.assert_called_with("car-a", location_allowed=False)
        await self.store.async_change_permissions(client, "car-a", ["vehicle.location"])
        self.assertFalse((await self.call("vehicle.state_extended"))["ok"])

    async def test_unknown_operation_closes(self):
        qr = await self.pairing.issue("car-a", "https://192.168.0.2:8443")
        await self.connect(qr)
        with self.assertRaises(ProtocolError):
            await self.protocol.dispatch(b'{"id":1,"op":"call_service"}')

    async def test_no_ha_lifecycle_operations_even_with_all_grants(self):
        qr = await self.pairing.issue("car-a", "https://192.168.0.2:8443",
                                      permissions=sorted(PERMISSIONS))
        await self.connect(qr)
        begin = (await self.call("pair.begin", invitation_id=qr["invitation_id"],
                                invitation=qr["invitation"], public_key=b64(self.public)))["result"]
        channel = base64.urlsafe_b64decode(begin["channel"] + "=" * (-len(begin["channel"]) % 4))
        sig = self.sign(proof_message(qr["server_id"], qr["invitation_id"], begin["challenge"],
                                      channel, self.public))
        proof = (await self.call("pair.prove", invitation_id=qr["invitation_id"],
                                 signature=sig))["result"]
        client = proof["client_id"]
        await self.pairing.approve(qr["invitation_id"], "car-a", proof["code"])
        self.assertTrue((await self.login(client))["ok"])
        self.assertEqual((await self.call("capabilities"))["result"]["permissions"], sorted(PERMISSIONS))
        for op in ("homeassistant.restart", "homeassistant.stop", "ha.restart",
                   "system.restart", "host.reboot", "call_service"):
            with self.assertRaises(ProtocolError):
                decode_request(json.dumps({"id": 1, "op": op}).encode("ascii"))
        with self.assertRaises(ProtocolError):
            await self.protocol.dispatch(b'{"id":99,"op":"homeassistant.restart"}')


    async def test_refresh_operation_has_no_target_arguments(self):
        raw = b'{"id":1,"op":"vehicle.refresh"}'
        self.assertEqual(decode_request(raw), {"id": 1, "op": "vehicle.refresh"})
        for key in ("entry_id", "device_id", "entity_id", "service", "provider", "scope"):
            with self.assertRaises(ProtocolError):
                decode_request(json.dumps({"id": 1, "op": "vehicle.refresh", key: "foreign"}).encode("ascii"))

    async def test_refresh_replay_is_not_resent(self):
        refresh = SimpleNamespace(request=AsyncMock(return_value="accepted"))
        gateway = Protocol(self.pairing, self.store, self.binding, vehicle_refresh=refresh)
        gateway.session = Mock()
        raw = b'{"id":1,"op":"vehicle.refresh"}'
        self.assertEqual((await gateway.dispatch(raw))["result"], {"status": "accepted"})
        with self.assertRaises(ProtocolError):
            await gateway.dispatch(raw)
        refresh.request.assert_awaited_once()

    async def test_duplicate_fields_and_extra_fields(self):
        for raw in (b'{"id":1,"id":2,"op":"capabilities"}',
                    b'{"id":true,"op":"capabilities"}',
                    b'{"id":1,"op":"capabilities","entry_id":"car-b"}',
                    b'{"id":1,"op":"auth.challenge","client_id":NaN}'):
            with self.assertRaises(ProtocolError):
                decode_request(raw)


if __name__ == "__main__":
    unittest.main(verbosity=2)
