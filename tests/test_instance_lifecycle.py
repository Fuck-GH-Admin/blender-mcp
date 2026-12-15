# SPDX-License-Identifier: GPL-3.0-or-later
"""Offline process and lease tests. No Blender executable or network required."""
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from blmcp import lifecycle
from blmcp import session_store as store
from blmcp.tools_helpers import blender_process as process
from blmcp.tools_helpers import connection


def instance(port):
    return {
        "port": port, "host": process.HOST, "pid": port, "instance_id": f"test-{port}",
        "reachable": True, "session_capable": True, "is_background": True, "is_saved": False, "object_count": 0,
    }


@pytest.fixture
def sessions(tmp_path, monkeypatch):
    monkeypatch.setenv("BLMCP_SESSIONS_DB", str(tmp_path / "sessions.db"))
    monkeypatch.setenv("BLMCP_LAUNCH_PORTS", "19901-19904")
    monkeypatch.setenv("BLMCP_LAUNCH_MODES", "gui,background")
    monkeypatch.setenv("BLMCP_LAUNCH_LIMIT", "2")
    monkeypatch.delenv("BLMCP_REUSE_PORTS", raising=False)
    monkeypatch.setattr(process, "_executable", lambda: "blender")
    monkeypatch.setattr(process, "port_free", lambda port: True)
    monkeypatch.setattr(process, "process_key", lambda pid: str(pid))
    monkeypatch.setattr(process, "spawn", lambda exe, mode, port: SimpleNamespace(pid=port, poll=lambda: None))
    monkeypatch.setattr(connection, "_probe_instance", lambda host, port, **kw: instance(port))
    monkeypatch.setattr(process, "_probe_instance", connection._probe_instance)
    return [store.open_session(name)["session_id"] for name in "AB"]


def launch(session, key="start", mode="background", connect=False):
    return lifecycle.request(session, key, mode, connect=connect)


def test_policy_and_errors(sessions, monkeypatch):
    a, b = sessions
    monkeypatch.delenv("BLMCP_LAUNCH_MODES")
    disabled = launch(a)
    assert disabled["error"]["code"] == "LAUNCH_DISABLED"
    monkeypatch.setenv("BLMCP_LAUNCH_MODES", "gui,background")
    assert launch(a) == disabled
    assert launch(a, connect=True)["error"]["code"] == "IDEMPOTENCY_KEY_CONFLICT"
    assert lifecycle.status(b, disabled["launch_id"])["error"]["code"] == "LAUNCH_NOT_FOUND"
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    assert launch(a, "gui", "gui")["error"]["code"] == "GUI_UNAVAILABLE"
    monkeypatch.setattr(process, "_executable", lambda: None)
    assert process.installations()["installations"] == []
    assert launch(b)["error"]["code"] == "BLENDER_NOT_INSTALLED"


def test_reuse_and_release(sessions):
    a, b = sessions
    result = launch(a, connect=True)
    assert result["ok"] and result["active"]
    assert launch(a, connect=True)["launch_id"] == result["launch_id"]
    assert launch(a, "second", connect=True)["instance_id"] == result["instance_id"]
    assert store.release_instance(a, result["instance_id"])["ok"]
    assert launch(a, connect=True)["error"]["code"] == "INSTANCE_NOT_OWNED"
    assert launch(b, connect=True)["instance_id"] == result["instance_id"]
    assert not store.list_owned_instances(a)


def test_concurrent_sessions_and_reservation(sessions, monkeypatch):
    a, b = sessions
    wait = threading.Barrier(3, timeout=5)
    resume = threading.Event()
    original = process.ready

    def paused(*args):
        wait.wait()
        assert resume.wait(5)
        return original(*args)

    monkeypatch.setattr(process, "ready", paused)
    with ThreadPoolExecutor(2) as workers:
        futures = [workers.submit(launch, sid) for sid in sessions]
        wait.wait()
        try:
            assert launch(a)["stage"] == "STARTING"
            assert not store.acquire_instance(b, [instance(19901)])["ok"]
            assert store.close_session(a)["error"]["code"] == "SESSION_BUSY"
            assert launch(b, "extra")["error"]["code"] == "LAUNCH_LIMIT"
        finally:
            resume.set()
    results = [f.result() for f in futures]
    assert all(r["ok"] for r in results)
    assert {r["port"] for r in results} == {19901, 19902}
    assert launch(a, "extra")["error"]["code"] == "LAUNCH_LIMIT"


@pytest.mark.parametrize("failure,code", [
    ("wrong_pid", "PORT_CONFLICT"), ("old", "INSTANCE_CAPABILITY_REQUIRED"),
    ("exit", "ADDON_NOT_READY"), ("timeout", "LAUNCH_TIMEOUT"),
])
def test_wrong_addon_or_process(sessions, monkeypatch, failure, code):
    a, b = sessions
    if failure == "exit":
        monkeypatch.setattr(process, "spawn", lambda *args: SimpleNamespace(pid=19901, poll=lambda: 1))
    elif failure == "timeout":
        class Clock:
            ticks = iter([0, 31])
            monotonic = lambda: next(Clock.ticks)
        monkeypatch.setattr(process, "time", Clock)
    else:
        value = instance(19901)
        value.update({"pid": 42} if failure == "wrong_pid" else {"session_capable": False})
        monkeypatch.setattr(process, "_probe_instance", lambda *args, **kw: value)
    result = launch(a)
    assert result["error"]["code"] == code
    assert not store.list_owned_instances(a)
    assert launch(a) == result
    assert not store.acquire_instance(b, [instance(19901)])["ok"]


