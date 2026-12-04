"""Client for the internal Codex MCP add-on bridge."""

import asyncio
from typing import Any

from aiohttp import ClientError, ClientSession, ClientTimeout


class BridgeError(Exception):
    """The add-on did not complete the request."""


async def request(
    session: ClientSession,
    settings: dict[str, Any],
    path: str,
    *,
    data: dict[str, str] | None = None,
) -> dict:
    """Check the bridge connection or ask Codex."""
    try:
        async with session.request(
            "GET" if data is None else "POST",
            f"{settings['url']}/api/{path}",
            headers={"Authorization": f"Bearer {settings['token']}"},
            json=data,
            timeout=ClientTimeout(total=10 if data is None else 165),
            allow_redirects=False,
        ) as response:
            result = await response.json()
            if not isinstance(result, dict):
                raise BridgeError("Некорректный ответ дополнения Codex MCP.")
            if response.status != 200:
                raise BridgeError(str(result.get("error") or f"HTTP {response.status}"))
            return result
    except (ClientError, asyncio.TimeoutError, ValueError) as err:
        raise BridgeError("Нет ответа от дополнения Codex MCP.") from err
