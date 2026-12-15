"""Exercise the public contract through actual Adapter and backend stdio processes."""
import asyncio
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from blender_gpt_adapter import contract
from mcp.client.stdio import stdio_client

from mcp import ClientSession, StdioServerParameters

ROOT = Path(__file__).resolve().parents[2]
# Hash of every tool name, input schema (including defaults) and annotation.
# A breaking change requires an explicit API version decision here.
PUBLIC_V2 = "b7af19a00a488d5de63d7e670b06c08494a0ec183e5735344bf7b3ea82b1f5d3"


def test_pagination():
    client = SimpleNamespace(list_tools=AsyncMock(side_effect=[
        SimpleNamespace(tools=["one"], nextCursor="more"),
        SimpleNamespace(tools=["two"], nextCursor=None),
    ]))
    assert asyncio.run(contract.all_tools(client)) == ["one", "two"]
    client.list_tools.assert_awaited_with(cursor="more")


def test_stdio_contract(tmp_path):
    asyncio.run(check_adapter(tmp_path))


async def check_adapter(tmp_path):
    env = dict(os.environ, BLMCP_SERVER_PROJECT=str(ROOT / "mcp"),
               BLMCP_SESSIONS_DB=str(tmp_path / "sessions.db"),
               BLMCP_JOBS_DB=str(tmp_path / "jobs.db"), BLMCP_LAUNCH_MODES="",
               BLENDER_MCP_PORT="", BLENDER_MCP_DISCOVERY_PORTS=" ")
    env.pop("BLMCP_REUSE_PORTS", None)
    params = StdioServerParameters(command=sys.executable, args=["-m", "blender_gpt_adapter.server"], env=env)
    async with stdio_client(params) as streams, ClientSession(*streams) as session:
        init = await session.initialize()
        assert init.serverInfo.name == "blender-gpt-adapter"
        published = await contract.all_tools(session)
        surface = str(init.instructions) + "".join(t.model_dump_json() for t in published)
        assert str(tmp_path) not in surface
        assert str(Path.home()) not in surface
        tools = contract.catalog(published)
        assert contract.digest(tools) == PUBLIC_V2
        assert init.serverInfo.version == "2.0.0"
        assert "blender_execute_python_unrestricted" not in tools
        assert len(tools) == 55
        for name, entry in tools.items():
            if name not in {"blender_adapter_status", "blender_task_capabilities", "blender_session_open",
                            "blender_sessions_list", "blender_discover_installations", "blender_projects_list",
                            "blender_project_read", "blender_project_checkout", "blender_project_create"}:
                assert contract.accepts_string(entry["inputSchema"]["properties"]["session_id"]), name

        async def call(name, /, **args):
            result = await session.call_tool("blender_" + name, args)
            assert not result.isError, name
            return result.structuredContent

        info = await call("adapter_status")
        assert info["adapter_api_version"] == "2"
        assert info["public_contract"]["sha256"] == PUBLIC_V2
        assert info["backend_schema_check"]["ok"]
        assert info["backend"]["version"] == info["adapter_version"] == "2.0.0"
        assert info["backend"]["name"] == "super-blender-mcp"
        assert not info["hot_update_enabled"]
        assert set(info["public_contract"]["lifecycle_tools"]) <= tools.keys()
        assert (await call("discover_installations"))["enabled_modes"] == []
        for name in ("scene_summary", "session_status", "session_instances", "history_list", "task_list",
                     "project_info", "instance_acquire"):
            assert (await call(name))["error"]["code"] == "SESSION_REQUIRED"
        image = await session.call_tool("blender_capture_viewport", {})
        assert image.isError and "SESSION_REQUIRED" in image.content[0].text
        opened = await call("session_open", name="stdio test", make_default=True)
        sid = opened["session_id"]
        project = opened["project"]["project_id"]
        for tool in ("session_open", "project_create"):
            conflict = await call(tool, name="stdio test V6 · handoff")
            assert conflict["error"]["code"] == "PROJECT_SELECTION_REQUIRED"
            assert conflict["candidates"] == [{"project_id": project, "name": "stdio test", "in_use": True}]
            assert sid not in str(conflict)
        assert (await call("scene_summary"))["error"]["suggested_action"] == "blender_projects_list"
        separate = await call("project_create", name="Independent")
        assert separate["project"]["project_id"] != project
        assert (await call("session_close", session_id=separate["session_id"]))["ok"]
        assert (await call("projects_list", query="stdio"))["projects"][0]["project_id"] == project
        params = dict(project_id=project, document="交接.md")
        assert (await call("project_write", session_id=sid, text="任务列表", **params))["ok"]
        assert (await call("project_write", session_id="default", text="deny", **params))["ok"] is False
        assert (await call("project_read", **params))["text"] == "任务列表"
        assert (await call("project_checkout", project_id=project, name="second"))["error"]["code"] == "PROJECT_BUSY"
        assert sid not in str(await call("project_read", project_id=project))
        assert sid not in str(await call("session_status", session_id="default"))
        assert not (await call("session_close", session_id="default"))["ok"]
        assert (await call("session_status"))["error"]["code"] == "SESSION_REQUIRED"
        assert (await call("session_status", session_id=sid))["session"]["name"] == "stdio test"
        assert (await call("instance_acquire", session_id=sid))["error"]["code"] == "NO_AVAILABLE_INSTANCE"
        for name in ("connect_or_launch", "launch"):
            args = {"request_id": name, "mode": "background"}
            assert (await call(name, **args))["error"]["code"] == "SESSION_REQUIRED"
            result = await call(name, session_id=sid, **args)
            assert result["error"]["code"] == "LAUNCH_DISABLED"
            assert await call("launch_status", session_id=sid, launch_id=result["launch_id"]) == result
        assert (await call("session_close", session_id=sid))["ok"]
        assert (await call("session_status", session_id=sid))["error"]["code"] == "SESSION_CLOSED"
        other = (await call("project_checkout", project_id=project, name="second"))["session_id"]
        assert other != sid
        assert (await call("project_write", session_id=sid, text="deny", **params))["ok"] is False
        assert (await call("project_write", session_id=other, text="接手", **params))["ok"]
        assert (await call("project_read", **params))["text"] == "任务列表接手"
        other_work = await call("project_create", name="stdio test", distinct_from=project)
        assert other_work["project"]["project_id"] != project
