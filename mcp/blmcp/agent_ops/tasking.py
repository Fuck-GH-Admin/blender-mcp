# SPDX-License-Identifier: GPL-3.0-or-later
"""Persistent local task lifecycle for long-running structured Blender operations.

Jobs run concurrently across instances. Each Blender remains a single
interactive scene. A running operation cannot be forcibly interrupted safely.
Queued jobs can be cancelled immediately. Running jobs report their actual outcome.
"""

from __future__ import annotations

import json
import inspect
from contextlib import contextmanager
import os
from pathlib import Path
import sqlite3
import threading
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any

from blmcp.agent_ops import _registry
from blmcp.agent_ops.scheduling import MUTATION_LOCK, WORKERS, RENDERS, busy
from blmcp.tools_helpers.blender_process import process_key
from blmcp.metrics import record_tool_call
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from blmcp.session_context import current_session_id, use_session
from blmcp.tools_helpers.connection import (
    BlenderRoutingError,
    BlenderTransportError,
    get_active_instance,
    use_instance,
)

__all__ = ("register",)

_TERMINAL = {"SUCCEEDED", "FAILED", "CANCELLED", "UNKNOWN_OUTCOME"}
_ALLOWED = {
    "object_create", "object_transform", "object_delete", "object_duplicate",
    "object_set_properties", "object_parent", "object_manage", "modifier_manage",
    "material_create_or_update", "material_assign", "camera_create_or_update",
    "camera_frame", "light_create_or_update", "render_configure", "render_preview",
    "project_save_copy", "project_export_model",
}
_LOCK = threading.RLock()
_EXECUTOR = ThreadPoolExecutor(max_workers=WORKERS, thread_name_prefix="blmcp-job")
_FUTURES: dict[str, Future[dict[str, Any]]] = {}
_SCHEMA_LOCK = threading.RLock()
_SCHEMA_READY_PATHS: set[str] = set()


_waiting: list[tuple[Future, tuple[Any, ...]]] = []
_running: set[str] = set()
_render_count = 0


def _dispatch() -> None:
    """Under _LOCK, dispatch FIFO per instance without tying up waiting threads."""
    global _render_count
    blocked = set(_running)
    for future, args in _waiting.copy():
        if len(_running) >= WORKERS:
            break
        if future.cancelled():
            _waiting.remove((future, args))
            continue
        instance_id = args[-1]["instance_id"]
        render = args[2] == "render_preview"
        if instance_id in blocked:
            continue
        blocked.add(instance_id)
        if render and _render_count >= RENDERS:
            continue
        _waiting.remove((future, args))
        _running.add(instance_id)
        _render_count += int(render)
        _EXECUTOR.submit(_worker, future, args, instance_id, render)


def _worker(future, args, instance_id, render):
    global _render_count
    try:
        if future.set_running_or_notify_cancel():
            try:
                future.set_result(_run(*args))
            except Exception as exc:
                future.set_exception(exc)
                with _db_session() as db:
                    db.execute("UPDATE jobs SET status='UNKNOWN_OUTCOME',finished_at=? "
                               "WHERE job_id=? AND status IN ('QUEUED','RUNNING','CANCEL_REQUESTED')",
                               (time.time(), args[0]))
    finally:
        with _LOCK:
            _running.discard(instance_id)
            _render_count -= int(render)
            _dispatch()


def _db_path() -> Path:
    override = os.environ.get("BLMCP_JOBS_DB")
    if override:
        path = Path(override).expanduser()
    elif os.environ.get("XDG_STATE_HOME"):
        path = Path(os.environ["XDG_STATE_HOME"]) / "super-blender-mcp" / "jobs.sqlite3"
    else:
        path = Path.home() / ".local" / "state" / "super-blender-mcp" / "jobs.sqlite3"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _create_jobs_table(db: sqlite3.Connection) -> None:
    db.execute("""
        CREATE TABLE jobs (
            job_id TEXT PRIMARY KEY,
            session_id TEXT NOT NULL DEFAULT 'legacy',
            request_id TEXT,
            tool TEXT NOT NULL,
            arguments_json TEXT NOT NULL,
            status TEXT NOT NULL,
            created_at REAL NOT NULL,
            started_at REAL,
            finished_at REAL,
            result_json TEXT,
            error TEXT,
            cancel_requested INTEGER NOT NULL DEFAULT 0,
            instance_json TEXT,
            instance_id TEXT,
            worker_pid INTEGER
        )
    """)


