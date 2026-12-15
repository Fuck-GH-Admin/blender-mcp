# SPDX-License-Identifier: GPL-3.0-or-later
"""Persistent, exclusive ownership of local Blender instances by MCP sessions."""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
import uuid
from typing import Any, Iterator

_OWNER_KEY = "local"
_SESSION_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_SCHEMA_LOCK = threading.RLock()
_SCHEMA_READY_PATHS: set[str] = set()


def _db_path() -> Path:
    override = os.environ.get("BLMCP_SESSIONS_DB")
    if override:
        path = Path(override).expanduser()
    elif os.environ.get("XDG_STATE_HOME"):
        path = Path(os.environ["XDG_STATE_HOME"]) / "super-blender-mcp" / "sessions.sqlite3"
    else:
        path = Path.home() / ".local" / "state" / "super-blender-mcp" / "sessions.sqlite3"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _connect() -> sqlite3.Connection:
    path = _db_path()
    db = sqlite3.connect(path, timeout=15.0)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA busy_timeout=15000")
    db.execute("PRAGMA foreign_keys=ON")
    key = str(path.resolve())
    if key not in _SCHEMA_READY_PATHS:
        with _SCHEMA_LOCK:
            if key not in _SCHEMA_READY_PATHS:
                db.execute("PRAGMA journal_mode=WAL")
                db.execute("PRAGMA synchronous=FULL")
                db.executescript("""
                    CREATE TABLE IF NOT EXISTS sessions (
                        session_id TEXT PRIMARY KEY,
                        name TEXT NOT NULL,
                        status TEXT NOT NULL DEFAULT 'ACTIVE',
                        created_at REAL NOT NULL,
                        last_seen_at REAL NOT NULL,
                        active_instance_id TEXT
                    );
                    CREATE TABLE IF NOT EXISTS projects (
                        project_id TEXT PRIMARY KEY,
                        name TEXT NOT NULL,
                        folder TEXT UNIQUE NOT NULL,
                        created_at REAL NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS project_sessions (
                        session_id TEXT PRIMARY KEY REFERENCES sessions(session_id),
                        project_id TEXT NOT NULL REFERENCES projects(project_id)
                    );
                    CREATE INDEX IF NOT EXISTS project_members ON project_sessions(project_id);
                    CREATE TABLE IF NOT EXISTS scene_steps (
                        seq INTEGER PRIMARY KEY AUTOINCREMENT,
                        step_id TEXT UNIQUE NOT NULL,
                        session_id TEXT NOT NULL REFERENCES sessions(session_id),
                        instance_id TEXT NOT NULL,
                        version_id TEXT NOT NULL,
                        parent_step_id TEXT,
                        tool TEXT NOT NULL,
                        arguments TEXT NOT NULL,
                        status TEXT NOT NULL,
                        started REAL NOT NULL,
                        finished REAL,
                        worker_pid INTEGER, worker_key TEXT,
                        error_code TEXT, snapshot_error TEXT,
                        digest TEXT, size_bytes INTEGER, revision INTEGER,
                        checkpoint_id TEXT, label TEXT, branch TEXT,
                        request_id TEXT, fingerprint TEXT, receipt TEXT
                    );
                    CREATE INDEX IF NOT EXISTS steps_by_scene ON scene_steps(session_id,instance_id,seq);
                    CREATE INDEX IF NOT EXISTS steps_by_version ON scene_steps(session_id,version_id,seq);
                    CREATE INDEX IF NOT EXISTS version_sequence ON scene_steps(version_id,seq);
                    CREATE INDEX IF NOT EXISTS steps_by_request ON scene_steps(session_id,instance_id,request_id);
                    CREATE TABLE IF NOT EXISTS restored_launches (
                        launch_id TEXT PRIMARY KEY, source_step TEXT NOT NULL,
                        source_instance TEXT NOT NULL, branch_step TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS session_defaults (
                        owner_key TEXT PRIMARY KEY,
                        session_id TEXT NOT NULL REFERENCES sessions(session_id)
                    );
                    CREATE TABLE IF NOT EXISTS instance_ownership (
                        instance_id TEXT PRIMARY KEY,
                        session_id TEXT NOT NULL REFERENCES sessions(session_id),
                        host TEXT NOT NULL,
                        port INTEGER NOT NULL,
                        instance_json TEXT NOT NULL,
                        acquired_at REAL NOT NULL,
                        last_selected_at REAL NOT NULL,
                        UNIQUE(host, port)
                    );
                    CREATE TABLE IF NOT EXISTS launches (
                        launch_id TEXT PRIMARY KEY,
                        session_id TEXT NOT NULL REFERENCES sessions(session_id),
                        request_id TEXT NOT NULL,
                        action TEXT NOT NULL,
                        mode TEXT NOT NULL,
                        stage TEXT NOT NULL,
                        port INTEGER,
                        reserved INTEGER NOT NULL DEFAULT 0,
                        worker_pid INTEGER,
                        worker_key TEXT,
                        pid INTEGER,
                        process_key TEXT,
                        instance_id TEXT,
                        error_code TEXT,
                        message TEXT,
                        UNIQUE(session_id, request_id)
                    );
                    CREATE UNIQUE INDEX IF NOT EXISTS reserved_port ON launches(port) WHERE reserved=1;
                    CREATE INDEX IF NOT EXISTS managed_process ON launches(pid) WHERE pid IS NOT NULL;
                    CREATE INDEX IF NOT EXISTS idx_instance_owner_session
                        ON instance_ownership(session_id, last_selected_at DESC);
                    CREATE INDEX IF NOT EXISTS idx_sessions_status
                        ON sessions(status, last_seen_at DESC);
                """)
                _SCHEMA_READY_PATHS.add(key)
    db.execute("PRAGMA synchronous=FULL")
    return db


