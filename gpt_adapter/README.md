# Blender MCP shared adapter 2.0.0

The adapter exposes 55 tools over stdio. It starts the sibling server in the `creator` profile through uv. The adapter talks to the server through MCP, and the server communicates with the installed Blender extension.

From the repository root, run the following commands.

```sh
uv sync --locked --project mcp
uv sync --locked --project gpt_adapter
uv run --locked --project gpt_adapter blender-gpt-mcp
```

For an MCP client configuration, see [Quick start](../readme.md). Set `BLMCP_SERVER_PROJECT` to the absolute path of the server's `mcp/` directory when using a separate installation. Set `BLMCP_UV` if uv is outside the service PATH.

Use `blender_adapter_status` to check the adapter and backend versions, schema check and tool count. Refresh the client's tool catalog after upgrades. A shared connection does not identify a chat. Keep each writer's session ID private. Pass it with each scene operation.

The adapter exposes restricted Python only. Project writes require the active writer's explicit ID. Search for a work before creating one and follow the [handoff procedure](../docs/projects-and-handoffs.md) when changing chats.
