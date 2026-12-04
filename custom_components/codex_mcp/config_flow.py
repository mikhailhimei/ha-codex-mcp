"""Set up the connection to the Supervisor add-on."""

import voluptuous as vol
from yarl import URL

from homeassistant.config_entries import ConfigFlow
from homeassistant.helpers.service_info.hassio import HassioServiceInfo
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .bridge import BridgeError, request
from .const import DOMAIN


class CodexMCPConfigFlow(ConfigFlow, domain=DOMAIN):
    """Connect one Codex MCP bridge."""

    VERSION = 1

    async def async_step_hassio(self, discovery_info: HassioServiceInfo):
        """Offer a connection announced through the Supervisor."""
        self._async_abort_entries_match()
        token = discovery_info.config.get("token", "")
        if not isinstance(token, str) or len(token) < 32 or not token.isascii():
            return self.async_abort(reason="invalid_discovery")
        hostname = discovery_info.slug.replace("_", "-")
        self._discovered = {"url": f"http://{hostname}:8099", "token": token}
        return await self.async_step_confirm()

    async def async_step_confirm(self, user_input=None):
        """Confirm the discovered integration without entering credentials."""
        errors = {}
        if user_input is not None:
            try:
                await self._check_connection(self._discovered)
            except BridgeError:
                errors["base"] = "cannot_connect"
            else:
                self._async_abort_entries_match()
                return self.async_create_entry(title="Codex MCP", data=self._discovered)
        return self.async_show_form(step_id="confirm", errors=errors)

    async def _check_connection(self, settings):
        health = await request(async_get_clientsession(self.hass), settings, "health")
        if health.get("ready") is not True:
            raise BridgeError("Invalid bridge response")

    async def async_step_user(self, user_input=None):
        """Validate bridge settings."""
        if self._async_current_entries():
            return self.async_abort(reason="already_configured")

        errors = {}
        suggested = {}
        if user_input is not None:
            suggested["url"] = user_input["url"]
            try:
                url = URL(user_input["url"].strip())
                if (
                    url.scheme not in ("http", "https")
                    or not url.host
                    or url.user
                    or url.query_string
                    or url.fragment
                    or url.path != "/"
                ):
                    raise ValueError
            except ValueError:
                errors["url"] = "invalid_url"
            token = user_input["token"].strip()
            if len(token) < 32 or not token.isascii():
                errors["token"] = "invalid_token"
            if not errors:
                settings = {"url": str(url.origin()), "token": token}
                try:
                    await self._check_connection(settings)
                except BridgeError:
                    errors["base"] = "cannot_connect"
                else:
                    self._async_abort_entries_match()
                    return self.async_create_entry(title="Codex MCP", data=settings)

        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema({vol.Required("url"): str, vol.Required("token"): str}), suggested
            ),
            errors=errors,
        )
