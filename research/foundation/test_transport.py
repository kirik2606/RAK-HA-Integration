"""Real loopback aiohttp WebSocket and native QR schema; no HA route or car."""
import asyncio
import json
import ssl
import struct
import unittest

from aiohttp import ClientSession, web
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from custom_components.rak_ha.security_store import generate
from custom_components.rak_ha.transport import (
    Tunnel, server_context, MAX_MESSAGE, MAX_FRAME, WS_MAX_MSG_SIZE, TransportError,
)
from custom_components.rak_ha.qr_form import invitation_schema
from homeassistant.helpers import config_validation as cv
import probatio


class TransportTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.identity = generate()
        self.context, self.pem = server_context(self.identity["private_key"])
        self.completed = asyncio.Event()
        self.errors = []
        self.received = []

        async def handler(request):
            ws = web.WebSocketResponse(max_msg_size=WS_MAX_MSG_SIZE, compress=False)
            await ws.prepare(request)
            try:
                tunnel = Tunnel(ws, self.context)
                await tunnel.handshake()
                data = await tunnel.receive()
                self.received.append(data)
                await tunnel.send(data)
            except (TransportError, ssl.SSLError, TimeoutError, ConnectionError) as error:
                self.errors.append(type(error).__name__)
            finally:
                await ws.close()
                self.completed.set()
            return ws

        app = web.Application()
        app.router.add_get("/lab", handler)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        self.url = "ws://127.0.0.1:%s/lab" % self.runner.addresses[0][1]
        self.client = ClientSession()

    async def asyncTearDown(self):
        await self.client.close()
        await self.runner.cleanup()

    def trust(self, trusted=True):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.minimum_version = context.maximum_version = ssl.TLSVersion.TLSv1_3
        if trusted:
            context.load_verify_locations(cadata=self.pem.decode("ascii"))
        return context

    async def test_roundtrip(self):
        async with self.client.ws_connect(self.url, compress=0, max_msg_size=WS_MAX_MSG_SIZE) as ws:
            tunnel = Tunnel(ws, self.trust(), server=False)
            with self.assertRaises(TransportError):
                await tunnel.send(b"premature")
            await tunnel.handshake()
            peer = x509.load_der_x509_certificate(tunnel.tls.getpeercert(binary_form=True))
            expected = serialization.load_pem_private_key(
                self.identity["private_key"].encode("ascii"), None).public_key()
            self.assertEqual(peer.public_key().public_numbers(), expected.public_numbers())
            payload = b"x" * MAX_MESSAGE
            await tunnel.send(payload)
            self.assertEqual(await tunnel.receive(), payload)
        await asyncio.wait_for(self.completed.wait(), 5)
        self.assertEqual(self.received, [payload])
        self.assertEqual(self.errors, [])

    async def test_untrusted_certificate(self):
        async with self.client.ws_connect(self.url) as ws:
            tunnel = Tunnel(ws, self.trust(False), server=False)
            with self.assertRaises(ssl.SSLCertVerificationError):
                await tunnel.handshake()
        await asyncio.wait_for(self.completed.wait(), 5)
        self.assertEqual(self.received, [])

    async def test_plaintext(self):
        async with self.client.ws_connect(self.url) as ws:
            await ws.send_bytes(b"plaintext")
            await ws.receive()
        await asyncio.wait_for(self.completed.wait(), 5)
        self.assertEqual(self.received, [])
        self.assertTrue(self.errors)

    async def test_oversize_plaintext_message(self):
        async with self.client.ws_connect(self.url) as ws:
            tunnel = Tunnel(ws, self.trust(), server=False)
            await tunnel.handshake()
            await tunnel._bounded(lambda: tunnel._perform(
                lambda: tunnel.tls.write(struct.pack("!I", MAX_MESSAGE + 1))))
            await ws.receive()
        await asyncio.wait_for(self.completed.wait(), 5)
        self.assertEqual(self.received, [])
        self.assertIn("TransportError", self.errors)

    async def test_reissued_certificate_same_key(self):
        _, pem2 = server_context(self.identity["private_key"])
        first = x509.load_pem_x509_certificate(self.pem)
        second = x509.load_pem_x509_certificate(pem2)
        self.assertEqual(first.public_key().public_numbers(), second.public_key().public_numbers())


class QRTests(unittest.TestCase):
    def test_native_selector_serialization(self):
        payload = {"pairing_version": 1, "invitation": "synthetic-only"}
        fields = probatio.to_field_list(invitation_schema(payload),
                                       custom_serializer=cv.custom_serializer)
        qr = fields[0]["selector"]["qr_code"]
        self.assertEqual(json.loads(qr["data"]), payload)
        self.assertEqual(qr["scale"], 6)
        self.assertEqual(qr["error_correction_level"], "medium")


if __name__ == "__main__":
    unittest.main(verbosity=2)
