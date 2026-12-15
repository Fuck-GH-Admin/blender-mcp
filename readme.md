# Blender MCP 2.0.0

Control local Blender scenes from an MCP client. Create and inspect objects, render a preview, save a checkpoint and hand a project to another chat. Separate sessions can work in different Blender processes.

[Download v2.0.0](https://github.com/Fuck-GH-Admin/blender-mcp/releases/tag/v2.0.0) · [中文安装指南](docs/operations.md) · [项目交接](docs/projects-and-handoffs.md) · [Changelog](CHANGELOG.md)

## Quick start

The release contains a Blender extension and a Python server. The optional shared adapter exposes 55 task-level tools. The example below uses Linux, Blender 5.3, Python 3.10 or later and uv.

1. Download `mcp-2.0.0.zip` from the release. Install that ZIP in Blender through **Preferences → Add-ons → Install from Disk** and enable **Blender MCP**. Use the default user extension repository. Save your work before replacing a previous installation of the extension with ID `mcp`.
2. Check out the matching server version and install the locked dependencies.

```sh
git clone --branch v2.0.0 --depth 1 https://github.com/Fuck-GH-Admin/blender-mcp.git
cd blender-mcp
uv sync --project mcp --locked
uv sync --project gpt_adapter --locked
```

3. For a client that supports MCP over stdio, register the adapter. Replace the example paths. Set the launch modes only if the client may start Blender locally.

```toml
[mcp_servers.blender]
command = "uv"
args = ["run", "--locked", "--project", "/absolute/path/blender-mcp/gpt_adapter", "blender-gpt-mcp"]

[mcp_servers.blender.env]
BLENDER_PATH = "/absolute/path/to/blender"
BLMCP_LAUNCH_MODES = "background,gui"
BLMCP_LAUNCH_PORTS = "9882-9887"
BLMCP_RECOVERY_DIR = "/absolute/path/to/blender-state/snapshots"
```

4. Ask the client to call `blender_adapter_status` and `blender_projects_list`. Both work before Blender starts. Look for adapter version `2.0.0`, 55 tools and a successful backend schema check.

For a single client that needs the native tools, run `uv run --locked --project mcp super-blender-mcp --profile core`. The [native tool guide](docs/api.md) uses backend names. The adapter uses the `blender_` prefix and requires a session ID for scene operations.

## Work on a project

- **New work** — Call `blender_project_create` with a stable title. Retain its private session ID. Choose a GUI or background instance through `blender_connect_or_launch`, then inspect the scene.
- **Milestone** — Save a project copy, create a named checkpoint and update project notes. Keep the same project ID across versions.
- **Handoff** — Finish pending work and close the writer session. The next chat checks out the released project and resumes the selected saved step in a working copy. Keep the original files and external assets.
- **Storage** — With recovery enabled, an edit can save a full compressed scene snapshot. Budget disk space before running many edits. Check the returned snapshot status before relying on a recovery point.

Managed startup and snapshot recovery target Linux. GUI startup needs an active desktop. The stable adapter provides restricted Python. Only connect trusted clients and keep the Blender bridge local. The direct backend's optional developer modes can run scripts with the local user's permissions.

## Build and test

```sh
blender --background --factory-startup --command extension build --source-dir addon/blender_mcp_addon
blender --background --factory-startup --command extension validate mcp-2.0.0.zip
```

See the [verification guide](docs/operations.md) for offline and real Blender tests. The shared adapter uses the public MCP protocol to communicate with the backend. Its [setup guide](gpt_adapter/README.md) describes the two processes.

## Credits

This fork builds on [Blender Lab's Blender MCP](https://projects.blender.org/lab/blender_mcp). It includes the upstream documentation data and compatibility profile. See [upstream notes](docs/upstream-compatibility.md), [architecture](docs/architecture.md) and the [GPL license](LICENSE).
