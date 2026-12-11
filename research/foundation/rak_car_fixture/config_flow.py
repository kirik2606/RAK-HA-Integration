from homeassistant.config_entries import ConfigFlow

class FixtureFlow(ConfigFlow, domain="rak_car"):
    VERSION = 1

    async def async_step_user(self, user_input=None):
        return self.async_create_entry(title="Synthetic RAK Car source", data={}, options={
            "custom_sensors": {
                "a" * 32: {"name": "Free fuel capacity", "device_id": "rak-only",
                           "unit": "L", "template": "{{ 60 - 35 }}"},
                "b" * 32: {"name": "Foreign capacity", "device_id": "synthetic-b",
                           "unit": "L", "template": "{{ 99 }}"},
            },
        })
