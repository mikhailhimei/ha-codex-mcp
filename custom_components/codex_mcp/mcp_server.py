"""Request-scoped MCP tools for Home Assistant inventory and draft changes."""

import json
from pathlib import Path
import re
import sys
import socket
from typing import Literal


snapshot_path, draft_path = map(Path, sys.argv[1:3])
control_socket = sys.argv[3] if len(sys.argv) == 4 else None
snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))

Kind = Literal["automation", "script"]


def list_entities(query: str = "", offset: int = 0, domain: str = "", area: str = "") -> dict:
    """Find HA entities by ID or name, with optional domain (light, media_player, tts) and room filters."""
    needle = query.casefold().strip()
    domain = domain.casefold().strip()
    area = area.casefold().strip()
    if offset < 0:
        raise ValueError("offset must be non-negative")
    entities = [
        item for item in snapshot["entities"]
        if (not domain or item["entity_id"].partition(".")[0] == domain)
        and area in item.get("area", "").casefold()
        and needle in f"{item['entity_id']} {item['name']} {item.get('area', '')}".casefold()
    ]
    return {
        "entities": entities[offset:offset + 100],
        "next_offset": offset + 100 if offset + 100 < len(entities) else None,
    }


def get_config(kind: Kind, key: str) -> dict:
    """Read an editable automation or script, using the config_key from list_entities."""
    config = snapshot["configs"][kind].get(key)
    if config is None:
        raise ValueError("This item is not available through the Home Assistant configuration editor.")
    return config


def propose_config(kind: Kind, key: str, operation: Literal["create", "update"], config: dict) -> dict:
    """Prepare one complete automation or script draft for user review. Does not save it in HA."""
    if kind not in ("automation", "script") or operation not in ("create", "update"):
        raise ValueError("Choose a supported kind and operation.")
    if not isinstance(config, dict):
        raise ValueError("Expected a configuration object.")
    previous = snapshot["configs"][kind].get(key)
    if operation == "update" and previous is None:
        raise ValueError("Choose an existing editable item.")
    if operation == "create" and not re.fullmatch(r"[a-z][a-z0-9_]{0,79}", key):
        raise ValueError("Choose a key with lowercase Latin letters, numbers or underscores.")
    if operation == "create" and key in snapshot["keys"][kind]:
        raise ValueError("This key is already taken.")
    if kind == "automation":
        config = {name: value for name, value in config.items() if name != "id"}
    proposal = {"kind": kind, "key": key, "before": previous, "after": config, "operation": operation}
    encoded = json.dumps(proposal, ensure_ascii=False, allow_nan=False)
    if len(encoded.encode()) > 128_000:
        raise ValueError("This draft is too large.")
    draft_path.write_text(encoded, encoding="utf-8")
    return {"status": "draft_ready", "key": key}


def tool(function, properties, required=(), read_only=True):
    return {
        "name": function.__name__,
        "description": function.__doc__,
        "inputSchema": {"type": "object", "properties": properties, "required": list(required)},
        "annotations": {"readOnlyHint": read_only},
    }


STRING = {"type": "string"}
KIND = {"type": "string", "enum": ["automation", "script"]}
TOOLS = [
    tool(list_entities, {"query": STRING, "offset": {"type": "integer", "minimum": 0}, "domain": STRING, "area": STRING}),
    tool(get_config, {"kind": KIND, "key": STRING}, ("kind", "key")),
    tool(propose_config, {
        "kind": KIND, "key": STRING, "operation": {"type": "string", "enum": ["create", "update"]},
        "config": {"type": "object"},
    }, ("kind", "key", "operation", "config"), False),
]
HANDLERS = {function.__name__: function for function in (list_entities, get_config, propose_config)}


def home_assistant_call(method, arguments):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(60)
        client.connect(control_socket)
        client.sendall(json.dumps({"method": method, "arguments": arguments}).encode() + b"\n")
        with client.makefile("rb") as stream:
            response = json.loads(stream.readline(128 * 1024 + 1))
    if "error" in response:
        raise ValueError(response["error"])
    return response["result"]


def list_services(query="", offset=0):
    """Look up registered Home Assistant services and their parameters."""
    return home_assistant_call("list_services", {"query": query, "offset": offset})


def get_state(entity_id):
    """Read the current state and attributes of a Home Assistant entity."""
    return home_assistant_call("get_state", {"entity_id": entity_id})


def call_service(service, data=None, return_response=False):
    """Run a user-requested Home Assistant action. Put target IDs in data, e.g. entity_id or area_id."""
    return home_assistant_call("call_service", {
        "service": service, "data": data, "return_response": return_response,
    })


if not snapshot.get("can_edit", True):
    TOOLS = [item for item in TOOLS if item["name"] != "propose_config"]
    HANDLERS.pop("propose_config")

if control_socket:
    TOOLS.extend([
        tool(list_services, {"query": STRING, "offset": {"type": "integer", "minimum": 0}}),
        tool(get_state, {"entity_id": STRING}, ("entity_id",)),
        tool(call_service, {"service": STRING, "data": {"type": "object"},
            "return_response": {"type": "boolean"}}, ("service",), False),
    ])
    HANDLERS.update({fn.__name__: fn for fn in (list_services, get_state, call_service)})


def dispatch(method, params):
    if method == "initialize":
        supported = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")
        version = params.get("protocolVersion")
        return {
            "protocolVersion": version if version in supported else supported[-1],
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "home_assistant", "version": "1.0.0"},
        }
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": TOOLS}
    if method == "tools/call":
        try:
            data = HANDLERS[params["name"]](**params.get("arguments", {}))
        except (KeyError, TypeError, ValueError, OSError) as err:
            return {"isError": True, "content": [{"type": "text", "text": str(err)}]}
        return {"content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False)}]}
    raise KeyError(method)


if __name__ == "__main__":
    for line in sys.stdin:
        try:
            message = json.loads(line)
            if not isinstance(message, dict) or "id" not in message:
                continue
            response = {"jsonrpc": "2.0", "id": message["id"]}
            try:
                response["result"] = dispatch(message.get("method"), message.get("params", {}))
            except KeyError:
                response["error"] = {"code": -32601, "message": "Method not found"}
            print(json.dumps(response, ensure_ascii=False), flush=True)
        except (ValueError, TypeError):
            continue
