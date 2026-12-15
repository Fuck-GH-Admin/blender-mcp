"""Canonical input contracts. Deliberately independent of the backend implementation."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from mcp.types import Tool

from mcp import ClientSession


async def all_tools(session: ClientSession) -> list[Tool]:
    tools = []
    cursor = None
    seen = set()
    while True:
        page = await session.list_tools(cursor=cursor)
        tools.extend(page.tools)
        cursor = page.nextCursor
        if not cursor:
            return tools
        if cursor in seen:
            raise RuntimeError("Repeated tools/list cursor")
        seen.add(cursor)


def catalog(tools: list[Tool]) -> dict[str, Any]:
    result = {}
    for tool in tools:
        if tool.name in result:
            raise RuntimeError(f"Duplicate MCP tool {tool.name}")
        result[tool.name] = {
            "inputSchema": tool.inputSchema,
            "annotations": tool.annotations.model_dump(exclude_none=True) if tool.annotations else None,
        }
    return result


def digest(value: Any) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode()).hexdigest()


def build_id() -> str:
    files = sorted(Path(__file__).parent.glob("*.py"))
    return digest({file.name: hashlib.sha256(file.read_bytes()).hexdigest() for file in files})


def accepts_string(field: dict[str, Any]) -> bool:
    return any(option.get("type") == "string" for option in field.get("anyOf", [field]))
