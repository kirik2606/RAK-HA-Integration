"""Real standalone TLS socket, certificate pin and port lifecycle; synthetic only."""
import asyncio
import ssl
import socket
import unittest
from unittest.mock import AsyncMock, patch

from aiohttp import ClientSession, ClientConnectorCertificateError, web
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from custom_components.rak_ha.https_listener import LocalHttps, choose_socket, PORTS
from custom_components.rak_ha.security_store import generate
from custom_components.rak_ha.tls_identity import server_context


class TestListener(unittest.IsolatedAsyncioTestCase):
    async def test_port_is_reserved_and_conflict_falls_back(self):
        first = choose_socket()
        second = None
        try:
            saved = first.getsockname()[1]
            second = choose_socket(saved)
            self.assertNotEqual(second.getsockname()[1], saved)
        finally:
            first.close()
            if second is not None:
                second.close()

    async def test_local_https_restart_and_certificate_renewal(self):
        identity = generate()
        key = identity["private_key"]
        security = AsyncMock()
        security.ready = True
        security.identity = lambda: ("synthetic", b"key")
        async def make_context(addresses):
            return await asyncio.to_thread(server_context, key, addresses)
        security.async_tls_context.side_effect = make_context
        async def handler(request):
            self.assertTrue(request.secure)
            return web.json_response({"ok": True})
        with patch("custom_components.rak_ha.https_listener.Store") as factory, patch(
                "custom_components.rak_ha.https_listener.discover_addresses",
                new=AsyncMock(return_value=["192.168.1.5"])):
            saved = {}
            store = factory.return_value
            async def save(value):
                saved.update(value)
            store.async_load = AsyncMock(side_effect=lambda: dict(saved))
            store.async_save = AsyncMock(side_effect=save)
            listener = LocalHttps(None, handler)
            await listener.start(security)
            try:
                self.assertIsNotNone(listener.port)
                self.assertEqual(listener.origin(), f"https://192.168.1.5:{listener.port}")
                port = listener.port
                old = listener.certificate_pem
                expected = serialization.load_pem_private_key(key.encode("ascii"), None).public_key()
                self.assertEqual(x509.load_pem_x509_certificate(old).public_key().public_numbers(),
                                 expected.public_numbers())
                trust = ssl.create_default_context(cadata=old.decode("ascii"))
                async with ClientSession() as client:
                    url = f"https://127.0.0.1:{port}/api/rak_ha/v2/session"
                    async with client.post(url, json={}, ssl=trust) as response:
                        self.assertEqual(response.status, 200)
                        self.assertEqual(await response.json(), {"ok": True})
                    with self.assertRaises(ClientConnectorCertificateError):
                        async with client.post(url, json={}):
                            self.fail("untrusted certificate accepted")
                await listener.refresh(security, force=True)
                self.assertNotEqual(listener.certificate_pem, old)
                self.assertEqual(x509.load_pem_x509_certificate(listener.certificate_pem).public_key().public_numbers(),
                                 expected.public_numbers())
                new_trust = ssl.create_default_context(cadata=listener.certificate_pem.decode("ascii"))
                async with ClientSession() as client:
                    async with client.post(url, json={}, ssl=new_trust) as response:
                        self.assertEqual(response.status, 200)
                await listener.stop()
                await listener.start(security)
                self.assertEqual(listener.port, port)
                self.assertEqual(saved, {"port": port})
            finally:
                await listener.stop()


if __name__ == "__main__":
    unittest.main(verbosity=2)