@contextmanager
def _transaction() -> Iterator[sqlite3.Connection]:
    db = _connect()
    try:
        db.execute("BEGIN IMMEDIATE")
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def _resolve_in_db(db: sqlite3.Connection, value: str) -> str:
    if value == "default":
        row = db.execute(
            "SELECT s.session_id FROM session_defaults d "
            "JOIN sessions s ON s.session_id=d.session_id "
            "WHERE d.owner_key=? AND s.status='ACTIVE'",
            (_OWNER_KEY,),
        ).fetchone()
        if row is None:
            raise ValueError("DEFAULT_SESSION_NOT_SET: No default Blender session has been configured.")
        return str(row["session_id"])
    if not isinstance(value, str) or not _SESSION_ID_RE.fullmatch(value):
        raise ValueError("INVALID_SESSION_ID: Supply your active session_id, or 'default'.")
    row = db.execute("SELECT status FROM sessions WHERE session_id=?", (value,)).fetchone()
    if row is None:
        raise ValueError("SESSION_NOT_FOUND: The requested Blender session does not exist.")
    if row["status"] != "ACTIVE":
        raise ValueError("SESSION_CLOSED: The requested Blender session is closed.")
    return value


def resolve_session_id(value: str) -> str:
    """Resolve a session token or the explicit default alias."""
    db = _connect()
    try:
        return _resolve_in_db(db, value)
    finally:
        db.close()


def open_session(name: str, make_default: bool = False, *, distinct_from: str | None = None) -> dict[str, Any]:
    label = name.strip() if isinstance(name, str) else ""
    if not label or len(label) > 80:
        return {
            "ok": False,
            "error": {"code": "INVALID_ARGUMENT", "message": "Session name must contain 1-80 characters."},
        }
    from blmcp import project_index, projects

    session_id = uuid.uuid4().hex
    now = time.time()
    with _transaction() as db:
        if projects.enabled():
            # Check and create under the same write lock, including directory creation.
            conflict = project_index.check_creation(db, label, distinct_from)
            if conflict:
                return conflict
        db.execute(
            "INSERT INTO sessions(session_id,name,status,created_at,last_seen_at) "
            "VALUES(?,?,'ACTIVE',?,?)",
            (session_id, label, now, now),
        )
        project = projects.attach(db, session_id, label, now) if projects.enabled() else None
        if make_default:
            db.execute(
                "INSERT INTO session_defaults(owner_key,session_id) VALUES(?,?) "
                "ON CONFLICT(owner_key) DO UPDATE SET session_id=excluded.session_id",
                (_OWNER_KEY, session_id),
            )
    return {
        "ok": True,
        "session_id": session_id,
        "name": label,
        "project": project,
        "status": "ACTIVE",
        "is_default": make_default,
        "owned_instances": [],
    }


