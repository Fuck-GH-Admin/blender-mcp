# SPDX-License-Identifier: GPL-3.0-or-later
"""Explicit, user-invoked Blender project checkpoints with branch metadata.

This is a manual checkpoint facility, not an automatic write guard. It stores
complete .blend copies and never overwrites the active project or old history.
"""

from __future__ import annotations

from blmcp.agent_ops.scheduling import local_lock

import hashlib
from contextlib import contextmanager
import os
from pathlib import Path
import shutil
import sqlite3
import time
import uuid
from typing import Any

from blmcp.agent_ops import _registry
from blmcp.tools_helpers.connection import get_active_instance, use_instance
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

__all__ = ("register",)


def _root() -> Path:
    override = os.environ.get("BLMCP_HISTORY_DIR")
    if override:
        root = Path(override).expanduser()
    elif os.environ.get("XDG_DATA_HOME"):
        root = Path(os.environ["XDG_DATA_HOME"]) / "super-blender-mcp" / "history"
    else:
        root = Path.home() / ".local" / "share" / "super-blender-mcp" / "history"
    root.mkdir(parents=True, exist_ok=True)
    (root / "blobs").mkdir(exist_ok=True)
    return root


def _db() -> sqlite3.Connection:
    db = sqlite3.connect(_root() / "history.sqlite3", timeout=15.0)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA synchronous=FULL")
    db.executescript("""
        CREATE TABLE IF NOT EXISTS branches (
            name TEXT PRIMARY KEY,
            head_id TEXT,
            created_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS checkpoints (
            checkpoint_id TEXT PRIMARY KEY,
            parent_id TEXT,
            branch TEXT NOT NULL,
            label TEXT NOT NULL,
            created_at REAL NOT NULL,
            blob_hash TEXT NOT NULL,
            byte_size INTEGER NOT NULL,
            pinned INTEGER NOT NULL DEFAULT 0,
            source_path TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_checkpoints_branch_time
            ON checkpoints(branch, created_at DESC);
    """)
    db.execute("INSERT OR IGNORE INTO branches(name,head_id,created_at) VALUES('main',NULL,?)", (time.time(),))
    db.commit()
    return db


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(4 * 1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()




@contextmanager
def _db_session():
    db = _db()
    try:
        db.execute("BEGIN IMMEDIATE")
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def _branch_key(instance_id: str, branch: str) -> str:
    """Namespace a human branch name by the Blender process that owns it."""
    if "::" in branch:
        raise ValueError("Branch names cannot contain the reserved '::' separator.")
    return "{}::{}".format(instance_id, branch)


def _branch_display(value: str) -> tuple[str, str]:
    if "::" in value:
        instance_id, branch = value.split("::", 1)
        return instance_id, branch
    return "legacy", value

def _checkpoint(checkpoint_id: str) -> sqlite3.Row | None:
    with _db_session() as db:
        return db.execute("SELECT * FROM checkpoints WHERE checkpoint_id=?", (checkpoint_id,)).fetchone()


def register(mcp: FastMCP) -> None:
    @mcp.tool(annotations=ToolAnnotations(title="Create Scene Checkpoint", destructiveHint=True, idempotentHint=False))
    def history_checkpoint(label: str, branch: str = "main", pin: bool = False) -> dict[str, Any]:
        """Save a full .blend checkpoint. Branch heads are isolated per Blender process."""
        if not label.strip() or not branch.strip() or len(label) > 160 or len(branch) > 80 or "::" in branch:
            return {"ok": False, "error": {"code": "INVALID_ARGUMENT", "message": "label/branch must be non-empty and branch cannot contain the reserved separator."}}
        try:
            instance = get_active_instance()
        except (ConnectionError, ValueError) as ex:
            code = "BLENDER_INSTANCE_AMBIGUOUS" if "Multiple Blender instances found" in str(ex) else "BLENDER_INSTANCE_UNAVAILABLE"
            return {"ok": False, "error": {"code": code, "message": str(ex), "recoverable": True}}
        if not instance.get("reachable"):
            return {"ok": False, "error": {"code": "BLENDER_INSTANCE_UNAVAILABLE", "message": "No reachable Blender instance is selected.", "recoverable": True}}
        instance_id = str(instance["instance_id"])
        branch_key = _branch_key(instance_id, branch)
        if _registry.get_operation("project_save_copy") is None:
            return {"ok": False, "error": {"code": "PROJECT_SAVE_UNAVAILABLE", "message": "Project file operations are not registered in this profile."}}
        checkpoint_id = "cp_" + uuid.uuid4().hex
        temporary = _root() / (".pending-" + checkpoint_id + ".blend")
        try:
            with local_lock(), use_instance(instance):
                from blmcp.agent_ops.project_files import save_internal_copy
                saved = save_internal_copy(str(temporary))
                if saved.get("ok") is not True or not temporary.is_file():
                    temporary.unlink(missing_ok=True)
                    return {"ok": False, "error": saved.get("error", {"code": "CHECKPOINT_SAVE_FAILED", "message": "Blender did not create the checkpoint copy."})}
                digest = _sha256(temporary)
                size = temporary.stat().st_size
                blob = _root() / "blobs" / (digest + ".blend")
                if blob.exists() and _sha256(blob) == digest:
                    temporary.unlink()
                else:
                    os.replace(temporary, blob)
                now = time.time()
                with _db_session() as db:
                    branch_row = db.execute("SELECT head_id FROM branches WHERE name=?", (branch_key,)).fetchone()
                    if branch_row is None:
                        db.execute("INSERT INTO branches(name,head_id,created_at) VALUES(?,?,?)", (branch_key, None, now))
                        parent_id = None
                    else:
                        parent_id = branch_row["head_id"]
                    db.execute(
                        "INSERT INTO checkpoints(checkpoint_id,parent_id,branch,label,created_at,blob_hash,byte_size,pinned,source_path) VALUES(?,?,?,?,?,?,?,?,?)",
                        (checkpoint_id, parent_id, branch_key, label, now, digest, size, int(pin), saved.get("active_project_path")),
                    )
                    db.execute("UPDATE branches SET head_id=? WHERE name=?", (checkpoint_id, branch_key))
            return {
                "ok": True, "checkpoint_id": checkpoint_id, "parent_id": parent_id,
                "branch": branch, "instance_id": instance_id, "label": label, "blob_sha256": digest,
                "size_bytes": size, "pinned": pin, "created_at": now, "storage_path": str(blob),
            }
        except Exception as ex:  # pylint: disable=broad-exception-caught
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
            return {"ok": False, "error": {"code": "CHECKPOINT_FAILED", "message": "{}: {}".format(type(ex).__name__, str(ex)[:400])}}

    @mcp.tool(annotations=ToolAnnotations(title="List Scene Checkpoints", readOnlyHint=True))
    def history_list(branch: str | None = None, limit: int = 30) -> dict[str, Any]:
        """List checkpoints for the active Blender process only."""
        if not 1 <= limit <= 200:
            return {"ok": False, "error": {"code": "INVALID_ARGUMENT", "message": "limit must be between 1 and 200."}}
        try:
            instance = get_active_instance()
        except (ConnectionError, ValueError) as ex:
            return {"ok": False, "error": {"code": "BLENDER_INSTANCE_UNAVAILABLE", "message": str(ex), "recoverable": True}}
        if not instance.get("reachable"):
            return {"ok": False, "error": {"code": "BLENDER_INSTANCE_UNAVAILABLE", "message": "No reachable Blender instance is selected.", "recoverable": True}}
        instance_id = str(instance.get("instance_id", "legacy"))
        prefix = instance_id + "::"
        if branch is not None and ("::" in branch or len(branch) > 80):
            return {"ok": False, "error": {"code": "INVALID_ARGUMENT", "message": "branch cannot contain the reserved separator and must be at most 80 characters."}}
        with _db_session() as db:
            if branch is not None:
                rows = db.execute("SELECT * FROM checkpoints WHERE branch=? ORDER BY created_at DESC LIMIT ?", (_branch_key(instance_id, branch), limit)).fetchall()
            else:
                rows = db.execute("SELECT * FROM checkpoints WHERE substr(branch,1,?)=? ORDER BY created_at DESC LIMIT ?", (len(prefix), prefix, limit)).fetchall()
            branch_rows = db.execute("SELECT name,head_id,created_at FROM branches WHERE substr(name,1,?)=? ORDER BY name", (len(prefix), prefix)).fetchall()
        from blmcp import naming, session_store
        from blmcp.session_context import current_session_id
        codes = {}
        sid = current_session_id()
        if sid:
            with session_store._transaction() as db:
                book = naming.for_session(db, sid)
                codes = {item["checkpoint_id"]: book[item["version_id"]]["version_code"]
                         for item in db.execute("""SELECT checkpoint_id, version_id FROM scene_steps
                             WHERE session_id=? AND instance_id=? AND checkpoint_id IS NOT NULL""", (sid, instance_id))
                         if item["version_id"] in book}
        checkpoints = []
        for row in rows:
            item = dict(row)
            item["instance_id"], item["branch"] = _branch_display(item["branch"])
            if item["checkpoint_id"] in codes:
                item["version_code"] = codes[item["checkpoint_id"]]
            checkpoints.append(item)
        branches = []
        for row in branch_rows:
            item = dict(row)
            item["instance_id"], item["branch"] = _branch_display(item.pop("name"))
            branches.append(item)
        return {"ok": True, "instance_id": instance_id, "branches": branches, "checkpoints": checkpoints}

    @mcp.tool(annotations=ToolAnnotations(title="Restore Checkpoint Copy", destructiveHint=True, idempotentHint=False))
    def history_restore_copy(checkpoint_id: str, output_path: str) -> dict[str, Any]:
        """Materialize a checkpoint as a new .blend file. It never opens or overwrites the active project."""
        row = _checkpoint(checkpoint_id)
        if row is None:
            return {"ok": False, "error": {"code": "CHECKPOINT_NOT_FOUND", "message": "Unknown checkpoint_id."}}
        from blmcp import projects
        from blmcp.session_context import current_session_id
        try:
            output = Path(projects.output_path(current_session_id(), output_path, checkpoint=checkpoint_id)).expanduser().resolve()
        except projects.ProjectError as exc:
            return {"ok": False, "error": {"code": exc.code, "message": str(exc)}}
        if output.suffix.lower() != ".blend" or not output.parent.is_dir():
            return {"ok": False, "error": {"code": "INVALID_ARGUMENT", "message": "output_path must be a .blend file in an existing directory."}}
        if output.exists():
            return {"ok": False, "error": {"code": "FILE_EXISTS", "message": "Refusing to overwrite existing file."}}
        blob = _root() / "blobs" / (row["blob_hash"] + ".blend")
        if not blob.is_file() or _sha256(blob) != row["blob_hash"]:
            return {"ok": False, "error": {"code": "CHECKPOINT_BLOB_INVALID", "message": "Checkpoint data is missing or failed SHA-256 verification."}}
        shutil.copy2(blob, output)
        return {"ok": True, "checkpoint_id": checkpoint_id, "restored_copy": str(output), "size_bytes": output.stat().st_size, "opened_automatically": False}

    @mcp.tool(annotations=ToolAnnotations(title="Pin Scene Checkpoint", destructiveHint=True, idempotentHint=True))
    def history_pin(checkpoint_id: str, pinned: bool = True) -> dict[str, Any]:
        """Pin or unpin a checkpoint. Pinned checkpoints are protected from future cleanup."""
        with _db_session() as db:
            cursor = db.execute("UPDATE checkpoints SET pinned=? WHERE checkpoint_id=?", (int(pinned), checkpoint_id))
            if cursor.rowcount == 0:
                return {"ok": False, "error": {"code": "CHECKPOINT_NOT_FOUND", "message": "Unknown checkpoint_id."}}
        return {"ok": True, "checkpoint_id": checkpoint_id, "pinned": pinned}

    @mcp.tool(annotations=ToolAnnotations(title="Scene History Status", readOnlyHint=True))
    def history_status() -> dict[str, Any]:
        """Report checkpoint count, unique blob storage, pinned count and branch heads. No history is deleted automatically."""
        with _db_session() as db:
            stats = db.execute("SELECT COUNT(*) AS checkpoints, COUNT(DISTINCT blob_hash) AS blobs, COALESCE(SUM(byte_size),0) AS logical_bytes FROM checkpoints").fetchone()
            pinned = db.execute("SELECT COUNT(*) FROM checkpoints WHERE pinned=1").fetchone()[0]
            branch_rows = db.execute("SELECT name,head_id FROM branches ORDER BY name").fetchall()
        branches = []
        for row in branch_rows:
            instance_id, branch = _branch_display(row["name"])
            branches.append({"instance_id": instance_id, "branch": branch, "head_id": row["head_id"]})
        physical = sum(path.stat().st_size for path in (_root() / "blobs").glob("*.blend"))
        return {
            "ok": True, "checkpoint_count": stats["checkpoints"], "unique_blobs": stats["blobs"],
            "logical_bytes": stats["logical_bytes"], "physical_bytes": physical,
            "pinned_count": pinned, "branches": branches, "automatic_write_protection": False,
            "storage_directory": str(_root()),
        }
