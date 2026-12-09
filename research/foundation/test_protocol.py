"""Real inner TLS over loopback, experimental request protocol, synthetic store."""
import asyncio
import base64
import json
import ssl
import unittest
from unittest.mock import AsyncMock

from aiohttp import ClientSession, web
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from custom_components.rak_ha.pairing import Pairing, proof_message, b64
from custom_components.rak_ha.security_store import SecurityStore, generate, PERMISSIONS
from custom_components.rak_ha.sessions import auth_message
from custom_components.rak_ha.transport import Tunnel, server_context, WS_MAX_MSG_SIZE, TransportError
from custom_components.rak_ha.protocol import serve_encrypted, decode_request, ProtocolError


class ProtocolTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.store = SecurityStore.__new__(SecurityStore)
        self.store.lock = asyncio.Lock()
        self.store._data = generate()
        self.store._save = AsyncMock()
        self.binding = lambda entry: entry == "car-a"
        self.pairing = Pairing(self.store, self.binding)
        self.context, self.pem = server_context(self.store._data["private_key"])
        self.private = ec.generate_private_key(ec.SECP256R1())
        self.public = self.private.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
        self.errors = []

        async def handler(request):
            ws = web.WebSocketResponse(max_msg_size=WS_MAX_MSG_SIZE, compress=False)
            await ws.prepare(request)
            try:
                await serve_encrypted(Tunnel(ws, self.context), self.pairing, self.store, self.binding)
            except (ProtocolError, TransportError, ssl.SSLError, TimeoutError) as error:
                self.errors.append(type(error).__name__)
            finally:
                await ws.close()
            return ws

        app = web.Application()
        app.router.add_get("/lab", handler)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        self.url = "ws://127.0.0.1:%s/lab" % self.runner.addresses[0][1]
        self.http = ClientSession()
        self.ws = None

    async def asyncTearDown(self):
        if self.ws is not None:
            await self.ws.close()
        await self.http.close()
        await self.runner.cleanup()

    async def connect(self, qr):
        if self.ws is not None:
            await self.ws.close()
        trust = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        trust.minimum_version = trust.maximum_version = ssl.TLSVersion.TLSv1_3
        trust.load_verify_locations(cadata=self.pem.decode("ascii"))
        self.ws = await self.http.ws_connect(self.url, compress=0, max_msg_size=WS_MAX_MSG_SIZE)
        self.tunnel = Tunnel(self.ws, trust, server=False)
        await self.tunnel.handshake()
        cert = x509.load_der_x509_certificate(self.tunnel.tls.getpeercert(binary_form=True))
        der = cert.public_key().public_bytes(serialization.Encoding.DER,
                                             serialization.PublicFormat.SubjectPublicKeyInfo)
        self.assertEqual(b64(der), qr["server_public_key"])
        self.rid = 0

    async def call(self, op, **args):
        self.rid += 1
        await self.tunnel.send(json.dumps({"id": self.rid, "op": op, **args}).encode("utf-8"))
        response = json.loads(await self.tunnel.receive())
        self.assertEqual(response["id"], self.rid)
        return response

    def sign(self, value):
        return b64(self.private.sign(value, ec.ECDSA(hashes.SHA256())))

    async def login(self, client):
        challenge = (await self.call("auth.challenge", client_id=client))["result"]
        return await self.call("auth.prove", signature=self.sign(auth_message(**challenge)))

    async def test_full_pair_reconnect_and_revoke(self):
        qr = await self.pairing.issue("car-a", "http://192.0.2.1:8123",
                                      permissions=["vehicle.read"])
        await self.connect(qr)
        self.assertFalse((await self.call("capabilities"))["ok"])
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
        await self.ws.close()
        self.assertEqual(await self.pairing.approve(qr["invitation_id"], "car-a", proof["code"]), client)
        await self.connect(qr)
        self.assertTrue((await self.login(client))["ok"])
        caps = (await self.call("capabilities"))["result"]
        self.assertEqual(caps["permissions"], ["vehicle.read"])
        self.assertFalse(caps["commands_available"])
        self.assertFalse(caps["vehicle_data_available"])
        await self.store.async_change_permissions(client, "car-a", [])
        self.assertEqual((await self.call("capabilities"))["result"]["permissions"], [])
        await self.store.async_revoke(client, "car-a")
        self.assertFalse((await self.call("capabilities"))["ok"])
        self.assertFalse((await self.login(client))["ok"])

    async def test_unknown_operation_closes(self):
        qr = await self.pairing.issue("car-a", "http://192.0.2.1:8123")
        await self.connect(qr)
        await self.tunnel.send(b'{"id":1,"op":"call_service"}')
        with self.assertRaises((TransportError, ssl.SSLError)):
            await self.tunnel.receive()

    async def test_no_ha_lifecycle_operations_even_with_all_grants(self):
        qr = await self.pairing.issue("car-a", "http://192.0.2.1:8123",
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
        await self.tunnel.send(b'{"id":99,"op":"homeassistant.restart"}')
        with self.assertRaises((TransportError, ssl.SSLError)):
            await self.tunnel.receive()

    async def test_duplicate_fields_and_extra_fields(self):
        for raw in (b'{"id":1,"id":2,"op":"capabilities"}',
                    b'{"id":true,"op":"capabilities"}',
                    b'{"id":1,"op":"capabilities","entry_id":"car-b"}',
                    b'{"id":1,"op":"auth.challenge","client_id":NaN}'):
            with self.assertRaises(ProtocolError):
                decode_request(raw)


if __name__ == "__main__":
    unittest.main(verbosity=2)