def list_sessions() -> dict[str, Any]:
    """List session metadata without exposing bearer session IDs."""
    db = _connect()
    try:
        rows = db.execute("""
            SELECT s.session_id, s.name, s.status, s.created_at, s.last_seen_at,
                   s.active_instance_id, m.project_id, COUNT(i.instance_id) AS instance_count,
                   CASE WHEN d.session_id IS NULL THEN 0 ELSE 1 END AS is_default
            FROM sessions s
            LEFT JOIN project_sessions m ON m.session_id=s.session_id
            LEFT JOIN instance_ownership i ON i.session_id=s.session_id
            LEFT JOIN session_defaults d ON d.session_id=s.session_id AND d.owner_key=?
            GROUP BY s.session_id
            ORDER BY s.created_at DESC
        """, (_OWNER_KEY,)).fetchall()
        return {
            "ok": True,
            "sessions": [
                {
                    "session_hint": str(row["session_id"])[:8],
                    "project_id": row["project_id"],
                    "name": row["name"],
                    "status": row["status"],
                    "created_at": row["created_at"],
                    "last_seen_at": row["last_seen_at"],
                    "active_instance_id": row["active_instance_id"],
                    "instance_count": row["instance_count"],
                    "is_default": bool(row["is_default"]),
                }
                for row in rows
            ],
        }
    finally:
        db.close()


def set_default_session(session_id: str) -> dict[str, Any]:
    try:
        with _transaction() as db:
            resolved = _resolve_in_db(db, session_id)
            db.execute(
                "INSERT INTO session_defaults(owner_key,session_id) VALUES(?,?) "
                "ON CONFLICT(owner_key) DO UPDATE SET session_id=excluded.session_id",
                (_OWNER_KEY, resolved),
            )
            row = db.execute("SELECT name FROM sessions WHERE session_id=?", (resolved,)).fetchone()
        return {"ok": True, "session_id": resolved, "name": row["name"], "is_default": True}
    except ValueError as exc:
        code = str(exc).split(":", 1)[0]
        return {"ok": False, "error": {"code": code, "message": str(exc)}}


def session_status(session_id: str = "default") -> dict[str, Any]:
    try:
        resolved = resolve_session_id(session_id)
    except ValueError as exc:
        code = str(exc).split(":", 1)[0]
        return {"ok": False, "error": {"code": code, "message": str(exc)}}
    from blmcp import naming, projects
    db = _connect()
    try:
        row = db.execute("""
            SELECT s.*, CASE WHEN d.session_id IS NULL THEN 0 ELSE 1 END AS is_default
            FROM sessions s LEFT JOIN session_defaults d
              ON d.session_id=s.session_id AND d.owner_key=?
            WHERE s.session_id=?
        """, (_OWNER_KEY, resolved)).fetchone()
        instances = db.execute(
            "SELECT instance_id,host,port,instance_json,acquired_at,last_selected_at "
            "FROM instance_ownership WHERE session_id=? ORDER BY port",
            (resolved,),
        ).fetchall()
        last = db.execute(
            "SELECT seq,step_id,version_id,finished,tool FROM scene_steps WHERE session_id=? "
            "AND instance_id=? AND status='SUCCEEDED' AND digest IS NOT NULL ORDER BY seq DESC LIMIT 1",
            (resolved, row["active_instance_id"]),
        ).fetchone()
        return {
            "ok": True,
            "project": projects.for_session(resolved) if projects.enabled() else None,
            "recovery": {
                "enabled": bool(os.environ.get("BLMCP_RECOVERY_DIR")),
                "active_instance_snapshot": (dict(last, **naming.tags(db, naming.for_session(db, resolved), last))
                                             if last else None),
                "resume_tool": "blender_session_resume",
                "history_tool": "blender_version_history",
            },
            "session": {
                "session_id": resolved,
                "name": row["name"],
                "status": row["status"],
                "created_at": row["created_at"],
                "last_seen_at": row["last_seen_at"],
                "active_instance_id": row["active_instance_id"],
                "is_default": bool(row["is_default"]),
            },
            "owned_instances": [
                {
                    "instance_id": item["instance_id"],
                    "host": item["host"],
                    "port": item["port"],
                    "acquired_at": item["acquired_at"],
                    "last_selected_at": item["last_selected_at"],
                    "instance": json.loads(item["instance_json"]),
                }
                for item in instances
            ],
        }
    finally:
        db.close()


def list_owned_instances(session_id: str) -> list[dict[str, Any]]:
    resolved = resolve_session_id(session_id)
    db = _connect()
    try:
        rows = db.execute(
            "SELECT instance_json FROM instance_ownership WHERE session_id=? ORDER BY port",
            (resolved,),
        ).fetchall()
        return [json.loads(row["instance_json"]) for row in rows]
    finally:
        db.close()