def _connect() -> sqlite3.Connection:
    path = _db_path()
    db = sqlite3.connect(path, timeout=15.0)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA busy_timeout=15000")
    key = str(path.resolve())

    if key not in _SCHEMA_READY_PATHS:
        with _SCHEMA_LOCK:
            if key not in _SCHEMA_READY_PATHS:
                db.execute("PRAGMA journal_mode=WAL")
                db.execute("PRAGMA synchronous=FULL")
                db.execute("BEGIN IMMEDIATE")
                try:
                    exists = db.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='jobs'"
                    ).fetchone()
                    if not exists:
                        _create_jobs_table(db)
                    else:
                        columns = {
                            row["name"] for row in db.execute("PRAGMA table_info(jobs)").fetchall()
                        }
                        unique_request_id = False
                        for index in db.execute("PRAGMA index_list(jobs)").fetchall():
                            if not index["unique"]:
                                continue
                            index_columns = [
                                row["name"] for row in db.execute(
                                    "PRAGMA index_info({})".format(index["name"])
                                ).fetchall()
                            ]
                            if index_columns == ["request_id"]:
                                unique_request_id = True
                                break

                        if "session_id" not in columns or unique_request_id:
                            db.execute("ALTER TABLE jobs RENAME TO jobs_legacy")
                            _create_jobs_table(db)
                            old_columns = {
                                row["name"] for row in db.execute("PRAGMA table_info(jobs_legacy)").fetchall()
                            }

                            def old(name: str, fallback: str = "NULL") -> str:
                                return name if name in old_columns else fallback

                            expressions = [
                                old("job_id"),
                                old("session_id", "'legacy'"),
                                old("request_id"),
                                old("tool"),
                                old("arguments_json"),
                                old("status"),
                                old("created_at"),
                                old("started_at"),
                                old("finished_at"),
                                old("result_json"),
                                old("error"),
                                old("cancel_requested", "0"),
                                old("instance_json"),
                                old("instance_id"),
                                old("worker_pid"),
                            ]
                            db.execute(
                                "INSERT INTO jobs(job_id,session_id,request_id,tool,arguments_json,status,created_at,"
                                "started_at,finished_at,result_json,error,cancel_requested,instance_json,instance_id,worker_pid) "
                                "SELECT {} FROM jobs_legacy".format(",".join(expressions))
                            )
                            db.execute("DROP TABLE jobs_legacy")
                        else:
                            if "instance_id" not in columns:
                                db.execute("ALTER TABLE jobs ADD COLUMN instance_id TEXT")
                            if "worker_pid" not in columns:
                                db.execute("ALTER TABLE jobs ADD COLUMN worker_pid INTEGER")

                    db.execute(
                        "CREATE UNIQUE INDEX IF NOT EXISTS idx_jobs_session_request "
                        "ON jobs(session_id,request_id) WHERE request_id IS NOT NULL"
                    )
                    db.execute(
                        "CREATE INDEX IF NOT EXISTS idx_jobs_session_status "
                        "ON jobs(session_id,status,created_at DESC)"
                    )
                    db.execute(
                        "CREATE INDEX IF NOT EXISTS idx_jobs_session_instance_status "
                        "ON jobs(session_id,instance_id,status)"
                    )
                    if "worker_key" not in {row["name"] for row in db.execute("PRAGMA table_info(jobs)")}:
                        db.execute("ALTER TABLE jobs ADD COLUMN worker_key TEXT")
                    db.commit()
                    _SCHEMA_READY_PATHS.add(key)
                except Exception:
                    db.rollback()
                    db.close()
                    raise

    db.execute("PRAGMA synchronous=FULL")
    return db


