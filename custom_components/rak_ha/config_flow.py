"""Native setup and address options; no phone credentials or network calls."""
import probatio

from homeassistant import config_entries
from homeassistant.helpers import selector

from .addresses import valid_address
from .const import CONF_EXTERNAL_URL, CONF_LOCAL_URL, CONF_VEHICLE, DOMAIN
from .vehicles import discover


def address_fields(defaults=None):
    defaults = defaults or {}
    return {
        probatio.Required(CONF_LOCAL_URL, default=defaults.get(CONF_LOCAL_URL, "")):
            selector.TextSelector(),
        probatio.Optional(CONF_EXTERNAL_URL, default=defaults.get(CONF_EXTERNAL_URL, "")):
            selector.TextSelector(),
    }


def address_errors(values):
    errors = {}
    if not valid_address(values.get(CONF_LOCAL_URL, "")):
        errors[CONF_LOCAL_URL] = "invalid_local_url"
    external = values.get(CONF_EXTERNAL_URL, "")
    if external and not valid_address(external, external=True):
        errors[CONF_EXTERNAL_URL] = "invalid_external_url"
    return errors


class RakHaConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 1

    async def async_step_user(self, user_input=None):
        candidates = discover(self.hass)
        if not candidates:
            return self.async_abort(reason="no_supported_vehicle")
        errors = {}
        if user_input is not None:
            errors = address_errors(user_input)
            selected = candidates.get(user_input.get(CONF_VEHICLE))
            if selected is None:
                errors[CONF_VEHICLE] = "vehicle_unavailable"
            if not errors:
                binding, _label = selected
                await self.async_set_unique_id(binding.unique_id)
                self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title="RAK HA",
                    data=binding.as_data(),
                    options={
                        CONF_LOCAL_URL: user_input[CONF_LOCAL_URL],
                        CONF_EXTERNAL_URL: user_input.get(CONF_EXTERNAL_URL, ""),
                    },
                )
        schema = {
            probatio.Required(CONF_VEHICLE): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=[
                        {"value": device_id, "label": label}
                        for device_id, (_, label) in sorted(candidates.items())
                    ],
                    mode=selector.SelectSelectorMode.DROPDOWN,
                )
            ),
            **address_fields(user_input),
        }
        return self.async_show_form(
            step_id="user", data_schema=probatio.Schema(schema), errors=errors,
        )

    @staticmethod
    def async_get_options_flow(config_entry):
        return RakHaOptionsFlow()


class RakHaOptionsFlow(config_entries.OptionsFlow):
    async def async_step_init(self, user_input=None):
        errors = {}
        if user_input is not None:
            errors = address_errors(user_input)
            if not errors:
                return self.async_create_entry(
                    title="",
                    data={
                        CONF_LOCAL_URL: user_input[CONF_LOCAL_URL],
                        CONF_EXTERNAL_URL: user_input.get(CONF_EXTERNAL_URL, ""),
                    },
                )
        return self.async_show_form(
            step_id="init",
            data_schema=probatio.Schema(
                address_fields(user_input if user_input is not None else self.config_entry.options)
            ),
            errors=errors,
        )