def get_owned_instance(session_id: str, instance_id: str) -> dict[str, Any] | None:
    resolved = resolve_session_id(session_id)
    db = _connect()
    try:
        row = db.execute(
            "SELECT instance_json FROM instance_ownership WHERE session_id=? AND instance_id=?",
            (resolved, instance_id),
        ).fetchone()
        return json.loads(row["instance_json"]) if row else None
    finally:
        db.close()


def get_active_instance(session_id: str) -> dict[str, Any] | None:
    resolved = resolve_session_id(session_id)
    db = _connect()
    try:
        row = db.execute("""
            SELECT i.instance_json
            FROM sessions s
            JOIN instance_ownership i ON i.instance_id=s.active_instance_id
            WHERE s.session_id=? AND s.status='ACTIVE' AND i.session_id=?
        """, (resolved, resolved)).fetchone()
        if row is None:
            return None
        db.execute(
            "UPDATE sessions SET last_seen_at=? WHERE session_id=?",
            (time.time(), resolved),
        )
        db.commit()
        return json.loads(row["instance_json"])
    finally:
        db.close()


def reserved_ports() -> set[int]:
    db = _connect()
    try:
        return {row[0] for row in db.execute("SELECT port FROM launches WHERE reserved=1")}
    finally:
        db.close()


def instance_owners() -> dict[str, dict[str, Any]]:
    """Return non-secret owner metadata indexed by instance ID."""
    db = _connect()
    try:
        rows = db.execute("""
            SELECT i.instance_id,i.host,i.port,i.session_id,s.name
            FROM instance_ownership i
            JOIN sessions s ON s.session_id=i.session_id
            WHERE s.status='ACTIVE'
        """).fetchall()
        return {
            str(row["instance_id"]): {
                "session_id": row["session_id"],
                "session_name": row["name"],
                "session_hint": str(row["session_id"])[:8],
                "host": row["host"],
                "port": row["port"],
            }
            for row in rows
        }
    finally:
        db.close()


def owns_instance(session_id: str, instance_id: str) -> bool:
    resolved = resolve_session_id(session_id)
    db = _connect()
    try:
        return db.execute(
            "SELECT 1 FROM instance_ownership WHERE session_id=? AND instance_id=?",
            (resolved, instance_id),
        ).fetchone() is not None
    finally:
        db.close()


def acquire_instance(
    session_id: str,
    instances: list[dict[str, Any]],
    instance_id: str | None = None,
) -> dict[str, Any]:
    """Acquire another available instance, preferring the lowest port.

    Automatic acquisition skips instances already owned by this session so a
    second call obtains another Blender. Explicit acquisition is idempotent and
    may re-select an instance already owned by the same session.
    """
    try:
        resolved = resolve_session_id(session_id)
    except ValueError as exc:
        code = str(exc).split(":", 1)[0]
        return {"ok": False, "error": {"code": code, "message": str(exc)}}

    with _transaction() as db:
        return _acquire_in_db(db, resolved, instances, instance_id)