@contextmanager
def _db_session():
    db = _connect()
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def _pid_alive(pid: int | None) -> bool:
    if not pid or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _initialize() -> None:
    """Mark only jobs whose owning server process has actually exited as uncertain."""
    with _db_session() as db:
        rows = db.execute(
            "SELECT job_id,session_id,worker_pid,worker_key FROM jobs "
            "WHERE status IN ('QUEUED','RUNNING','CANCEL_REQUESTED')"
        ).fetchall()
        for row in rows:
            if (not _pid_alive(row["worker_pid"]) or (row["worker_key"] and process_key(row["worker_pid"]) != row["worker_key"])):
                db.execute(
                    "UPDATE jobs SET status='UNKNOWN_OUTCOME',finished_at=?,"
                    "error=COALESCE(error,'MCP worker process exited while this job was active') "
                    "WHERE job_id=? AND session_id=?",
                    (time.time(), row["job_id"], row["session_id"]),
                )


def _decode(row: sqlite3.Row) -> dict[str, Any]:
    result: dict[str, Any] = {
        "job_id": row["job_id"],
        "session_id": row["session_id"],
        "request_id": row["request_id"],
        "instance_id": row["instance_id"],
        "tool": row["tool"],
        "status": row["status"],
        "created_at": row["created_at"],
        "started_at": row["started_at"],
        "finished_at": row["finished_at"],
        "cancel_requested": bool(row["cancel_requested"]),
        "instance": json.loads(row["instance_json"]) if row["instance_json"] else None,
    }
    if row["result_json"]:
        result["result"] = json.loads(row["result_json"])
    if row["error"]:
        result["error"] = row["error"]
    return result


def _run(
    job_id: str,
    session_id: str,
    tool: str,
    arguments: dict[str, Any],
    instance: dict[str, Any],
) -> dict[str, Any]:
    started = time.time()
    with _LOCK, _db_session() as db:
        db.execute(
            "UPDATE jobs SET status='RUNNING',started_at=?,worker_pid=? "
            "WHERE job_id=? AND session_id=? AND status='QUEUED'",
            (started, os.getpid(), job_id, session_id),
        )
        row = db.execute(
            "SELECT status FROM jobs WHERE job_id=? AND session_id=?",
            (job_id, session_id),
        ).fetchone()
        if row is None or row["status"] != "RUNNING":
            if row is not None and row["status"] == "CANCEL_REQUESTED":
                db.execute(
                    "UPDATE jobs SET status='CANCELLED',finished_at=? WHERE job_id=? AND session_id=?",
                    (time.time(), job_id, session_id),
                )
            return {
                "ok": False,
                "error": {"code": "JOB_CANCELLED", "message": "Job was cancelled before execution."},
            }

    operation = _registry.get_operation(tool)
    if operation is None:
        result: dict[str, Any] = {
            "ok": False,
            "error": {
                "code": "UNKNOWN_OPERATION",
                "message": "Structured operation {!r} is not registered.".format(tool),
            },
        }
    else:
        try:
            scoped_session = None if session_id == "legacy" else session_id
            with use_session(scoped_session), use_instance(instance):
                result = operation(**arguments)
            if not isinstance(result, dict):
                result = {
                    "ok": False,
                    "error": {
                        "code": "INVALID_OPERATION_RESULT",
                        "message": "Operation returned a non-object result.",
                    },
                }
        except BlenderRoutingError as exc:
            result = {
                "ok": False,
                "error": {"code": exc.code, "message": str(exc), "recoverable": True},
            }
        except BlenderTransportError as exc:
            code = "UNKNOWN_OUTCOME" if exc.execution_may_have_started else exc.code
            result = {
                "ok": False,
                "error": {
                    "code": code,
                    "message": str(exc),
                    "recoverable": not exc.execution_may_have_started,
                    "suggested_action": (
                        "inspect_scene_before_submitting_another_mutation"
                        if exc.execution_may_have_started else "check_blender_connection"
                    ),
                },
            }
        except ConnectionError as exc:
            result = {
                "ok": False,
                "error": {
                    "code": "UNKNOWN_OUTCOME",
                    "message": "Blender connection failed while the operation may have been executing: {}".format(str(exc)[:400]),
                    "recoverable": False,
                    "suggested_action": "inspect_scene_before_submitting_another_mutation",
                },
            }
        except Exception as exc:  # pylint: disable=broad-exception-caught
            result = {
                "ok": False,
                "error": {
                    "code": "JOB_EXECUTION_FAILED",
                    "message": "{}: {}".format(type(exc).__name__, str(exc)[:500]),
                },
            }

    finished = time.time()
    error = result.get("error")
    if isinstance(error, dict) and error.get("code") == "UNKNOWN_OUTCOME":
        status = "UNKNOWN_OUTCOME"
    elif result.get("ok") is True:
        status = "SUCCEEDED"
    else:
        status = "FAILED"
    with _LOCK, _db_session() as db:
        db.execute(
            "UPDATE jobs SET status=?,finished_at=?,result_json=? "
            "WHERE job_id=? AND session_id=?",
            (status, finished, json.dumps(result, ensure_ascii=False, default=str), job_id, session_id),
        )
    return result


