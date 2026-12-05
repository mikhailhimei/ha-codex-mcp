"""Native Codex panel and script action."""

from pathlib import Path

import voluptuous as vol

from homeassistant.components import frontend, panel_custom, websocket_api
from homeassistant.components.http import StaticPathConfig
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv

from .backend import Backend
from .binary import InstallError
from .const import DOMAIN
from .runner import CodexError

PANEL = "codex-mcp"
ASSETS = "/codex_mcp_assets/v17"
SCHEMA = vol.Schema({
    vol.Optional("command", default=""): vol.All(cv.string, vol.Length(max=500)),
    vol.Required("prompt"): vol.All(cv.string, str.strip, vol.Length(min=1, max=8000)),
    vol.Optional("allow_control", default=True): cv.boolean,
    vol.Optional("request_id"): vol.All(cv.string, str.strip, vol.Length(min=1, max=64)),
})
HISTORY = vol.All([
    {vol.Required("role"): vol.In(("user", "assistant")), vol.Required("text"): vol.All(str, vol.Length(max=8000))}
], vol.Length(max=12))


@websocket_api.websocket_command({
    vol.Required("type"): "codex_mcp/request",
    vol.Required("action"): vol.In(("status", "login", "logout", "chat", "result", "cancel")),
    vol.Optional("command", default=""): vol.All(str, vol.Length(max=500)),
    vol.Optional("prompt"): vol.All(str, str.strip, vol.Length(min=1, max=8000)),
    vol.Optional("history", default=list): HISTORY,
    vol.Optional("allow_control", default=False): bool,
    vol.Optional("job"): vol.All(str, vol.Length(max=64)),
})
@websocket_api.require_admin
@websocket_api.async_response
async def request(hass, connection, message):
    backend = hass.data.get(DOMAIN)
    if backend is None:
        connection.send_error(message["id"], "not_loaded", "Интеграция Codex MCP не загружена.")
        return
    user_id = connection.user.id
    action = message["action"]
    try:
        if action == "chat" and "prompt" in message:
            result = backend.start(
                user_id, message["command"], message["prompt"], message["history"], message["allow_control"]
            )
        elif action == "result" and "job" in message:
            result = backend.result(user_id, message["job"])
        elif action == "cancel" and "job" in message:
            result = backend.cancel(user_id, message["job"])
        elif action in ("status", "login", "logout"):
            result = await backend.account(user_id, action)
        else:
            raise CodexError("В запросе отсутствуют обязательные поля.")
    except (CodexError, InstallError) as err:
        connection.send_error(message["id"], "codex_error", str(err))
    else:
        connection.send_result(message["id"], result)


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    root = Path(__file__).with_name("web")
    await hass.http.async_register_static_paths([
        StaticPathConfig(f"{ASSETS}/{name}", str(root / name), False)
        for name in ("app.js", "index.html", "style.css")
    ])
    websocket_api.async_register_command(hass, request)
    return True


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    if entry.version == 1:
        hass.config_entries.async_update_entry(entry, data={}, version=2, unique_id=None)
    return entry.version == 2


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    backend = Backend(hass, entry)
    await panel_custom.async_register_panel(
        hass, frontend_url_path=PANEL, webcomponent_name="codex-mcp-panel",
        sidebar_title="Codex", sidebar_icon="mdi:creation", module_url=f"{ASSETS}/app.js",
        require_admin=True,
    )
    hass.data[DOMAIN] = backend
    entry.async_on_unload(entry.add_update_listener(_reload_entry))

    async def ask(call: ServiceCall):
        if call.context.user_id:
            user = await hass.auth.async_get_user(call.context.user_id)
            if user is None or not user.is_admin:
                raise HomeAssistantError("Действие Codex MCP доступно администраторам.")
        try:
            result = await backend.ask_from_script(
                call.data["command"], call.data["prompt"], call.context, call.data["allow_control"],
                call.data.get("request_id"),
            )
            return {key: value for key, value in result.items() if key != "draft"}
        except (CodexError, InstallError) as err:
            raise HomeAssistantError(str(err)) from err

    hass.services.async_register(DOMAIN, "ask", ask, schema=SCHEMA, supports_response=SupportsResponse.ONLY)
    return True


async def _reload_entry(hass, entry):
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    hass.services.async_remove(DOMAIN, "ask")
    frontend.async_remove_panel(hass, PANEL)
    backend = hass.data.pop(DOMAIN)
    await backend.close()
    return True
