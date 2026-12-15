"""Opt-in Linux integration probe for two isolated Blender processes.

Run with the Adapter Python, a NEW output directory, and --launch-test-instances.
Use a disposable desktop test environment. Session close deliberately leaves
the two processes running. The operator owns cleanup of those test PIDs.
"""
import argparse
import asyncio
import base64
import hashlib
import json
import os
import sys
from pathlib import Path

from mcp.client.stdio import stdio_client

from mcp import ClientSession, StdioServerParameters


async def validate(directory: Path) -> None:
    directory.mkdir(mode=0o700, exist_ok=False)
    root = Path(__file__).resolve().parents[1]
    env = dict(os.environ, BLMCP_SERVER_PROJECT=str(root / "mcp"),
               BLMCP_SESSIONS_DB=str(directory / "sessions.db"), BLMCP_JOBS_DB=str(directory / "jobs.db"),
               BLMCP_HISTORY_DIR=str(directory / "history"), BLMCP_LAUNCH_MODES="background,gui",
               BLMCP_LAUNCH_PORTS="19871-19879", BLMCP_LAUNCH_LIMIT="2", BLMCP_REUSE_PORTS="",
               BLENDER_MCP_HOST="127.0.0.1", BLENDER_MCP_PORT="", BLENDER_MCP_DISCOVERY_PORTS="19871-19879")
    params = StdioServerParameters(command=sys.executable, args=["-m", "blender_gpt_adapter.server"], env=env)
    report = {}
    async with stdio_client(params) as streams, ClientSession(*streams) as session:
        await session.initialize()

        async def call(tool, sid=None, /, *, expect=None, **args):
            if sid:
                args["session_id"] = sid
            response = await session.call_tool("blender_" + tool, args)
            data = response.structuredContent
            if not data or response.isError:
                raise RuntimeError(f"{tool}: MCP error")
            code = (data.get("error") or {}).get("code")
            if code != expect or (not expect and not data.get("ok")):
                raise RuntimeError(f"{tool}: {code} {data.get('stage', '')}")
            return data

        async def image(tool, sid, filename, **args):
            response = await session.call_tool("blender_" + tool, dict(args, session_id=sid))
            if response.isError:
                raise RuntimeError(f"{tool}: image failed")
            png = base64.b64decode(next(block.data for block in response.content if block.type == "image"))
            assert png.startswith(b"\x89PNG")
            (directory / filename).write_bytes(png)
            report[filename] = hashlib.sha256(png).hexdigest()

        a = (await call("session_open", name="gui-test"))["session_id"]
        b = (await call("session_open", name="render-test"))["session_id"]
        try:
            for sid, mode in [(b, "background"), (a, "gui")]:
                result = await call("launch", sid, request_id="cold", mode=mode)
                item = result["instance"]
                assert result["stage"] == "BOUND" and result["active"]
                assert item["object_count"] == 0 and item["is_saved"] is False
                assert item["session_capable"] and item["is_background"] is (mode == "background")
                report[mode] = {key: item[key] for key in ("pid", "port", "blender_version", "object_count")}
                print(mode, report[mode], flush=True)
                replay = await call("launch", sid, request_id="cold", mode=mode)
                assert replay["launch_id"] == result["launch_id"]
                again = await call("connect_or_launch", sid, request_id="reuse", mode=mode)
                assert again["instance_id"] == item["instance_id"]
                await call("launch_status", sid, launch_id=result["launch_id"])
                await call("scene_summary", sid)
                await call("instance_acquire", a if sid == b else b,
                           instance_id=item["instance_id"], expect="INSTANCE_IN_USE")
            await call("launch", a, request_id="third", mode="gui", expect="LAUNCH_LIMIT")
            await call("create_object", a, primitive="CUBE", name="GuiCube")
            job = await call("task_submit", b, tool="object_create",
                             arguments={"primitive": "UV_SPHERE", "name": "RenderSphere"})
            for _ in range(100):
                state = await call("task_status", b, job_id=job["job_id"])
                if state["status"] == "SUCCEEDED":
                    break
                await asyncio.sleep(0.1)
            assert state["status"] == "SUCCEEDED"
            await call("task_status", a, job_id=job["job_id"], expect="JOB_NOT_FOUND")
            for sid, own, other in [(a, "GuiCube", "RenderSphere"), (b, "RenderSphere", "GuiCube")]:
                names = json.dumps(await call("find_objects", sid))
                assert own in names and other not in names
            report["ownership_and_task_isolation"] = True
            await image("capture_viewport", a, "viewport.png")
            await call("create_or_update_camera", b, name="Camera", location=[4, -5, 3], target=[0, 0, 0])
            await call("create_or_update_light", b, name="Key", location=[2, -3, 4], target=[0, 0, 0], energy=600)
            await call("configure_render", b, engine="CYCLES", samples=4)
            await image("render_preview", b, "render.png", max_dimension=384, samples=4)
            await call("save_project_copy", b, output_path=str(directory / "probe.blend"))
            assert (directory / "probe.blend").stat().st_size > 0
            await call("instance_release", a, instance_id=item["instance_id"])
            reused = await call("connect_or_launch", b, request_id="after-release", mode="gui")
            assert reused["instance_id"] == item["instance_id"]
            report["pool_reuse"] = True
        finally:
            for sid in (a, b):
                await call("session_close", sid)
    (directory / "results.json").write_text(json.dumps(report, indent=2))
    print(json.dumps(report))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--launch-test-instances", action="store_true", required=True)
    parser.add_argument("output", type=Path)
    asyncio.run(validate(parser.parse_args().output.resolve()))
