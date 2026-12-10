"""Offline synthetic registry checks for the additive vehicle-source adapter."""
from types import SimpleNamespace
from datetime import datetime, timezone, timedelta
from unittest.mock import patch

from homeassistant.config_entries import ConfigEntryState
from custom_components.rak_ha.const import (SOURCE_DOMAIN, CAR_SOURCE_DOMAIN,
                                            CONF_SOURCE_DOMAIN)
from custom_components.rak_ha.vehicles import Binding, binding_available, discover
from custom_components.rak_ha.telemetry import Field, resolve_entity, project


def entry(domain, entry_id):
    return SimpleNamespace(domain=domain, entry_id=entry_id, state=ConfigEntryState.LOADED)


def device(domain, entry_id, device_id, source_id):
    return SimpleNamespace(id=device_id, config_entry_id=entry_id, disabled_by=None,
                           is_composite_device=False, identifiers={(domain, source_id)},
                           name="Synthetic", name_by_user=None)


legacy = entry(SOURCE_DOMAIN, "legacy-entry")
new = entry(CAR_SOURCE_DOMAIN, "new-entry")
legacy_dev = device(SOURCE_DOMAIN, legacy.entry_id, "legacy-device", "123")
new_dev = device(CAR_SOURCE_DOMAIN, new.entry_id, "new-device", "456")
entries = {SOURCE_DOMAIN: [legacy], CAR_SOURCE_DOMAIN: [new]}
devices = {legacy.entry_id: [legacy_dev], new.entry_id: [new_dev]}
hass = SimpleNamespace(config_entries=SimpleNamespace(async_entries=lambda d: entries.get(d, [])))

with patch("custom_components.rak_ha.vehicles.dr.async_get", return_value=object()), \
     patch("custom_components.rak_ha.vehicles.dr.async_entries_for_config_entry",
           side_effect=lambda registry, entry_id: devices[entry_id]):
    candidates = discover(hass)
    assert set(candidates) == {"legacy-device", "new-device"}
    old_binding = candidates["legacy-device"][0].as_data()
    new_binding = candidates["new-device"][0].as_data()
    assert CONF_SOURCE_DOMAIN not in old_binding
    assert new_binding[CONF_SOURCE_DOMAIN] == CAR_SOURCE_DOMAIN
    assert binding_available(hass, old_binding)
    assert binding_available(hass, new_binding)
    assert not binding_available(hass, {**old_binding, CONF_SOURCE_DOMAIN: CAR_SOURCE_DOMAIN})
    assert not binding_available(hass, {**new_binding, CONF_SOURCE_DOMAIN: "untrusted"})
    # Same underlying vehicle from two live providers: fail closed.
    new_dev.identifiers = {(CAR_SOURCE_DOMAIN, "123")}
    assert not discover(hass)
    assert not binding_available(hass, old_binding)

field = Field("sensor", "speed")
registry_item = SimpleNamespace(disabled_by=None, platform=CAR_SOURCE_DOMAIN,
                                unique_id="rak_car_456_speed", device_id="new-device",
                                config_entry_id="new-entry", domain="sensor")
registry = SimpleNamespace(
    async_get_entity_id=lambda domain, platform, unique: "sensor.synthetic"
    if (domain, platform, unique) == ("sensor", CAR_SOURCE_DOMAIN, "rak_car_456_speed") else None,
    async_get=lambda _: registry_item,
)
with patch("custom_components.rak_ha.telemetry.er.async_get", return_value=registry):
    assert resolve_entity(hass, new_binding, field) == "sensor.synthetic"
    assert resolve_entity(hass, old_binding, field) is None
    assert resolve_entity(hass, {**new_binding, CONF_SOURCE_DOMAIN: "untrusted"}, field) is None
    registry_item.config_entry_id = "wrong-entry"
    assert resolve_entity(hass, new_binding, field) is None

print("PASS: additive source adapter, legacy binding, wrong domain and duplicate provider rejected")

now = datetime.now(timezone.utc)
received = now - timedelta(seconds=5)
speed = Field("sensor", "speed", "km/h", 0)
reading = SimpleNamespace(state="0", last_updated=now, attributes={
    "unit_of_measurement": "km/h", "field_observed_at": received.isoformat(),
    "quality": "unverified", "vehicle_measured_at": now.isoformat(),
})
sample = project(reading, speed, display=True, source=CAR_SOURCE_DOMAIN)
assert sample["value"] == 0
assert sample["ha_observed_at"] == received.isoformat()
assert sample["vehicle_measured_at"] is None
assert sample["quality"] == "unverified"
reading.attributes["quality"] = "stale"
assert project(reading, speed, display=True, source=CAR_SOURCE_DOMAIN)["value"] is None
reading.attributes["quality"] = "unverified"
del reading.attributes["field_observed_at"]
assert project(reading, speed, display=True, source=CAR_SOURCE_DOMAIN)["value"] is None
# The older source retains its previous wire behavior.
assert project(reading, speed, display=True, source=SOURCE_DOMAIN)["value"] == 0
reading.attributes["field_observed_at"] = received.isoformat()
del reading.attributes["unit_of_measurement"]
assert project(reading, speed, display=True, source=CAR_SOURCE_DOMAIN)["value"] is None
print("PASS: new source uses exact field receipt time without trusting physical timestamps or stale data")