def test_stale_lease_and_port_contention(sessions, monkeypatch):
    a, b = sessions
    store.acquire_instance(a, [instance(19901)])
    monkeypatch.setattr(process, "port_free", lambda port: port == 19903)
    assert launch(b)["port"] == 19903
    assert launch(a)["error"]["code"] == "PORT_CONFLICT"
    assert store.get_active_instance(a)["instance_id"] == "test-19901"


def test_restart_no_replay_or_port_reassignment(sessions, monkeypatch):
    a, b = sessions
    result = launch(a)
    monkeypatch.setattr(process, "process_key", lambda pid: "recycled" if pid == 19901 else str(pid))
    assert lifecycle.status(a, result["launch_id"])["error"]["code"] == "BLENDER_INSTANCE_UNAVAILABLE"
    assert launch(b)["port"] == 19902
    assert launch(a)["launch_id"] == result["launch_id"]
    assert store.owns_instance(a, result["instance_id"])


def test_interrupted_spawn_stays_unknown(sessions):
    a, b = sessions
    key, _ = lifecycle._begin(a, "start", "launch", "background")
    with store._transaction() as db:
        db.execute("UPDATE launches SET stage='STARTING',worker_key='dead',reserved=1,port=19901")
    assert launch(a)["stage"] == "UNKNOWN_OUTCOME"
    assert lifecycle.status(a, key)["error"]["code"] == "UNKNOWN_OUTCOME"
    assert launch(b)["port"] == 19902


def test_personal_saved_project_not_auto_acquired(sessions, monkeypatch):
    monkeypatch.setenv("BLMCP_REUSE_PORTS", "19900")
    monkeypatch.setattr(connection, "_probe_instance", lambda host, port, **kw: dict(instance(port), is_saved=port == 19900))
    assert launch(sessions[0], connect=True)["port"] == 19901


def test_request_across_processes(sessions):
    """Two real clients race for one durable request. No process spawns Blender."""
    import subprocess
    import sys

    code = """
import json, sys
from blmcp.lifecycle import _begin
print(json.dumps(_begin(sys.stdin.readline().strip(), "same", "launch", "gui")))
"""
    import json

    def start(_):
        result = subprocess.run([sys.executable, "-c", code], text=True, capture_output=True,
                                input=sessions[0], timeout=20, check=True)
        return json.loads(result.stdout)

    with ThreadPoolExecutor(2) as workers:
        results = list(workers.map(start, range(2)))
    assert results[0][0] == results[1][0]
    assert {r[1] for r in results} == {True, False}


def test_reserved_endpoint_and_localhost_alias(sessions):
    a, b = sessions
    old = dict(instance(19901), host="localhost")
    assert store.acquire_instance(a, [old])["ok"]
    replacement = dict(instance(19901), instance_id="replacement")
    assert store.acquire_instance(b, [replacement], "replacement")["error"]["code"] == "INSTANCE_ID_CHANGED"


def test_configuration_and_process_arguments(monkeypatch, tmp_path):
    from unittest.mock import Mock

    monkeypatch.setenv("BLMCP_LAUNCH_SYSTEMD_SCOPE", "1")
    monkeypatch.setenv("UNRELATED_VAR", "unrelated")
    monkeypatch.setattr(process.subprocess, "run", lambda *args, **kw: SimpleNamespace(
        stdout="WAYLAND_DISPLAY=wayland-0\nXDG_SESSION_TYPE=wayland\nUNRELATED_VAR=ignored\n"
    ))
    monkeypatch.setattr(process.tempfile, "mkdtemp", lambda **kw: str(tmp_path / "config"))
    popen = Mock()
    monkeypatch.setattr(process.subprocess, "Popen", popen)
    process.spawn("/fixed/blender", "gui", 19901)
    args, kwargs = popen.call_args
    assert args[0][:5] == ["systemd-run", "--user", "--quiet", "--scope", "/fixed/blender"]
    assert "--factory-startup" in args[0] and "--disable-autoexec" in args[0]
    assert kwargs["env"]["WAYLAND_DISPLAY"] == "wayland-0"
    assert "UNRELATED_VAR" not in kwargs["env"]
    assert not kwargs.get("shell")
    process.spawn("/fixed/blender", "background", 19903)
    args, kwargs = popen.call_args
    assert args[0][-6:] == ["--command", "blender_mcp", "--host", "127.0.0.1", "--port", "19903"]
    assert "WAYLAND_DISPLAY" not in kwargs["env"]


def test_six_managed_slots_across_sessions(sessions, monkeypatch):
    monkeypatch.setenv("BLMCP_LAUNCH_LIMIT", "6")
    monkeypatch.setenv("BLMCP_LAUNCH_PORTS", "19901-19909")
    others = [store.open_session("extra")["session_id"] for _ in range(5)]
    with ThreadPoolExecutor(max_workers=7) as pool:
        results = list(pool.map(launch, sessions + others))
    assert len({r["port"] for r in results if r["ok"]}) == 6
    assert [r["error"]["code"] for r in results if not r["ok"]] == ["LAUNCH_LIMIT"]
