"""Native setup and administrator-only options; no mobile route yet."""
import probatio

from hass_nabucasa import remote
from homeassistant import config_entries
from homeassistant.components.http.const import KEY_HASS_REFRESH_TOKEN_ID
from homeassistant.helpers import selector
from homeassistant.helpers.http import current_request

from . import (PAIRING_RUNTIME, SECURITY_RUNTIME, EXECUTION_RUNTIME,
               SCENARIO_RUNTIME, RECOVERY_RUNTIME, active_binding)
from .recovery import RecoveryError
from .pairing import PairingError
from .native_management import grant_management, revoke_management
from .scenario_ownership import OwnershipError
from .qr_form import invitation_schema
from .security_store import PERMISSIONS, SecurityStorageError

from .addresses import valid_address
from .network_policy import trusted_admin_context
from .const import CONF_EXTERNAL_URL, CONF_LOCAL_URL, CONF_VEHICLE, DOMAIN, CONF_AUTONOMOUS_ALLOWED
from .vehicles import discover


# HA translation keys cannot contain dots. Keep the public permission
# contract unchanged and map the native options selector explicitly.
PERMISSION_OPTIONS = {permission.replace(".", "_"): permission for permission in PERMISSIONS}


def selected_permissions(values):
    return [PERMISSION_OPTIONS[value] for value in values]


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
    def _admin(self):
        request = current_request.get()
        user = request.get("hass_user") if request is not None else None
        return user if user is not None and user.is_admin and user.is_active else None

    def _trusted_admin(self):
        return trusted_admin_context(current_request.get(), self.hass.http.trusted_proxies,
                                     cloud=remote.is_cloud_request.get())

    def _runtime(self):
        return self.hass.data.get(SECURITY_RUNTIME)

    def _pairing(self):
        return self.hass.data.get(PAIRING_RUNTIME)

    def _available(self):
        runtime = self._runtime()
        return (runtime is not None and runtime.ready
                and active_binding(self.hass, self.config_entry.entry_id))

    @staticmethod
    def _permissions():
        return selector.SelectSelector(selector.SelectSelectorConfig(
            options=sorted(PERMISSION_OPTIONS), multiple=True,
            translation_key="permissions"))

    async def async_step_init(self, user_input=None):
        if self._admin() is None:
            return self.async_abort(reason="admin_required")
        return self.async_show_menu(step_id="init", menu_options=["addresses", "pair", "phones", "native_management", "autonomous", "recovery", "rotate_key"])

    async def async_step_recovery(self, user_input=None):
        if self._admin() is None:
            return self.async_abort(reason="admin_required")
        if not self._trusted_admin():
            return self.async_abort(reason="secure_admin_required")
        gate = self.hass.data.get(RECOVERY_RUNTIME)
        if gate is None or not gate.initialized:
            return self.async_abort(reason="recovery_unavailable")
        errors = {}
        if user_input is not None:
            if user_input.get("confirm") is not True:
                errors["confirm"] = "confirmation_required"
            else:
                try:
                    if user_input.get("hold") is True:
                        await gate.async_pause()
                        pairing = self._pairing()
                        if pairing is not None:
                            for entry in self.hass.config_entries.async_entries(DOMAIN):
                                await pairing.cancel_entry(entry.entry_id)
                        return self.async_abort(reason="recovery_paused")
                    if user_input.get("hold") is False:
                        await gate.async_resume(
                            self._runtime(), self.hass.data.get(EXECUTION_RUNTIME),
                            self.hass.data.get(SCENARIO_RUNTIME))
                        return self.async_abort(reason="recovery_resumed")
                except RecoveryError:
                    return self.async_abort(reason="recovery_unavailable")
        return self.async_show_form(
            step_id="recovery", errors=errors,
            data_schema=probatio.Schema({
                probatio.Required("hold", default=gate.paused): selector.BooleanSelector(),
                probatio.Required("confirm", default=False): selector.BooleanSelector(),
            }))

    async def async_step_rotate_key(self, user_input=None):
        if self._admin() is None:
            return self.async_abort(reason="admin_required")
        if not self._trusted_admin():
            return self.async_abort(reason="secure_admin_required")
        gate = self.hass.data.get(RECOVERY_RUNTIME)
        if gate is None or not gate.paused:
            return self.async_abort(reason="recovery_unavailable")
        errors = {}
        if user_input is not None:
            if user_input.get("confirm") is not True:
                errors["confirm"] = "confirmation_required"
            else:
                try:
                    await gate.async_rotate_key(self._runtime(), self._pairing())
                    return self.async_abort(reason="key_rotated")
                except RecoveryError:
                    return self.async_abort(reason="recovery_unavailable")
        return self.async_show_form(
            step_id="rotate_key", errors=errors,
            data_schema=probatio.Schema({
                probatio.Required("confirm", default=False): selector.BooleanSelector(),
            }))

    async def async_step_native_management(self, user_input=None):
        admin = self._admin()
        if admin is None:
            return self.async_abort(reason="admin_required")
        if not self._trusted_admin():
            return self.async_abort(reason="secure_admin_required")
        if user_input is not None:
            if user_input.get("confirm") is not True:
                return self.async_show_form(
                    step_id="native_management", errors={"confirm": "confirmation_required"},
                    data_schema=self._management_schema())
            entry_id = self.config_entry.entry_id
            request = current_request.get()
            try:
                if user_input.get("allow") is False:
                    await revoke_management(self.hass, entry_id)
                    return self.async_abort(reason="native_management_revoked")
                # The actual HA auth middleware supplies this refresh ID.
                # Never accept a token or ID from options/phone input.
                await grant_management(self.hass, entry_id, admin,
                                       request.get(KEY_HASS_REFRESH_TOKEN_ID))
            except (OwnershipError, SecurityStorageError):
                return self.async_abort(reason="native_management_unavailable")
            return self.async_abort(reason="native_management_granted")
        return self.async_show_form(step_id="native_management", data_schema=self._management_schema())

    @staticmethod
    def _management_schema():
        return probatio.Schema({
            probatio.Required("allow", default=False): selector.BooleanSelector(),
            probatio.Required("confirm", default=False): selector.BooleanSelector(),
        })

    async def async_step_autonomous(self, user_input=None):
        if self._admin() is None:
            return self.async_abort(reason="admin_required")
        if not self._trusted_admin():
            return self.async_abort(reason="secure_admin_required")
        gate = self.hass.data.get(RECOVERY_RUNTIME)
        paused = bool(gate is not None and gate.paused)
        if not self._available() and not paused:
            return self.async_abort(reason="security_unavailable")
        errors = {}
        if user_input is not None:
            if user_input.get("confirm") is not True:
                errors["confirm"] = "confirmation_required"
            elif type(user_input.get("allow")) is bool:
                if paused and user_input["allow"]:
                    return self.async_abort(reason="recovery_unavailable")
                return self.async_create_entry(
                    title="", data={**self.config_entry.options,
                                    CONF_AUTONOMOUS_ALLOWED: user_input["allow"]})
        return self.async_show_form(
            step_id="autonomous", errors=errors,
            data_schema=probatio.Schema({
                probatio.Required("allow", default=self.config_entry.options.get(
                    CONF_AUTONOMOUS_ALLOWED) is True): selector.BooleanSelector(),
                probatio.Required("confirm", default=False): selector.BooleanSelector(),
            }))

    async def async_step_addresses(self, user_input=None):
        if self._admin() is None:
            return self.async_abort(reason="admin_required")
        errors = {}
        if user_input is not None:
            errors = address_errors(user_input)
            if not errors:
                pairing = self._pairing()
                if pairing is not None:
                    await pairing.cancel_entry(self.config_entry.entry_id)
                return self.async_create_entry(
                    title="",
                    data={
                        **self.config_entry.options,
                        CONF_LOCAL_URL: user_input[CONF_LOCAL_URL],
                        CONF_EXTERNAL_URL: user_input.get(CONF_EXTERNAL_URL, ""),
                    },
                )
        return self.async_show_form(
            step_id="addresses",
            data_schema=probatio.Schema(
                address_fields(user_input if user_input is not None else self.config_entry.options)
            ),
            errors=errors,
        )

    async def async_step_pair(self, user_input=None):
        admin = self._admin()
        if admin is None:
            return self.async_abort(reason="admin_required")
        if not self._trusted_admin():
            return self.async_abort(reason="secure_admin_required")
        if not self._available() or self._pairing() is None:
            return self.async_abort(reason="security_unavailable")
        errors = {}
        if user_input is not None:
            if user_input.get("trusted") is not True:
                errors["trusted"] = "trusted_required"
            else:
                try:
                    self._invitation = await self._pairing().issue(
                        self.config_entry.entry_id,
                        self.config_entry.options.get(CONF_LOCAL_URL, ""),
                        self.config_entry.options.get(CONF_EXTERNAL_URL, ""),
                        selected_permissions(user_input.get("permissions", [])),
                    )
                    self._pair_admin = admin.id
                except (PairingError, SecurityStorageError):
                    return self.async_abort(reason="security_unavailable")
                return await self.async_step_confirm()
        return self.async_show_form(
            step_id="pair", errors=errors,
            data_schema=probatio.Schema({
                probatio.Required("permissions", default=[]): self._permissions(),
                probatio.Required("trusted", default=False): selector.BooleanSelector(),
            }),
        )

    async def async_step_confirm(self, user_input=None):
        admin = self._admin()
        if admin is None or admin.id != getattr(self, "_pair_admin", None):
            return self.async_abort(reason="admin_required")
        if not self._trusted_admin():
            return self.async_abort(reason="secure_admin_required")
        if not self._available() or self._pairing() is None:
            return self.async_abort(reason="security_unavailable")
        invitation = self._invitation
        errors = {}
        if user_input is not None:
            try:
                await self._pairing().approve(
                    invitation["invitation_id"], self.config_entry.entry_id,
                    user_input.get("code", ""),
                )
            except PairingError:
                errors["code"] = "pairing_not_verified"
            except SecurityStorageError:
                return self.async_abort(reason="security_unavailable")
            else:
                self._invitation = None
                return self.async_abort(reason="pairing_complete")
        return self.async_show_form(
            step_id="confirm", errors=errors,
            data_schema=invitation_schema(invitation).extend({
                probatio.Required("code"): selector.TextSelector(),
            }),
        )

    async def async_step_phones(self, user_input=None):
        if self._admin() is None:
            return self.async_abort(reason="admin_required")
        runtime = self._runtime()
        if runtime is None or not runtime.ready:
            return self.async_abort(reason="security_unavailable")
        clients = runtime.list_clients(self.config_entry.entry_id)
        if not clients:
            return self.async_abort(reason="no_phones")
        if user_input is not None:
            client_id = user_input.get("client")
            if client_id not in clients:
                return self.async_abort(reason="phone_unavailable")
            self._selected_client = client_id
            return await self.async_step_phone()
        return self.async_show_form(step_id="phones", data_schema=probatio.Schema({
            probatio.Required("client"): selector.SelectSelector(selector.SelectSelectorConfig(
                options=[{"value": client_id, "label": client_id} for client_id in sorted(clients)],
            )),
        }))

    async def async_step_phone(self, user_input=None):
        if self._admin() is None:
            return self.async_abort(reason="admin_required")
        runtime = self._runtime()
        if runtime is None or not runtime.ready:
            return self.async_abort(reason="security_unavailable")
        entry_id = self.config_entry.entry_id
        client_id = getattr(self, "_selected_client", None)
        clients = runtime.list_clients(entry_id)
        if client_id not in clients:
            return self.async_abort(reason="phone_unavailable")
        errors = {}
        if user_input is not None:
            if user_input.get("confirm") is not True:
                errors["confirm"] = "confirmation_required"
            else:
                try:
                    if user_input.get("revoke") is True:
                        ok = await runtime.async_revoke(client_id, entry_id)
                    else:
                        ok = await runtime.async_change_permissions(
                            client_id, entry_id, selected_permissions(user_input.get("permissions", [])))
                except SecurityStorageError:
                    return self.async_abort(reason="security_unavailable")
                return self.async_abort(reason="phone_saved" if ok else "phone_unavailable")
        return self.async_show_form(step_id="phone", errors=errors, data_schema=probatio.Schema({
            probatio.Required("permissions", default=[p.replace(".", "_") for p in clients[client_id]]): self._permissions(),
            probatio.Required("revoke", default=False): selector.BooleanSelector(),
            probatio.Required("confirm", default=False): selector.BooleanSelector(),
        }))
