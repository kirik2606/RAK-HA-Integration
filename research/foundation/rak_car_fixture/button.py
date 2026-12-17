"""No external calls; synthetic command button only."""
from homeassistant.components.button import ButtonEntity
from homeassistant.helpers.device_registry import DeviceInfo

async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities([SyntheticButton(source, suffix)
        for source in ("synthetic-a", "synthetic-b", "rak-only")
        for suffix in ("guard_on", "guard_off", "autolaunch_on", "autolaunch_off")] +
        [SyntheticButton("rak-only", suffix) for suffix in ("autolaunch_extend", "trunk_open")] +
        [SyntheticButton("synthetic-b", "search_off")])

class SyntheticButton(ButtonEntity):
    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, source, suffix):
        self._attr_unique_id = f"rak_car_{source}_{suffix}"
        self._attr_device_info = DeviceInfo(identifiers={("rak_car", source)}, name=source)
        self._attr_name = suffix
        self._source, self._suffix = source, suffix

    async def async_press(self):
        # Deliberately no physical command, no network.
        key = self._source + ":" + self._suffix
        counts = self.hass.data.setdefault("rak_ha_foundation_lab.presses", {})
        counts[key] = counts.get(key, 0) + 1