def _scope_session_id(session_id: str | None = None) -> str | None:
    if session_id:
        return session_id
    current = current_session_id()
    if current:
        return current
    if os.environ.get("BLMCP_REQUIRE_SESSION", "").strip().lower() in {"1", "true", "yes", "on"}:
        return None
    return "legacy"


def _submit(tool: str, arguments: dict[str, Any], request_id: str | None) -> dict[str, Any]:
    """Capture Session + Blender identity before a task enters the queue."""
    with MUTATION_LOCK:
        return _submit_locked(tool, arguments, request_id)


def _submit_locked(tool: str, arguments: dict[str, Any], request_id: str | None) -> dict[str, Any]:
    if "session_id" in arguments:
        return {"ok": False, "error": {"code": "INVALID_ARGUMENT", "message": "Jobs inherit their submitting session."}}
    if tool not in _ALLOWED:
        return {
            "ok": False,
            "error": {"code": "JOB_TOOL_NOT_ALLOWED", "message": "Only structured scene operations can be submitted as jobs."},
        }
    if _registry.get_operation(tool) is None:
        return {
            "ok": False,
            "error": {"code": "UNKNOWN_OPERATION", "message": "Operation {!r} is not registered in this profile.".format(tool)},
        }

    session_id = current_session_id()
    if session_id is None and os.environ.get("BLMCP_REQUIRE_SESSION", "").strip().lower() in {"1", "true", "yes", "on"}:
        return {
            "ok": False,
            "error": {"code": "SESSION_REQUIRED", "message": "Pass your active session_id. Check blender_projects_list for handoff."},
        }
    scope_id = session_id or "legacy"

    try:
        from blmcp.session_store import get_active_instance as stored_target
        instance = (stored_target(session_id) or {}) if session_id else get_active_instance()
    except (ConnectionError, ValueError) as exc:
        code = getattr(exc, "code", "BLENDER_INSTANCE_UNAVAILABLE")
        return {"ok": False, "error": {"code": code, "message": str(exc), "recoverable": True}}
    if not instance.get("reachable"):
        return {
            "ok": False,
            "error": {"code": "BLENDER_INSTANCE_UNAVAILABLE", "message": "No reachable Blender instance is selected.", "recoverable": True},
        }

    instance_identity = {
        "instance_id": instance.get("instance_id"),
        "host": instance.get("host"),
        "port": instance.get("port"),
    }
    instance_json = json.dumps(instance_identity, sort_keys=True, ensure_ascii=False, default=str)
    now = time.time()
    with _LOCK, _db_session() as db:
        if request_id:
            existing = db.execute(
                "SELECT * FROM jobs WHERE session_id=? AND request_id=?",
                (scope_id, request_id),
            ).fetchone()
            if existing:
                same = (
                    existing["tool"] == tool
                    and existing["arguments_json"] == json.dumps(arguments, sort_keys=True, ensure_ascii=False, default=str)
                    and existing["instance_json"] == instance_json
                )
                if not same:
                    return {
                        "ok": False,
                        "error": {
                            "code": "IDEMPOTENCY_KEY_CONFLICT",
                            "message": "request_id was already used for a different job in this session.",
                        },
                    }
                return {"ok": True, "already_submitted": True, **_decode(existing)}

        job_id = "job_" + uuid.uuid4().hex
        encoded = json.dumps(arguments, sort_keys=True, ensure_ascii=False, default=str)
        operation = _registry.get_operation(tool)
        execution_arguments = dict(arguments)
        if operation is not None and "request_id" in inspect.signature(operation).parameters:
            execution_arguments.setdefault("request_id", request_id or job_id)
        db.execute(
            "INSERT INTO jobs(job_id,session_id,request_id,tool,arguments_json,status,created_at,"
            "instance_json,instance_id,worker_pid,worker_key) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                job_id, scope_id, request_id, tool, encoded, "QUEUED", now,
                instance_json, str(instance.get("instance_id")), os.getpid(), process_key(os.getpid()),
            ),
        )
        if len(_FUTURES) >= 256:
            for finished in [key for key, item in _FUTURES.items() if item.done()][:128]:
                _FUTURES.pop(finished, None)
        future = _FUTURES[job_id] = Future()
        _waiting.append((future, (job_id, scope_id, tool, execution_arguments, instance)))
        _dispatch()
    return {
        "ok": True,
        "job_id": job_id,
        "session_id": scope_id,
        "tool": tool,
        "status": "QUEUED",
        "created_at": now,
        "instance": instance,
    }


