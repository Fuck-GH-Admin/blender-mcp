# SPDX-License-Identifier: GPL-3.0-or-later
"""Offline tests for project membership, local file editing and handoff."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import json
import os

import pytest

from blmcp import continuity, projects, session_store as store
from blmcp.agent_ops.workspace import _call
from blmcp.security import SafeCodeViolation, validate_blender_code
from blmcp.tools_helpers.blender_process import LaunchError


@pytest.fixture()
def project(tmp_path, monkeypatch):
    monkeypatch.setenv("BLMCP_PROJECTS_DIR", str(tmp_path / "projects"))
    monkeypatch.setenv("BLMCP_SESSIONS_DB", str(tmp_path / "sessions.db"))
    monkeypatch.setenv("BLMCP_RECOVERY_DIR", str(tmp_path / "recovery"))
    opened = store.open_session("../瓦片 / Glaze")
    return opened["session_id"], opened["project"]["project_id"]


def test_modeling_imports():
    validate_blender_code("import colorsys, statistics, functools, random\nfrom random import Random\nrng = Random(42)")
    for name in ("os", "sys", "subprocess", "socket", "pathlib", "requests", "numpy", "operator"):
        with pytest.raises(SafeCodeViolation):
            validate_blender_code(f"import {name}")


def test_names_are_not_ids_and_files_are_live(project):
    sid, pid = project
    other = store.open_session("../瓦片 / Glaze", distinct_from=pid)
    info = store.session_status(sid)["project"]
    assert Path(info["directory"]).parent == projects.root()
    assert info["directory"] != other["project"]["directory"]
    assert len(projects.index("GLAZE")["projects"]) == 2
    assert projects.index("瓦片", limit=1)["next_offset"] == 1
    assert sid not in json.dumps(projects.index())
    assert sid not in json.dumps(projects.read(pid))
    assert _call(projects.write, other["session_id"], pid, "a.md", "deny")["error"]["code"] == "NOT_PROJECT_WRITER"
    (Path(info["artifacts_dir"]) / "成品.blend").write_bytes(b"fixed")
    assert projects.index("成品.blend")["projects"][0]["project_id"] == pid
    assert projects.read(pid)["artifacts"][0]["path"] == "成品.blend"
    assert projects.read(other["project"]["project_id"])["artifacts"] == []
    assert _call(projects.checkout, pid, "other")["error"]["code"] == "PROJECT_BUSY"


def test_local_edit_and_revision_guard(project):
    sid, pid = project
    note = (sid, pid, "用户要求.md")
    original = projects.write(*note, "a", mode="create")
    path = Path(original["path"])
    path.write_text("本地改动\n")
    conflict = _call(projects.write, *note, "b", mode="replace", expected_sha256=original["sha256"])
    assert conflict["error"]["code"] == "REVISION_CONFLICT"
    assert _call(projects.write, *note, "b", mode="replace")["error"]["code"] == "REVISION_CONFLICT"
    assert _call(projects.write, *note, "b", mode="create")["error"]["code"] == "REVISION_CONFLICT"
    assert projects.read(pid, note[2])["text"] == "本地改动\n"
    saved = projects.write(*note, "补充")
    assert path.read_text() == "本地改动\n补充"
    projects.write(*note, "修订", mode="replace", expected_sha256=saved["sha256"])
    assert path.read_text() == "修订"
    assert _call(projects.write, *note, "A" * 131073)["error"]["code"] == "DOCUMENT_TOO_LARGE"
    assert path.read_text() == "修订"


def test_concurrent_handoff_single_writer(project):
    sid, pid = project
    assert store.close_session(sid)["ok"]
    with ThreadPoolExecutor(6) as workers:
        result = list(workers.map(lambda i: _call(projects.checkout, pid, str(i)), range(6)))
    assert sum(r["ok"] for r in result) == 1
    assert {r["error"]["code"] for r in result if not r["ok"]} == {"PROJECT_BUSY"}
    new = next(r["session_id"] for r in result if r["ok"])
    for revoked in (sid, "default", ""):
        assert not _call(projects.write, revoked, pid, "progress.txt", "deny")["ok"]
    with ThreadPoolExecutor(4) as workers:
        list(workers.map(lambda i: projects.write(new, pid, "progress.txt", str(i)), range(10)))
    assert sorted(projects.read(pid, "progress.txt")["text"]) == list("0123456789")


@pytest.mark.parametrize("name", ["../deny.md", "folder/deny.md", "/x.md", "x\\z.txt", "x.py", ".hidden.md", "x.md\x00"])
def test_bad_document(project, name):
    sid, pid = project
    assert _call(projects.write, sid, pid, name, "text")["error"]["code"] == "INVALID_PATH"


def test_links_and_output_ownership(project, tmp_path):
    sid, pid = project
    info = projects.for_session(sid)
    root = Path(info["artifacts_dir"])
    assert projects.output_path(sid, "a.blend") == str(root / "a.blend")
    other = store.open_session("two")["project"]
    outside = tmp_path / "outside.md"
    outside.write_text("local")
    (root / "external").symlink_to(tmp_path)
    for path in ("../docs/text.md", str(Path(other["artifacts_dir"]) / "bad.blend"), "external/data.blend"):
        with pytest.raises(projects.ProjectError):
            projects.output_path(sid, path)
    docs = Path(info["docs_dir"])
    (docs / "link.md").symlink_to(outside)
    os.link(outside, docs / "hard.md")
    for name in ("link.md", "hard.md"):
        assert not _call(projects.read, pid, name)["ok"]
        assert not _call(projects.write, sid, pid, name, "deny")["ok"]
    assert projects.read(pid)["documents"] == []
    assert outside.read_text() == "local"


def test_version_scopes_and_handoff_snapshot(project):
    sid, pid = project
    foreign = store.open_session("two")
    v = "v_" + "a" * 32
    with store._transaction() as db:
        db.execute("""INSERT INTO scene_steps(step_id,session_id,instance_id,version_id,tool,arguments,status,started,
                   finished,digest,label) VALUES('step',?,'i',?,'history_checkpoint','{}','SUCCEEDED',1,2,'abc','stage')""",
                   (sid, v))
    note = "进展.md"
    projects.write(sid, pid, note, "进度")
    projects.write(sid, pid, note, "细节", v)
    assert projects.read(pid, note)["text"] == "进度"
    assert projects.read(pid, note, v)["text"] == "细节"
    assert projects.read(pid)["versions"][0]["saved_step_id"] == "step"
    assert projects.read(pid, version_id=v)["steps"][0]["saved"]
    assert _call(projects.write, foreign["session_id"], foreign["project"]["project_id"], note, "deny", v)[
        "error"]["code"] == "VERSION_NOT_FOUND"
    with pytest.raises(LaunchError):
        continuity.source(foreign["session_id"], step="step")
    store.close_session(sid)
    new = projects.checkout(pid, "handoff")
    assert new["latest_saved_step"]["step_id"] == "step"
    assert continuity.source(new["session_id"], step="step")["session_id"] == sid
    with pytest.raises(LaunchError):
        continuity.source(foreign["session_id"], step="step")
    projects.write(new["session_id"], pid, note, "补充", v)
    assert projects.read(pid, note, v)["text"] == "细节补充"


def test_legacy_session_backfill_and_artifact_history(project, monkeypatch):
    with monkeypatch.context() as m:
        m.delenv("BLMCP_PROJECTS_DIR")
        legacy = store.open_session("before projects")["session_id"]
    info = projects.for_session(legacy)
    assert projects.for_session(legacy) == info
    assert info == store.session_status(legacy)["project"]
    assert info["project_id"] in {s["project_id"] for s in store.list_sessions()["sessions"]}
    with store._transaction() as db:
        for i, path in enumerate(["tiles.blend", "/home/elsewhere.blend"]):
            db.execute("""INSERT INTO scene_steps(step_id,session_id,instance_id,version_id,tool,arguments,status,started)
                       VALUES(?,?,'i','v','project_save_copy',?,'SUCCEEDED',1)""",
                       (str(i), legacy, json.dumps({"output_path": path})))
    steps = projects.read(info["project_id"], version_id="v")["steps"]
    assert "artifact" not in steps[0] and steps[1]["artifact"] == "tiles.blend"


def test_background_selection_without_window():
    from types import SimpleNamespace
    from blmcp.agent_ops._toolcode_runtime import _context_mode, _selected_objects

    class ViewObjects(list):
        active = None

    active = SimpleNamespace(select_get=lambda **kw: True)
    other = SimpleNamespace(select_get=lambda **kw: False)
    context = SimpleNamespace(view_layer=SimpleNamespace(objects=ViewObjects([active, other])))
    assert _context_mode(context) == "OBJECT"
    assert _selected_objects(context) == [active]
    context.selected_objects = []
    assert _selected_objects(context) == []


def test_stable_project_numbers_and_continuation(project, monkeypatch):
    from blmcp import naming
    from blmcp.agent_ops._bridge import wrap_fallback_code
    from blmcp.session_context import use_session

    sid, pid = project
    monkeypatch.setattr(continuity, "_copy", lambda *a, **kw: ("abc", 3))

    def run(instance, name="object_create", **payload):
        with use_session(sid):
            return continuity.record(sid, instance, name, {}, lambda: {"ok": True, **payload})["history_step"]

    first = run("a")
    parallel = run("b")
    assert (first["version_code"], parallel["version_code"]) == ("V001", "V002")
    assert first["step_code"] == parallel["step_code"] == "S0001"
    # A failed checkpoint does not advance the number.
    continuity.record(sid, "a", "history_checkpoint", {}, lambda: {"ok": False})
    cp = run("a", "history_checkpoint", label="屋顶", checkpoint_id="cp")
    assert (cp["version_code"], cp["step_code"]) == ("V001", "S0003")
    assert run("b")["version_code"] == "V002"
    assert run("a")["version_code"] == "V003"
    page = projects.read(pid, version_id="V001", offset=1, limit=1)
    assert page["steps"][0]["step_code"] == "S0002"
    assert page["steps"][0]["version_state"] == "CHECKPOINT"
    assert continuity.history(sid, "V001")["steps"][0]["step_id"] == cp["step_id"]
    path = projects.write(sid, pid, "进展.md", "文字", version_id="V001")["path"]
    assert Path(path).parent.name == "V001"
    assert projects.read(pid, "进展.md", first["version_id"])["text"] == "文字"
    assert projects.read(pid)["documents"][0]["version_code"] == "V001"
    assert "_V001_S0003_" in projects.output_path(sid, "备份.blend", checkpoint="cp")
    assert len(projects.read(pid)["versions"]) == 3
    with use_session(sid), naming.bind(first):
        artifact = projects.output_path(sid, "roof_V9.blend")
        assert artifact.endswith("_V001_S0001_roof.blend")
        assert "BLMCP_ARTIFACT_PREFIX" in wrap_fallback_code("result = {}")
        assert naming.script_prefix() + "roof.blend" == artifact
    assert naming.script_prefix() is None
    with naming.bind(parallel):
        path = projects.output_path(sid, artifact)
        assert path.endswith("_V002_S0001_roof.blend")
        assert "V001" not in path
    store.close_session(sid)
    sid = projects.checkout(pid, "next")["session_id"]
    assert run("c")["version_code"] == "V004"


def test_long_unicode_names_and_default_preview(project):
    from blmcp import naming

    codes = {"version_code": "V1000", "step_code": "S10000"}
    base = "瓦" * 48 + "-0123456789"
    name = naming.artifact(Path("颜色" * 24 + ".blend"), base, codes)
    assert len(name.name.encode()) <= 248 and name.name.endswith(".blend")
    assert "V1000_S10000" in name.name
    picture = naming.artifact(Path("preview-" + "a" * 32 + ".png"), base, codes)
    assert picture.name.endswith("_V1000_S10000_preview.png")


def test_guard_existing_work_and_renamed_milestones(project):
    work = store.open_session("海岛 Seaside · 港口")
    pid = work["project"]["project_id"]
    folders = set(projects.root().iterdir())
    for label in ("海岛 Seaside · 树木", "海岛 V6 · 本地交接", "海岛Ｖ７", "海岛第二版", "SEASIDE-v008",
                  "Seaside · 街区", "海岛交接文档", "海岛 Seaside", "海岛城市建模 V7", "V8 海岛扩建", pid):
        response = store.open_session(label, make_default=True)
        assert response["error"]["code"] == "PROJECT_SELECTION_REQUIRED", label
        assert response["candidates"] == [{"project_id": pid, "name": work["name"], "in_use": True}]
        assert work["session_id"] not in str(response)
    assert store.open_session("海岛", distinct_from=project[1])["error"]["code"] == "INVALID_PROJECT_REFERENCE"
    assert store.open_session("V7 本地交接文档")["error"]["code"] == "PROJECT_TITLE_REQUIRED"
    assert set(projects.root().iterdir()) == folders
    assert len(store.list_sessions()["sessions"]) == 2
    assert not store.session_status()["ok"]
    store.close_session(work["session_id"])
    assert store.open_session("海岛 V7")["candidates"][0]["in_use"] is False
    assert projects.checkout(pid, "为下一版写交接")["project"]["project_id"] == pid


def test_creation_race_does_not_fragment_project(project):
    with ThreadPoolExecutor(8) as workers:
        results = list(workers.map(lambda i: store.open_session(f"海港 · 地块{i}"), range(8)))
    assert sum(r["ok"] for r in results) == 1
    winner = next(r["project"]["project_id"] for r in results if r["ok"])
    assert all(r["candidates"][0]["project_id"] == winner for r in results if not r["ok"])
    assert len(list(projects.root().iterdir())) == 2  # including the fixture
    assert len(store.list_sessions()["sessions"]) == 2


def test_handoff_requires_explicit_source_and_exposes_parent(project, monkeypatch):
    from blmcp import lifecycle
    sid, pid = project
    monkeypatch.setattr(continuity, "_copy", lambda *a, **kw: ("abc", 3))
    cp = continuity.record(sid, "a", "history_checkpoint", {}, lambda: {
        "ok": True, "checkpoint_id": "cp", "label": "场景交付"})["history_step"]
    later = continuity.record(sid, "a", "execute_blender_code", {}, lambda: {"ok": True})["history_step"]
    store.close_session(sid)
    handoff = projects.checkout(pid, "同一项目")
    new = handoff["session_id"]
    assert handoff["latest_checkpoint"]["step_id"] == cp["step_id"]
    assert handoff["latest_saved_step"]["step_id"] == later["step_id"]
    for resume in (True, False):
        with pytest.raises(LaunchError) as exc:
            lifecycle._recovery_source(new, "background", None, resume)
        assert exc.value.code == "RESUME_STEP_REQUIRED"
    source = lifecycle._recovery_source(new, "background", cp["step_id"], True)
    with store._transaction() as db:
        db.execute("""INSERT INTO launches(launch_id,session_id,request_id,action,mode,stage)
                      VALUES('a',?,'r','resume','background','BOUND')""", (new,))
        continuity.fork(db, "a", new, {"instance_id": "b"}, source)
    tip = projects.read(pid)["versions"][0]
    assert (tip["version_code"], tip["parent_version_code"], tip["parent_step_id"]) == (
        "V003", "V001", cp["step_id"])
    assert lifecycle._recovery_source(new, "background", None, True)["step_id"] == tip["saved_step_id"]
