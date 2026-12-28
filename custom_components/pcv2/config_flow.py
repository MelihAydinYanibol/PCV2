"""Asks for the PCV2 address and HA_TOKEN."""

import voluptuous as vol

from homeassistant.config_entries import SOURCE_RECONFIGURE, ConfigFlow, ConfigFlowResult
from homeassistant.const import CONF_TOKEN, CONF_URL
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import TextSelector, TextSelectorConfig, TextSelectorType

from .coordinator import Pcv2Error, fetch

SCHEMA = vol.Schema({
    vol.Required(CONF_URL): TextSelector(TextSelectorConfig(type=TextSelectorType.URL)),
    vol.Required(CONF_TOKEN): TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD)),
})


class Pcv2ConfigFlow(ConfigFlow, domain="pcv2"):
    VERSION = 1

    async def async_step_user(self, user_input: dict | None = None) -> ConfigFlowResult:
        errors = {}
        if user_input is not None:
            url = user_input[CONF_URL].strip().rstrip("/").removesuffix("/api")
            if not url.startswith(("http://", "https://")):
                url = f"http://{url}"
            data = {CONF_URL: url, CONF_TOKEN: user_input[CONF_TOKEN].strip()}
            try:
                await fetch(async_get_clientsession(self.hass), url, data[CONF_TOKEN])
            except Pcv2Error as error:
                errors["base"] = str(error)
            else:
                if self.source == SOURCE_RECONFIGURE:
                    return self.async_update_reload_and_abort(self._get_reconfigure_entry(), data=data)
                self._async_abort_entries_match({CONF_URL: url})
                return self.async_create_entry(title="PCV2", data=data)
        # The token is never filled in again
        known = user_input or (self._get_reconfigure_entry().data if self.source == SOURCE_RECONFIGURE else {})
        schema = self.add_suggested_values_to_schema(SCHEMA, {CONF_URL: known.get(CONF_URL, "")})
        return self.async_show_form(step_id="user", data_schema=schema, errors=errors)

    async def async_step_reconfigure(self, user_input: dict | None = None) -> ConfigFlowResult:
        """Change the address or token."""
        return await self.async_step_user(user_input)
