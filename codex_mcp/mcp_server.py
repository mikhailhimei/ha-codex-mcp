"""Request-scoped MCP tools for Home Assistant inventory and draft changes."""

import json
from pathlib import Path
import re
import sys
from typing import Literal

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

snapshot_path, draft_path = map(Path, sys.argv[1:])
snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))
mcp = FastMCP("home_assistant")

Kind = Literal["automation", "script"]


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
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


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
def get_config(kind: Kind, key: str) -> dict:
    """Read an editable automation or script, using the config_key from list_entities."""
    config = snapshot["configs"][kind].get(key)
    if config is None:
        raise ValueError("This item is not available through the Home Assistant configuration editor.")
    return config


@mcp.tool()
def propose_config(kind: Kind, key: str, operation: Literal["create", "update"], config: dict) -> dict:
    """Prepare one complete automation or script draft for user review. Does not save it in HA."""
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


if __name__ == "__main__":
    mcp.run(transport="stdio")
