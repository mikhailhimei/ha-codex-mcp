"""Expose a response-only Codex action to Home Assistant scripts."""

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .bridge import BridgeError, request
from .const import DOMAIN

SCHEMA = vol.Schema(
    {
        vol.Optional("command", default=""): vol.All(cv.string, vol.Length(max=500)),
        vol.Required("prompt"): vol.All(cv.string, str.strip, vol.Length(min=1, max=8000)),
    }
)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Register the action and return the answer to the calling script."""

    async def ask(call: ServiceCall) -> dict[str, str]:
        if call.context.user_id:
            user = await hass.auth.async_get_user(call.context.user_id)
            if user is None or not user.is_admin:
                raise HomeAssistantError("Действие Codex MCP доступно администраторам.")
        try:
            result = await request(
                async_get_clientsession(hass), dict(entry.data), "ask", data=dict(call.data)
            )
        except BridgeError as err:
            raise HomeAssistantError(str(err)) from err
        answer = result.get("answer")
        if not isinstance(answer, str) or not answer:
            raise HomeAssistantError("Дополнение Codex MCP вернуло пустой ответ.")
        return {"answer": answer}

    hass.services.async_register(
        DOMAIN, "ask", ask, schema=SCHEMA, supports_response=SupportsResponse.ONLY
    )
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Remove the action when the integration is unloaded."""
    hass.services.async_remove(DOMAIN, "ask")
    return True
