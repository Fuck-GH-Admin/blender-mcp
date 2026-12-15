# Blender MCP server 2.0.0

Install the matching Blender extension first. See the [release guide](../readme.md).

```sh
uv sync --locked
uv run --locked super-blender-mcp --profile core
```

The `blender-mcp` and `super-blender-mcp` commands launch the same server. The default transport is stdio. Use the [shared adapter](../gpt_adapter/README.md) for clients that need the task-level interface. The [project guide](../docs/projects-and-handoffs.md) covers workspace paths, versioning, and moving work between chats.
