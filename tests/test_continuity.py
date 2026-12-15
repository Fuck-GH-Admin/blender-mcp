# SPDX-License-Identifier: GPL-3.0-or-later
"""No Blender or network access. Simulate process keys, files, and blocked operations."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import threading
from types import SimpleNamespace

import pytest

from blmcp import continuity, create_server, lifecycle, session_store as store
from blmcp.agent_ops import scheduling, tasking
from blmcp.session_context import use_session
from blmcp.state import get_runtime, reset_runtime
from blmcp.tools_helpers import blender_process as process, connection


def target(i):
    return dict(instance_id=f"i{i}", host="127.0.0.1", port=19000+i, pid=6000000+i,
                reachable=True, session_capable=True, is_background=True, is_saved=False, object_count=0)


@pytest.fixture
def scenes(tmp_path, monkeypatch):
    monkeypatch.setenv("BLMCP_SESSIONS_DB", str(tmp_path / "sessions.db"))
    monkeypatch.setenv("BLMCP_JOBS_DB", str(tmp_path / "jobs.db"))
    monkeypatch.delenv("BLMCP_RECOVERY_DIR", raising=False)
    ids = [store.open_session(str(i))["session_id"] for i in range(6)]
    for i, sid in enumerate(ids):
        assert store.acquire_instance(sid, [target(i)])["ok"]
    return ids


@pytest.fixture
def log(scenes, tmp_path, monkeypatch):
    monkeypatch.setenv("BLMCP_RECOVERY_DIR", str(tmp_path / "copies"))
    def save(code, strict_json):
        import ast
        path = next(k.value.value for k in ast.walk(ast.parse(code)) if isinstance(k, ast.keyword) and k.arg == "filepath")
        Path(path).write_bytes(b"contents")
        return {"status": "ok", "result": {"saved": True}}
    monkeypatch.setattr(connection, "send_code", save)
    return scenes[0]


def edit(session, name="object_create", result=None, args=None):
    with use_session(session):
        return continuity.record(session, "i0", name, args or {}, lambda: result or {"ok": True})


def test_version_log_checkpoint_parent_and_isolation(scenes, log):
    first = edit(log, args={"name": "Cube"})["history_step"]
    cp = edit(log, "history_checkpoint", {"ok": True, "label": "stage", "checkpoint_id": "cp_1", "branch": "main"})
    last = edit(log, "execute_blender_code", args={"code": "private script"})["history_step"]
    assert store.session_status(log)["recovery"]["active_instance_snapshot"]["step_id"] == last["step_id"]
    assert cp["history_step"]["version_id"] == first["version_id"] != last["version_id"]
    page = continuity.history(log, limit=1)
    assert len(page["versions"]) == 2 and page["steps"][0]["parent_step_id"] == cp["history_step"]["step_id"]
    assert "private script" not in str(page)
    assert len(continuity.history(log, before=page["next_before"])["steps"]) == 2
    assert continuity.history(log, first["version_id"])["steps"][1]["arguments"]["name"] == "Cube"
    assert not continuity.history(scenes[1])["steps"]
    with pytest.raises(process.LaunchError, match="No saved step"):
        continuity.source(scenes[1], step=first["step_id"])
    assert len(list(continuity._root().glob("*.blend"))) == 1


def test_unfinished_step_not_replayed_and_corrupt_blob_rejected(log):
    first = edit(log)["history_step"]
    continuity._begin(log, "i0", "object_delete", {})
    with store._transaction() as db:
        db.execute("UPDATE scene_steps SET worker_key='previous-boot:1' WHERE status='PENDING'")
    assert continuity.history(log)["steps"][0]["status"] == "UNKNOWN_OUTCOME"
    row = continuity.source(log)
    assert row["step_id"] == first["step_id"]
    copy = continuity.materialize(row)
    copy.write_bytes(b"modified")
    assert continuity.materialize(row).read_bytes() == b"contents"
    (copy.parent / (row["digest"] + ".blend")).write_bytes(b"broken")
    with pytest.raises(process.LaunchError, match="damaged"):
        continuity.materialize(row)


def test_low_space_keeps_previous_snapshot(log, monkeypatch):
    saved = edit(log)["history_step"]
    monkeypatch.setattr(continuity.shutil, "disk_usage", lambda path: SimpleNamespace(free=0))
    result = edit(log)
    assert result["ok"] and result["history_step"]["warning"] == "SNAPSHOT_LOW_SPACE"
    assert continuity.source(log)["step_id"] == saved["step_id"]


def test_restart_reloads_revision_and_receipt(log):
    with use_session(log):
        res = get_runtime().commit({"ok": True}, "r", "hash")
        edit(log, result=res, args={"request_id": "r"})
        reset_runtime()
        assert get_runtime().revision == 1
        assert get_runtime().completed_request("r", "hash")["status"] == "already_completed"


def test_real_mcp_dispatch_offloads_sync_work(scenes, monkeypatch):
    server = create_server("core")
    barrier = threading.Barrier(4, timeout=5)
    def fake(code, strict_json):
        barrier.wait()
        return {"status": "ok", "result": {"ok": True}}
    monkeypatch.setattr("blmcp.agent_ops._bridge.send_code", fake)
    async def dispatch():
        await asyncio.gather(*(server.call_tool("scene_summary", {"session_id": sid}) for sid in scenes[:4]))
    asyncio.run(dispatch())
    assert not barrier.broken


def test_fifo_cancel_and_cross_instance_parallelism(scenes, monkeypatch):
    started, lock, release = [], threading.Lock(), threading.Event()
    four = threading.Event()
    def work(name):
        with lock:
            started.append(name)
            if len(started) == 4:
                four.set()
        assert release.wait(7)
        return {"ok": True}
    monkeypatch.setattr(tasking._registry, "get_operation", lambda _: work)
    def submit(index, name, tool="object_create"):
        with use_session(scenes[index]):
            return tasking._submit(tool, {"name": name}, None)["job_id"]
    jobs = []
    try:
        jobs.append(submit(0, "first", "render_preview"))
        jobs.append(submit(0, "second"))
        cancelled = submit(0, "cancel")
        jobs.append(submit(1, "r2", "render_preview"))
        jobs.append(submit(2, "r3", "render_preview"))
        jobs.extend(submit(i, str(i)) for i in (3, 4, 5))
        assert four.wait(5)
        assert sorted(started) == ["3", "4", "first", "r2"]
        assert tasking._cancel(cancelled, scenes[0])["cancelled"]
        assert tasking._status(jobs[1], scenes[0])["status"] == "QUEUED"
        tasking._initialize()
        assert tasking._status(jobs[1], scenes[0])["status"] == "QUEUED"
    finally:
        release.set()
        for job in jobs:
            tasking._FUTURES.pop(job).result(timeout=8)
    assert len(started) == 7 and started.index("first") < started.index("second")


def test_direct_and_queued_share_one_instance(scenes, monkeypatch):
    started, release = threading.Event(), threading.Event()
    other = threading.Event()
    def object_create():
        started.set()
        assert release.wait(4)
        return {"ok": True}
    def direct():
        with use_session(scenes[0]):
            return scheduling.invoke(object_create, (), {})
    with ThreadPoolExecutor(max_workers=2) as pool:
        a = pool.submit(direct)
        assert started.wait(3)
        assert tasking.has_active_jobs(scenes[0], "i0")
        def second_call():
            other.set()
            return {"ok": True}
        def operation():
            return scheduling.invoke(second_call, (), {})
        monkeypatch.setattr(tasking._registry, "get_operation", lambda _: operation)
        with use_session(scenes[0]):
            job = tasking._submit("object_create", {}, None)
        assert not other.wait(0.2)
        release.set()
        assert a.result()["ok"]
        assert tasking._FUTURES.pop(job["job_id"]).result(timeout=4)["ok"]
        assert other.is_set()
    assert not tasking.has_active_jobs(scenes[0], "i0")


def test_auto_resume_after_process_loss_and_fork(log, monkeypatch):
    with store._transaction() as db:
        db.execute("""INSERT INTO launches(launch_id,session_id,request_id,stage,action,mode,port,
                   instance_id,pid,process_key) VALUES('old',?,'old','BOUND','launch','background',19000,'i0',6000000,'dead:42')""", (log,))
    step = edit(log)["history_step"]["step_id"]
    monkeypatch.setattr(process, "policy", lambda _: ("blender", [19000, 19010], 6, 10))
    monkeypatch.setattr(process, "port_free", lambda _: True)
    def spawn(exe, mode, port, working):
        assert working.read_bytes() == b"contents"
        return SimpleNamespace(pid=os.getpid(), poll=lambda: None)
    monkeypatch.setattr(process, "spawn", spawn)
    monkeypatch.setattr(process, "ready", lambda proc, mode, port, timeout, working:
                        dict(target(9), pid=proc.pid, port=port, is_saved=True))
    monkeypatch.setattr(connection, "verify_session_instance", lambda item: item)
    result = lifecycle.request(log, "recover", "background", connect=True)
    assert result["ok"] and result["restored_from"] == step and result["port"] == 19000
    assert not store.owns_instance(log, "i0")
    assert continuity.history(log)["steps"][0]["parent_step_id"] == step
    assert lifecycle.request(log, "recover", "background", connect=True) == result