def has_active_jobs(session_id: str | None = None, instance_id: str | None = None) -> bool:
    """Check active work for a Session, optionally restricted to one Blender instance."""
    scope_id = _scope_session_id(session_id)
    if scope_id is None:
        # In strict mode, do not allow a caller with no identity to release resources.
        return True
    query = (
        "SELECT 1 FROM jobs WHERE session_id=? "
        "AND status IN ('QUEUED','RUNNING','CANCEL_REQUESTED')"
    )
    values: list[Any] = [scope_id]
    if instance_id is not None:
        query += " AND instance_id=?"
        values.append(instance_id)
    query += " LIMIT 1"
    with _db_session() as db:
        active = db.execute(query, values).fetchone() is not None
    return active or busy(scope_id, instance_id)


def _status(job_id: str, session_id: str | None = None) -> dict[str, Any]:
    scope_id = _scope_session_id(session_id)
    if scope_id is None:
        return {
            "ok": False,
            "error": {"code": "SESSION_REQUIRED", "message": "Pass your active session_id. Check blender_projects_list for handoff."},
        }
    with _db_session() as db:
        row = db.execute(
            "SELECT * FROM jobs WHERE job_id=? AND session_id=?",
            (job_id, scope_id),
        ).fetchone()
    if row is None:
        return {"ok": False, "error": {"code": "JOB_NOT_FOUND", "message": "Unknown job_id in this session."}}
    return {"ok": True, **_decode(row)}


def _cancel(job_id: str, session_id: str | None = None) -> dict[str, Any]:
    scope_id = _scope_session_id(session_id)
    if scope_id is None:
        return {
            "ok": False,
            "error": {"code": "SESSION_REQUIRED", "message": "Pass your active session_id. Check blender_projects_list for handoff."},
        }
    queued_cancelled = False
    running_request = False
    with _LOCK, _db_session() as db:
        row = db.execute(
            "SELECT * FROM jobs WHERE job_id=? AND session_id=?",
            (job_id, scope_id),
        ).fetchone()
        if row is None:
            return {"ok": False, "error": {"code": "JOB_NOT_FOUND", "message": "Unknown job_id in this session."}}
        if row["status"] in _TERMINAL:
            return {"ok": True, "already_terminal": True, **_decode(row)}
        future = _FUTURES.get(job_id)
        if row["status"] == "QUEUED" and future is not None and future.cancel():
            db.execute(
                "UPDATE jobs SET status='CANCELLED',finished_at=? WHERE job_id=? AND session_id=?",
                (time.time(), job_id, scope_id),
            )
            queued_cancelled = True
        else:
            db.execute(
                "UPDATE jobs SET cancel_requested=1,status='CANCEL_REQUESTED' WHERE job_id=? AND session_id=?",
                (job_id, scope_id),
            )
            running_request = True
    current = _status(job_id, scope_id)
    if queued_cancelled:
        return {"ok": True, "cancelled": True, **current}
    return {
        "ok": True,
        "cancelled": False,
        "cancel_requested": running_request,
        "message": "The Blender operation is already running. It cannot be forcibly stopped safely; query status until it reaches a terminal state.",
        **current,
    }


