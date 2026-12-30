"""Pure synthetic gateway projection (no HA runtime or network required)."""
from datetime import datetime, timedelta, timezone
import importlib
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2] / "custom_components" / "rak_ha"
pkg = ModuleType("test_presence_gateway")
pkg.__path__ = [str(ROOT)]
pkg.active_binding = lambda *_: True
ha = ModuleType("homeassistant")
helpers = ModuleType("homeassistant.helpers")
helpers.entity_registry = SimpleNamespace()
with patch.dict(sys.modules, {pkg.__name__: pkg, "homeassistant": ha,
                             "homeassistant.helpers": helpers}):
    telemetry = importlib.import_module(pkg.__name__ + ".telemetry")


class PresenceProjection(unittest.TestCase):
    def setUp(self):
        self.now = datetime.now(timezone.utc)
        self.receipt = self.now - timedelta(seconds=5)
        self.sample = self.receipt - timedelta(seconds=10)
        self.attrs = {'field_observed_at': self.receipt.isoformat(), 'quality':'unverified',
                      'last_known':False, 'vehicle_measured_at':self.sample.isoformat(),
                      'vehicle_presence_online':False, 'vehicle_presence_basis':'pandora_status',
                      'vehicle_presence_observed_at':self.sample.isoformat()}
        self.state = SimpleNamespace(state='off', attributes=self.attrs, last_updated=self.now,
                                     last_reported=self.now)

    def test_explicit_and_retained_source_time_not_ha_republication(self):
        expected = {'online':False, 'basis':'pandora_status', 'observed_at':self.sample.isoformat()}
        self.assertEqual(telemetry.project_vehicle_presence(self.state,'pandora'),expected)
        self.state.last_updated += timedelta(seconds=1)
        self.state.last_reported += timedelta(seconds=1)
        self.attrs.update(quality='stale',last_known=True)
        self.assertEqual(telemetry.project_vehicle_presence(self.state,'pandora'),expected)
        self.attrs.update(vehicle_presence_online=True, vehicle_presence_observed_at=self.receipt.isoformat(),
                          vehicle_measured_at=self.receipt.isoformat(),quality='unverified',last_known=False)
        self.state.state='on'
        self.assertEqual(telemetry.project_vehicle_presence(self.state,'pandora')['online'],True)

    def test_unknown_legacy_wrong_provider_and_invalid_times_are_not_offline(self):
        for provider in (None,'prizrak','starline','zont'):
            self.assertIsNone(telemetry.project_vehicle_presence(self.state,provider))
        for raw in ('unknown','unavailable','on'):
            self.state.state=raw
            self.assertIsNone(telemetry.project_vehicle_presence(self.state,'pandora'))
        self.state.state='off'
        for stamp in ('bad',None,self.now.isoformat(),self.receipt.isoformat()):
            self.attrs['vehicle_presence_observed_at']=stamp
            self.assertIsNone(telemetry.project_vehicle_presence(self.state,'pandora'))

    def test_starline_activity_is_proxy_and_zont_receipt_not_measurement(self):
        self.attrs.update(vehicle_measured_at=None,vehicle_presence_basis='starline_status',
            vehicle_presence_observed_at=self.receipt.isoformat(),vehicle_presence_activity_at=self.sample.isoformat())
        self.assertEqual(telemetry.project_vehicle_presence(self.state,'starline'),{
            'online':False,'basis':'starline_status','observed_at':self.receipt.isoformat(),
            'activity_at':self.sample.isoformat()})
        self.attrs.pop('vehicle_presence_activity_at')
        self.assertIsNone(telemetry.project_vehicle_presence(self.state,'starline'))
        self.attrs['vehicle_presence_basis']='zont_status'
        self.assertEqual(telemetry.project_vehicle_presence(self.state,'zont'),{
            'online':False,'basis':'zont_status','observed_at':self.receipt.isoformat()})

    def test_snapshot_only_exact_native_display_binding(self):
        binding = {'source_domain':'rak_car','source_entry':'source','source_id':'12'}
        client = SimpleNamespace(provider='pandora')
        coordinator = SimpleNamespace(catalog=[{'device_id':'12'}],client=client)
        hass = SimpleNamespace(data={'rak_car':{'source':coordinator}},
            config_entries=SimpleNamespace(async_get_entry=lambda _:SimpleNamespace(data=binding)),
            states=SimpleNamespace(get=lambda _:self.state))
        flow=telemetry.Telemetry(hass)
        with patch.object(telemetry,'resolve_entity',return_value='binary_sensor.synthetic'), \
             patch.object(telemetry,'display_fields',return_value={'connection':telemetry.BINARY['connection']}):
            display=flow.snapshot('local',display=True)['fields']['connection']
            self.assertEqual(display['vehicle_presence']['online'],False)
            self.assertNotIn('vehicle_presence',flow.snapshot('local')['fields']['connection'])
            self.attrs.update(quality='stale',last_known=True)
            stale=flow.snapshot('local',display=True)['fields']['connection']
            self.assertTrue(stale['last_known']);self.assertEqual(stale['vehicle_presence'],display['vehicle_presence'])
            binding['source_domain']='prizrak'
            self.assertNotIn('vehicle_presence',flow.snapshot('local',display=True)['fields']['connection'])
            binding['source_domain']='rak_car'
            coordinator.catalog.append({'device_id':'12'})
            self.assertNotIn('vehicle_presence',flow.snapshot('local',display=True)['fields']['connection'])
