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

    async def test_admitted_refresh_survives_only_its_original_principal_and_binding(self):
        from custom_components.rak_ha.refresh import VehicleRefresh
        from custom_components.rak_ha.vehicles import Binding
        from custom_components.rak_ha import SECURITY_RUNTIME
        from types import SimpleNamespace
        from unittest.mock import patch
        s=self.session()
        self.login(s)
        calls=[]
        async def send(device, authorize):
            calls.append((device,authorize))
            return "accepted"
        coord=SimpleNamespace(catalog=[{"device_id":42}], async_request_vehicle_refresh=send,
                              vehicle_refresh_supported=lambda device:device==42)
        entry=SimpleNamespace(data=Binding("device","source","42","rak_car").as_data())
        hass=SimpleNamespace(data={"rak_car":{"source":coord},SECURITY_RUNTIME:self.store},
                             config_entries=SimpleNamespace(async_get_entry=lambda _:entry))
        with patch("custom_components.rak_ha.refresh.active_binding", return_value=True):
            reader=VehicleRefresh(hass)
            self.assertEqual(await reader.request(s),"accepted")
            check=calls[0][1]
            self.assertTrue(check())
            s.close()
            self.assertTrue(check())  # committed read, not a transferable session
            self.assertFalse(s.permits("vehicle.read"))
            self.assertEqual([device for device,_ in calls],[42])
            hass.data["rak_car"]["source"]=SimpleNamespace(**vars(coord))
            self.assertFalse(check())
            hass.data["rak_car"]["source"]=coord
            await self.store.async_change_permissions(self.client,"car-a",[])
            self.assertFalse(check())
            await self.store.async_change_permissions(self.client,"car-a",["vehicle.read"])
            self.assertFalse(check())

    async def test_detached_read_fails_on_rebind_revoke_and_original_auth_deadline(self):
        generation = object()
        s = ConnectionSession(self.store, lambda entry: entry == "car-a", lambda: self.now,
                              generation=lambda entry: generation)
        self.login(s)
        read = s.admitted_vehicle_read()
        s.close()
        self.assertTrue(read())
        generation = object()  # unload -> reload, even under the same entity IDs
        self.assertFalse(read())
        s = self.session()
        self.login(s)
        self.now += 899
        nearly_expired = s.admitted_vehicle_read()
        self.now += 1
        self.assertFalse(nearly_expired())  # admission cannot reset the original TTL
        self.login(s)
        after_revoke = s.admitted_vehicle_read()
        await self.store.async_revoke(self.client, "car-a")
        self.assertFalse(after_revoke())

    async def test_authorized_phone_survives_another_registration_write(self):
        from custom_components.rak_ha.gateway import RestGateway, ApiSession
        from custom_components.rak_ha import SECURITY_RUNTIME
        from custom_components.rak_ha.const import DOMAIN
        from types import SimpleNamespace
        from time import monotonic
        s = self.session()
        self.login(s)
        hass = SimpleNamespace(data={SECURITY_RUNTIME:self.store, DOMAIN:{"car-a":{}}})
        from unittest.mock import patch
        with patch("custom_components.rak_ha.gateway.LocalHttps"):
            gateway = RestGateway(hass)
        gateway.running = True
        proto = SimpleNamespace(closed=False,session=s,close=s.close)
        api = ApiSession(proto,"peer","local",self.store,self.store.identity(),monotonic()+900)
        gateway.sessions["test-token"] = api
        entered, release = asyncio.Event(), asyncio.Event()
        async def delay(data):
            entered.set()
            await release.wait()
        self.store._save.side_effect=delay
        pem = ec.generate_private_key(ec.SECP256R1()).public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode("ascii")
        task=asyncio.create_task(self.store.async_register("car-b",pem,["vehicle.read"]))
        await asyncio.wait_for(entered.wait(), 2)
        try:
            gateway.prune()
            self.assertIn("test-token",gateway.sessions)
            self.assertFalse(s.permits("vehicle.read"))
        finally:
            release.set()
            await task
        self.assertTrue(gateway.live(api))
        self.assertTrue(s.permits("vehicle.read"))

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
