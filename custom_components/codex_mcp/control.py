"""Request-scoped Home Assistant service access for the local Codex process."""

import asyncio
from contextlib import asynccontextmanager
import json
import logging

from homeassistant.core import Context, SupportsResponse
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.service import async_get_all_descriptions
from homeassistant.helpers.json import json_dumps

from .const import DOMAIN

LOGGER = logging.getLogger(__name__)
MAX_REQUEST = 128 * 1024


class Control:
    def __init__(self, hass, context: Context):
        self.hass = hass
        self.context = context
        self.actions = []

    @asynccontextmanager
    async def serve(self, path):
        clients = set()

        async def receive(reader, writer):
            task = asyncio.current_task()
            clients.add(task)
            try:
                try:
                    async with asyncio.timeout(3):
                        raw = await reader.readline()
                    request = json.loads(raw)
                    result = await self.dispatch(**request)
                    payload = json_dumps({"result": result}).encode()
                    if len(payload) > MAX_REQUEST:
                        raise ValueError("Ответ слишком большой. Уточните запрос.")
                except (KeyError, ValueError, TypeError, HomeAssistantError, TimeoutError) as err:
                    payload = json.dumps({"error": str(err) or "Время ожидания истекло."}).encode()
                except Exception:
                    LOGGER.exception("Codex MCP tool failed")
                    payload = b'{"error":"Home Assistant tool failed"}'
                writer.write(payload + b"\n")
                await writer.drain()
            except ConnectionError:
                pass
            finally:
                writer.close()
                clients.discard(task)

        server = await asyncio.start_unix_server(receive, path=path, limit=MAX_REQUEST)
        try:
            yield
        finally:
            server.close()
            active = tuple(clients)
            for task in active:
                task.cancel()
            await asyncio.gather(*active, return_exceptions=True)
            await server.wait_closed()

    async def dispatch(self, method, arguments):
        if method == "list_services":
            return await self.services(**arguments)
        if method == "get_state":
            state = self.hass.states.get(arguments["entity_id"])
            if state is None:
                raise ValueError("Сущность не найдена.")
            return {"entity_id": state.entity_id, "state": state.state, "attributes": dict(state.attributes)}
        if method == "call_service":
            return await self.call(**arguments)
        raise ValueError("Неизвестный инструмент.")

    async def services(self, query="", offset=0):
        if not isinstance(offset, int) or offset < 0:
            raise ValueError("Некорректное смещение.")
        descriptions = await async_get_all_descriptions(self.hass)
        terms = query.casefold().split()
        matches = []
        for domain, services in sorted(self.hass.services.async_services().items()):
            if domain == DOMAIN:
                continue
            for service in sorted(services):
                data = descriptions.get(domain, {}).get(service, {})
                name = f"{domain}.{service}"
                description = data.get("description") or ""
                searchable = f"{name} {data.get('name') or ''} {description}".casefold()
                if all(term in searchable for term in terms):
                    matches.append({"service": name, "description": description, "fields": data.get("fields", {}), "target": data.get("target")})
        page = matches[offset:offset + 20]
        return {"services": page, "next_offset": offset + len(page) if offset + len(page) < len(matches) else None}

    async def call(self, service, data=None, return_response=False):
        domain, _, action = service.lower().partition(".")
        if domain == DOMAIN or not self.hass.services.has_service(domain, action):
            raise ValueError("Действие Home Assistant недоступно.")
        if data is not None and not isinstance(data, dict):
            raise ValueError("Параметры действия должны быть объектом.")
        if not isinstance(return_response, bool):
            raise ValueError("Некорректный параметр ответа.")
        if len(self.actions) >= 12:
            raise ValueError("Достигнут предел действий для одного запроса.")
        supports = self.hass.services.supports_response(domain, action)
        if return_response and supports is SupportsResponse.NONE:
            raise ValueError("Это действие не возвращает данные.")
        entry = {"service": service, "status": "pending"}
        self.actions.append(entry)
        try:
            async with asyncio.timeout(55):
                response = await self.hass.services.async_call(
                    domain, action, data, blocking=True, context=self.context,
                    return_response=return_response or supports is SupportsResponse.ONLY,
                )
        except TimeoutError as err:
            entry["status"] = "unconfirmed"
            raise ValueError("Home Assistant не подтвердил завершение действия. Не повторяйте его автоматически.") from err
        except (HomeAssistantError, ValueError) as err:
            entry["status"] = "error"
            raise ValueError(str(err)) from err
        entry["status"] = "completed"
        return {"status": "completed", "response": response}
