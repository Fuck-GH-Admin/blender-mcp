"""Opt-in real Blender integration. Only target new isolated test processes."""
import argparse
import asyncio
import json
import os
from pathlib import Path
import signal
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def probe_projects(call, track, client):
    opened = await call("project_create", name="瓦片")
    info = opened["project"]
    project = info["project_id"]
    artifacts = Path(info["artifacts_dir"])
    owner = opened["session_id"]
    await call("session_open", name="瓦片 V2 · 本地交接", expect="PROJECT_SELECTION_REQUIRED")
    assert len((await call("projects_list", query="瓦片"))["projects"]) == 1
    other = (await call("session_open", name="Other"))["session_id"]
    old = track(await call("launch", owner, mode="background", request_id="start"))
    await call("scene_summary", owner)
    code = """import bpy, colorsys, statistics
from random import Random
from functools import reduce
rng = Random(42)
tiles = []
for i in range(4):
    bpy.ops.mesh.primitive_cube_add(location=(i-1.5, 0, 0), scale=(0.48, 0.6, 0.08))
    ob = bpy.context.object
    ob.name = 'Tile' + str(i)
    mat = bpy.data.materials.new('Glaze' + str(i))
    v = rng.uniform(0.5, 0.9)
    mat.diffuse_color = (*colorsys.hsv_to_rgb(0.04, 0.8, v), 1)
    ob.data.materials.append(mat)
    tiles.append(round(mat.diffuse_color[0], 5))
result = dict(tiles=tiles, mean=statistics.mean(tiles), total=reduce(lambda a,b:a+b, tiles), prefix=BLMCP_ARTIFACT_PREFIX)
"""
    result = (await call("execute_python", owner, code=code))["result"]
    assert result["prefix"] == str(artifacts / (artifacts.parent.name + "_V001_S0002_"))
    assert len(set(result["tiles"])) == 4 and abs(result["mean"] * 4 - result["total"]) < 1e-5
    await call("create_or_update_camera", owner, name="Camera", location=[2, -6, 5], target=[0, 0, 0])
    await call("configure_render", owner, engine="CYCLES", resolution_x=96, resolution_y=64, samples=1)
    preview = await client.call_tool("blender_render_preview", {"session_id": owner, "samples": 1, "max_dimension": 96})
    assert not preview.isError and preview.content[0].type == "image", "No preview image"
    saved = await call("save_project_copy", owner, output_path="tiles.blend")
    exported = await call("export_model", owner, format="GLB", output_path="瓦片.glb", selected_only=False)
    for output in (saved, exported):
        assert output["history_step"]["version_code"] == "V001"
        assert "_V001_" + output["history_step"]["step_code"] + "_" in Path(output["filepath"]).name
    await call("save_project_copy", owner, output_path="../docs/deny.blend", expect="INVALID_PATH")
    checkpoint = await call("history_checkpoint", owner, label="瓦片配色")
    version = checkpoint["history_step"]["version_id"]
    step = checkpoint["history_step"]["step_id"]
    assert checkpoint["history_step"]["snapshot"]
    args = dict(project_id=project, version_id=version, document="进度.md")
    assert (await call("history_list", owner))["checkpoints"][0]["version_code"] == "V001"
    note = await call("project_write", owner, text="四块瓦片", **args)
    assert Path(note["path"]).parent.name == "V001"
    assert (await call("project_read", project_id=project, version_id="V001", document="进度.md"))["text"] == "四块瓦片"
    await call("project_write", other, text="deny", expect="NOT_PROJECT_WRITER", **args)
    await call("project_checkout", project_id=project, name="early", expect="PROJECT_BUSY")
    listing = await call("project_read", project_id=project)
    assert listing["versions"][0]["saved_step_id"] == step
    assert (await call("project_read", **args))["text"] == "四块瓦片"
    files = [a["path"] for a in listing["artifacts"]]
    assert len(files) == 3 and all(path.startswith(artifacts.parent.name + "_V001_S") for path in files)
    assert any(path.endswith("_preview.png") for path in files)
    assert Path(saved["filepath"]).stat().st_size > 0
    steps = await call("project_read", project_id=project, version_id="V001")
    assert sorted(s["artifact"] for s in steps["steps"] if s.get("artifact")) == sorted(files)
    assert listing["versions"][0]["version_state"] == "CHECKPOINT"
    assert (Path("/proc") / str(old) / "cwd").resolve() == artifacts
    await call("session_close", owner)
    handoff = await call("project_checkout", project_id=project, name="接手")
    new = handoff["session_id"]
    assert handoff["project"]["artifacts_dir"] == str(artifacts)
    assert handoff["latest_saved_step"]["step_id"] == step
    assert handoff["latest_checkpoint"]["step_id"] == step
    await call("connect_or_launch", new, mode="background", request_id="unselected", expect="RESUME_STEP_REQUIRED")
    await call("project_write", owner, text="deny", expect="NOT_PROJECT_WRITER", **args)
    await call("project_write", new, text="已接手", **args)
    restored = await call("session_resume", new, mode="background", step_id=step, request_id="restore")
    assert track(restored) != old
    summary = await call("scene_summary", new)
    assert summary["object_count"] == 5
    edit = await call("transform_object", new, object="Tile0", location=[0, 1, 0], request_id="after")
    assert edit["history_step"]["snapshot"]
    assert edit["history_step"]["version_code"] == "V002"
    lineage = (await call("project_read", project_id=project))["versions"][0]
    assert lineage["parent_version_code"] == "V001" and lineage["parent_step_id"] == step
    revision = await call("save_project_copy", new, output_path="tiles.blend")
    assert "_V002_S" in revision["filepath"] and Path(saved["filepath"]).is_file()
    check = """import bpy
result = dict(tiles=[round(bpy.data.objects['Tile'+str(i)].data.materials[0].diffuse_color[0], 5) for i in range(4)])"""
    assert (await call("execute_python", new, code=check))["result"]["tiles"] == result["tiles"]
    assert (await call("project_read", **args))["text"] == "四块瓦片已接手"
    for sid in (other, new):
        await call("session_close", sid)
    return {"tiles": result["tiles"], "artifacts": files, "handoff": True,
            "new_version_artifact": Path(revision["filepath"]).name, "version_note": "V001",
            "restored_colors_match": True, "post_restore_edit": True, "non_owner_blocked": True, "cwd_matches": True}