def register(mcp: FastMCP) -> None:
    _initialize()

    @mcp.tool(annotations=ToolAnnotations(title="Submit Blender Task", destructiveHint=True, idempotentHint=False))
    def task_submit(tool: str, arguments: dict[str, Any], request_id: str | None = None) -> dict[str, Any]:
        """Submit one structured Blender operation to the persistent local task queue. Allowed tools are listed in task_capabilities. Returns immediately with job_id."""
        started = time.monotonic()
        result = _submit(tool, arguments, request_id)
        record_tool_call("task_submit", {"tool": tool, "arguments": arguments, "request_id": request_id}, result, duration_ms=(time.monotonic()-started)*1000)
        return result

    @mcp.tool(annotations=ToolAnnotations(title="Blender Task Status", readOnlyHint=True))
    def task_status(job_id: str) -> dict[str, Any]:
        """Get the persisted state and result of a submitted Blender task."""
        return _status(job_id)

    @mcp.tool(annotations=ToolAnnotations(title="List Blender Tasks", readOnlyHint=True))
    def task_list(limit: int = 20, status: str | None = None) -> dict[str, Any]:
        """List recent persisted Blender tasks, optionally filtered by status."""
        if not 1 <= limit <= 100:
            return {"ok": False, "error": {"code": "INVALID_ARGUMENT", "message": "limit must be between 1 and 100."}}
        scope_id = _scope_session_id()
        if scope_id is None:
            return {
                "ok": False,
                "error": {"code": "SESSION_REQUIRED", "message": "Pass your active session_id. Check blender_projects_list for handoff."},
            }
        query = "SELECT * FROM jobs WHERE session_id=?"
        values: list[Any] = [scope_id]
        if status:
            query += " AND status=?"
            values.append(status.upper())
        query += " ORDER BY created_at DESC LIMIT ?"
        values.append(limit)
        with _db_session() as db:
            rows = db.execute(query, values).fetchall()
        return {"ok": True, "jobs": [_decode(row) for row in rows]}

    @mcp.tool(annotations=ToolAnnotations(title="Cancel Blender Task", destructiveHint=True, idempotentHint=True))
    def task_cancel(job_id: str) -> dict[str, Any]:
        """Cancel a queued task. For a running Blender operation, request cancellation; it cannot be forcibly interrupted and will report its actual final result."""
        return _cancel(job_id)

    @mcp.tool(annotations=ToolAnnotations(title="Task Capabilities", readOnlyHint=True))
    def task_capabilities() -> dict[str, Any]:
        """List structured operations accepted by the local task queue and explain cancellation semantics."""
        from blmcp import projects
        from blmcp.security.safe_code import _ALLOWED_IMPORT_ROOTS
        return {
            "ok": True,
            "allowed_operations": sorted(_ALLOWED),
            "safe_python_modules": sorted(_ALLOWED_IMPORT_ROOTS),
            "project_index": {"enabled": projects.enabled(), "tool": "blender_projects_list",
                              "root": str(projects.root()) if projects.enabled() else None,
                              "artifact_pattern": "<project>_V001_S0001_<title>.<ext>",
                              "script_output": "BLMCP_ARTIFACT_PREFIX + 'title.ext' when versioning is enabled"},
            "execution_concurrency": WORKERS,
            "per_instance_concurrency": 1,
            "render_concurrency": RENDERS,
            "queued_cancel": True,
            "running_cancel": "cooperative_request_only",
            "persistence": "sqlite; active jobs become UNKNOWN_OUTCOME after MCP server restart",
        }