def _acquire_in_db(
    db: sqlite3.Connection,
    resolved: str,
    instances: list[dict[str, Any]],
    instance_id: str | None = None,
) -> dict[str, Any]:
    """Share the allocation transaction with managed launch completion."""
    ordered = sorted(
        (item for item in instances if instance_id is None or item.get("instance_id") == instance_id),
        key=lambda item: (int(item.get("port", 65536)), str(item.get("instance_id", ""))),
    )
    if instance_id is not None and not ordered:
        return {
            "ok": False,
            "error": {"code": "INSTANCE_NOT_FOUND", "message": "The requested Blender instance is not currently discoverable."},
        }
    if not ordered:
        return {
            "ok": False,
            "error": {"code": "NO_AVAILABLE_INSTANCE", "message": "No Blender Add-on instance is currently discoverable."},
        }

    unsupported = 0
    busy = 0
    now = time.time()
    session = db.execute(
        "SELECT status FROM sessions WHERE session_id=?",
        (resolved,),
    ).fetchone()
    if session is None or session["status"] != "ACTIVE":
        return {"ok": False, "error": {"code": "SESSION_CLOSED", "message": "The Blender session is no longer active."}}
    for item in ordered:
        if not item.get("reachable") or not item.get("session_capable"):
            unsupported += 1
            if instance_id is not None:
                return {
                    "ok": False,
                    "error": {
                        "code": "INSTANCE_CAPABILITY_REQUIRED",
                        "message": "This Blender Add-on does not support identity-bound execution. Update and restart the Add-on before assigning it to a session.",
                    },
                }
            continue
        identity = str(item.get("instance_id") or "")
        host = str(item.get("host") or "")
        port = int(item.get("port") or 0)
        if not identity or not host or not 1024 <= port <= 65535:
            continue
        # Reserved ports stay private even between Add-on readiness and binding.
        if db.execute("SELECT 1 FROM launches WHERE reserved=1 AND port=?", (port,)).fetchone():
            busy += 1
            continue
        # All Session targets are local. "localhost" and 127.0.0.1 must
        # never turn a stale lease into two owners of the same endpoint.
        endpoint_owner = db.execute(
            "SELECT instance_id,session_id FROM instance_ownership WHERE port=?",
            (port,),
        ).fetchone()
        if endpoint_owner is not None and endpoint_owner["instance_id"] != identity:
            busy += 1
            if instance_id is not None:
                return {
                    "ok": False,
                    "error": {
                        "code": "INSTANCE_ID_CHANGED",
                        "message": "A different Blender identity still owns this host/port. Inspect the old session and explicitly release its stale ownership before reassigning the endpoint.",
                    },
                }
            continue
        owner = db.execute(
            "SELECT session_id,host,port FROM instance_ownership WHERE instance_id=?",
            (identity,),
        ).fetchone()
        if owner is not None:
            if owner["session_id"] != resolved:
                busy += 1
                if instance_id is not None:
                    return {
                        "ok": False,
                        "error": {"code": "INSTANCE_IN_USE", "message": "This Blender instance is owned by another session."},
                    }
                continue
            # Same stable instance identity may have moved to a new port.
            if owner["host"] != host or int(owner["port"]) != port:
                db.execute(
                    "UPDATE instance_ownership SET host=?,port=?,instance_json=? WHERE instance_id=?",
                    (host, port, json.dumps(item, sort_keys=True, ensure_ascii=False, default=str), identity),
                )
            else:
                db.execute(
                    "UPDATE instance_ownership SET instance_json=? WHERE instance_id=?",
                    (json.dumps(item, sort_keys=True, ensure_ascii=False, default=str), identity),
                )
            if instance_id is None:
                continue
            db.execute(
                "UPDATE sessions SET active_instance_id=?,last_seen_at=? WHERE session_id=?",
                (identity, now, resolved),
            )
            db.execute(
                "UPDATE instance_ownership SET last_selected_at=? WHERE instance_id=?",
                (now, identity),
            )
            return {"ok": True, "instance": item, "already_owned": True}
        encoded = json.dumps(item, sort_keys=True, ensure_ascii=False, default=str)
        try:
            db.execute(
                "INSERT INTO instance_ownership(instance_id,session_id,host,port,instance_json,acquired_at,last_selected_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (identity, resolved, host, port, encoded, now, now),
            )
        except sqlite3.IntegrityError:
            busy += 1
            continue
        db.execute(
            "UPDATE sessions SET active_instance_id=?,last_seen_at=? WHERE session_id=?",
            (identity, now, resolved),
        )
        return {"ok": True, "instance": item, "already_owned": False}
    if instance_id is not None and busy:
        return {
            "ok": False,
            "error": {"code": "INSTANCE_IN_USE", "message": "The requested Blender instance is already owned or its endpoint is held by another session."},
        }
    if unsupported and not busy:
        return {
            "ok": False,
            "error": {
                "code": "INSTANCE_CAPABILITY_REQUIRED",
                "message": "No discovered Blender instance supports identity-bound execution. Update and restart the Add-on in each Blender process.",
            },
        }
    return {
        "ok": False,
        "error": {
            "code": "NO_AVAILABLE_INSTANCE",
            "message": "No unowned, session-capable Blender instance is available. Start another Blender or release an instance.",
            "recoverable": True,
        },
    }