async def test(out):
    out.mkdir(mode=0o700, exist_ok=False)
    root = Path(__file__).resolve().parents[1]
    env = dict(os.environ, BLMCP_SERVER_PROJECT=str(root / "mcp"), BLMCP_SESSIONS_DB=str(out / "sessions.db"),
               BLMCP_JOBS_DB=str(out / "jobs.db"), BLMCP_HISTORY_DIR=str(out / "history"),
               BLMCP_PROJECTS_DIR=str(out / "projects"), BLMCP_RECOVERY_DIR=str(out / "snapshots"),
               BLMCP_LAUNCH_MODES="background,gui", BLMCP_LAUNCH_PORTS="19951-19958",
               BLMCP_LAUNCH_LIMIT="6", BLMCP_REUSE_PORTS="", BLENDER_MCP_HOST="127.0.0.1",
               BLENDER_MCP_PORT="", BLENDER_MCP_DISCOVERY_PORTS="19951-19958")
    env.pop("BLMCP_LAUNCH_SYSTEMD_SCOPE", None)
    params = StdioServerParameters(command=sys.executable, args=["-m", "blender_gpt_adapter.server"], env=env)
    report, owned = {}, {}

    def track(response):
        item = response["instance"]
        pid = item["pid"]
        assert 19951 <= item["port"] <= 19958
        if pid not in owned:
            owned[pid] = os.pidfd_open(pid)
        print("test Blender", pid, item["port"], flush=True)
        return pid

    async def call(tool, sid=None, /, *, expect=None, **args):
        if sid:
            args["session_id"] = sid
        response = await client.call_tool("blender_" + tool, args)
        data = response.structuredContent
        if not data or response.isError:
            raise AssertionError(f"{tool} MCP error")
        error = (data.get("error") or {}).get("code")
        if error != expect or (not expect and not data.get("ok")):
            raise AssertionError(f"{tool} {error} {data.get('stage')} {(data.get('error') or {}).get('message')}")
        return data

    try:
        async with stdio_client(params) as streams, ClientSession(*streams) as client:
            await client.initialize()
            caps = await call("task_capabilities")
            assert (caps["execution_concurrency"], caps["render_concurrency"], caps["per_instance_concurrency"]) == (4, 2, 1)
            report = await probe_projects(call, track, client)
    finally:
        for fd in owned.values():
            try:
                signal.pidfd_send_signal(fd, signal.SIGTERM)
            except ProcessLookupError:
                pass
            os.close(fd)
    print(report)
    (out / "report.json").write_text(json.dumps(report, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--isolated-test", required=True, type=Path)
    args = parser.parse_args()
    asyncio.run(test(args.isolated_test.resolve()))
