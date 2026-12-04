"""Set up native Codex MCP without a Supervisor bridge."""

import voluptuous as vol

from homeassistant.config_entries import ConfigFlow, OptionsFlow
from homeassistant.core import callback
from homeassistant.helpers.selector import TextSelector, TextSelectorConfig, TextSelectorType

from .const import DOMAIN


class CodexMCPConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 2

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        return CodexOptions()

    async def async_step_user(self, user_input=None):
        self._async_abort_entries_match()
        if user_input is not None:
            return self.async_create_entry(title="Codex MCP", data={})
        return self.async_show_form(step_id="user")

    async def async_step_hassio(self, discovery_info):
        return self.async_abort(reason="native_install")


class CodexOptions(OptionsFlow):
    async def async_step_init(self, user_input=None):
        if user_input is not None:
            return self.async_create_entry(
                title="", data={key: value.strip() for key, value in user_input.items()}
            )
        schema = vol.Schema({
            vol.Optional("openai_api_key"): TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD)),
            vol.Optional("model"): str,
        })
        return self.async_show_form(step_id="init", data_schema=self.add_suggested_values_to_schema(
            schema, dict(self.config_entry.options)
        ))