def select_owned_instance(session_id: str, instance_id: str) -> dict[str, Any]:
    try:
        resolved = resolve_session_id(session_id)
    except ValueError as exc:
        code = str(exc).split(":", 1)[0]
        return {"ok": False, "error": {"code": code, "message": str(exc)}}
    now = time.time()
    with _transaction() as db:
        row = db.execute(
            "SELECT instance_json FROM instance_ownership WHERE session_id=? AND instance_id=?",
            (resolved, instance_id),
        ).fetchone()
        if row is None:
            owner = db.execute(
                "SELECT 1 FROM instance_ownership WHERE instance_id=?",
                (instance_id,),
            ).fetchone()
            code = "INSTANCE_IN_USE" if owner else "INSTANCE_NOT_OWNED"
            message = (
                "This Blender instance belongs to another session."
                if owner else "Acquire this Blender instance before selecting it."
            )
            return {"ok": False, "error": {"code": code, "message": message}}
        db.execute(
            "UPDATE sessions SET active_instance_id=?,last_seen_at=? WHERE session_id=?",
            (instance_id, now, resolved),
        )
        db.execute(
            "UPDATE instance_ownership SET last_selected_at=? WHERE instance_id=?",
            (now, instance_id),
        )
        return {"ok": True, "selected_instance": json.loads(row["instance_json"])}


def clear_active_instance(session_id: str) -> dict[str, Any]:
    try:
        resolved = resolve_session_id(session_id)
    except ValueError as exc:
        code = str(exc).split(":", 1)[0]
        return {"ok": False, "error": {"code": code, "message": str(exc)}}
    with _transaction() as db:
        db.execute(
            "UPDATE sessions SET active_instance_id=NULL,last_seen_at=? WHERE session_id=?",
            (time.time(), resolved),
        )
    return {"ok": True, "selection_cleared": True, "ownership_retained": True}


def release_instance(session_id: str, instance_id: str) -> dict[str, Any]:
    try:
        resolved = resolve_session_id(session_id)
    except ValueError as exc:
        code = str(exc).split(":", 1)[0]
        return {"ok": False, "error": {"code": code, "message": str(exc)}}
    with _transaction() as db:
        row = db.execute(
            "SELECT host,port FROM instance_ownership WHERE session_id=? AND instance_id=?",
            (resolved, instance_id),
        ).fetchone()
        if row is None:
            return {
                "ok": False,
                "error": {"code": "INSTANCE_NOT_OWNED", "message": "This session does not own the requested Blender instance."},
            }
        db.execute("DELETE FROM instance_ownership WHERE instance_id=?", (instance_id,))
        session = db.execute(
            "SELECT active_instance_id FROM sessions WHERE session_id=?",
            (resolved,),
        ).fetchone()
        if session and session["active_instance_id"] == instance_id:
            next_row = db.execute(
                "SELECT instance_id FROM instance_ownership WHERE session_id=? "
                "ORDER BY last_selected_at DESC,port ASC LIMIT 1",
                (resolved,),
            ).fetchone()
            db.execute(
                "UPDATE sessions SET active_instance_id=?,last_seen_at=? WHERE session_id=?",
                (next_row["instance_id"] if next_row else None, time.time(), resolved),
            )
    return {
        "ok": True,
        "released_instance_id": instance_id,
        "released_endpoint": {"host": row["host"], "port": row["port"]},
    }


def close_session(session_id: str) -> dict[str, Any]:
    try:
        resolved = resolve_session_id(session_id)
    except ValueError as exc:
        code = str(exc).split(":", 1)[0]
        return {"ok": False, "error": {"code": code, "message": str(exc)}}
    with _transaction() as db:
        if db.execute(
            "SELECT 1 FROM launches WHERE session_id=? AND stage IN ('REQUESTED','RESERVED','STARTING','ADDON_READY')",
            (resolved,),
        ).fetchone():
            return {"ok": False, "error": {"code": "SESSION_BUSY", "message": "Check launch status before closing."}}
        row = db.execute("SELECT name FROM sessions WHERE session_id=?", (resolved,)).fetchone()
        count = db.execute(
            "SELECT COUNT(*) AS n FROM instance_ownership WHERE session_id=?",
            (resolved,),
        ).fetchone()["n"]
        db.execute("DELETE FROM instance_ownership WHERE session_id=?", (resolved,))
        db.execute(
            "DELETE FROM session_defaults WHERE owner_key=? AND session_id=?",
            (_OWNER_KEY, resolved),
        )
        db.execute(
            "UPDATE sessions SET status='CLOSED',active_instance_id=NULL,last_seen_at=? WHERE session_id=?",
            (time.time(), resolved),
        )
    return {
        "ok": True,
        "session_id": resolved,
        "name": row["name"],
        "released_instance_count": int(count),
        "status": "CLOSED",
    }


def touch_session(session_id: str) -> None:
    with _transaction() as db:
        db.execute(
            "UPDATE sessions SET last_seen_at=? WHERE session_id=? AND status='ACTIVE'",
            (time.time(), session_id),
        )
