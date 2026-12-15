# SPDX-License-Identifier: GPL-3.0-or-later
"""Session-scoped version log and immutable, crash-consistent Blender copies."""
from __future__ import annotations

import ast
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import time
import uuid

from blmcp import naming, session_store as store
from blmcp.tools_helpers import connection
from blmcp.tools_helpers.blender_process import LaunchError, process_key

_READS = {"scene_summary", "scene_refresh", "inspect_object", "search_objects", "project_info",
          "render_preview", "project_export_model"}


def enabled():
    return bool(os.environ.get("BLMCP_RECOVERY_DIR"))


def _root():
    root = Path(os.environ["BLMCP_RECOVERY_DIR"]).expanduser().resolve()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    return root


def _digest(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _space(root, estimate=0):
    if shutil.disk_usage(root).free < 4 * 1024**3 + estimate:
        raise LaunchError("SNAPSHOT_LOW_SPACE", "Free disk space before creating a recovery copy.")


def _copy(estimate=0):
    root = _root()
    _space(root, estimate)
    temp = root / (".pending-" + uuid.uuid4().hex + ".blend")
    try:
        code = (
            "import bpy\n"
            f"saved = bpy.ops.wm.save_as_mainfile(filepath={str(temp)!r}, copy=True, "
            "check_existing=False, compress=True, relative_remap=True)\n"
            "result = {'saved': 'FINISHED' in saved}"
        )
        reply = connection.send_code(code, strict_json=True)
        if reply.get("status") != "ok" or not (reply.get("result") or {}).get("saved"):
            raise OSError("Blender did not complete save-copy")
        size = temp.stat().st_size
        if not size:
            raise OSError("Empty snapshot")
        with temp.open("rb") as stream:
            os.fsync(stream.fileno())
        digest = _digest(temp)
        dest = root / (digest + ".blend")
        if not dest.exists() or _digest(dest) != digest:
            os.replace(temp, dest)
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        return digest, size
    finally:
        temp.unlink(missing_ok=True)


def _args(arguments):
    # Keep structured edits inspectable without storing the contents of Python scripts.
    data = dict(arguments)
    if "code" in data:
        code = str(data.pop("code")).encode()
        data.update(code_sha256=hashlib.sha256(code).hexdigest(), code_bytes=len(code))
        try:
            tree = ast.parse(code)
            calls = sorted((n for n in ast.walk(tree) if isinstance(n, ast.Call)), key=lambda n: n.lineno)
            data["calls"] = [n.func.attr if isinstance(n.func, ast.Attribute) else n.func.id
                             for n in calls[:80] if isinstance(n.func, (ast.Name, ast.Attribute))]
        except (ValueError, RecursionError, SyntaxError):
            pass
    data.pop("session_id", None)
    encoded = json.dumps(data, ensure_ascii=False, default=str)
    if len(encoded) > 16384:
        return json.dumps({"truncated": True, "sha256": hashlib.sha256(encoded.encode()).hexdigest()})
    return encoded


def _reconcile(db, session):
    for row in db.execute("SELECT * FROM scene_steps WHERE session_id=? AND status='PENDING'", (session,)).fetchall():
        if not row["worker_key"] or process_key(row["worker_pid"]) != row["worker_key"]:
            db.execute("UPDATE scene_steps SET status='UNKNOWN_OUTCOME',finished=? WHERE seq=?", (time.time(), row["seq"]))


def _begin(session, instance, tool, arguments):
    step = "s_" + uuid.uuid4().hex
    with store._transaction() as db:
        _reconcile(db, session)
        head = db.execute("SELECT * FROM scene_steps WHERE session_id=? AND instance_id=? ORDER BY seq DESC LIMIT 1",
                          (session, instance)).fetchone()
        version = head["version_id"] if head and not head["checkpoint_id"] else "v_" + uuid.uuid4().hex
        db.execute("""INSERT INTO scene_steps(step_id,session_id,instance_id,version_id,parent_step_id,tool,
                   arguments,status,started,worker_pid,worker_key,request_id) VALUES(?,?,?,?,?,?,?,'PENDING',?,?,?,?)""",
                   (step, session, instance, version, head["step_id"] if head else None, tool,
                    _args(arguments), time.time(), os.getpid(), process_key(os.getpid()), arguments.get("request_id")))
        item = naming.for_session(db, session).get(version)
        codes = {"version_code": item["version_code"], "step_code": f"S{item['steps']:04d}"} if item else {}
    return step, version, codes


def record(session, instance, name, arguments, call):
    if not enabled():
        return call()
    from blmcp.state import get_runtime
    step, version, codes = _begin(session, instance, name, arguments)
    try:
        with naming.bind(codes):
            result = call()
    except Exception:
        with store._transaction() as db:
            db.execute("UPDATE scene_steps SET status='UNKNOWN_OUTCOME',finished=? WHERE step_id=?", (time.time(), step))
        raise
    payload = result if isinstance(result, dict) else {}
    error = payload.get("error") or {}
    code = error.get("code") if isinstance(error, dict) else "TOOL_ERROR"
    status = "SUCCEEDED" if payload.get("ok", True) else ("UNKNOWN_OUTCOME" if code == "UNKNOWN_OUTCOME" else "FAILED")
    changed = name not in _READS and not name.startswith(("get_", "list_", "search_"))
    digest = size = warning = None
    if payload.get("status") == "already_completed":
        status = "REPLAYED"
    if changed and status == "SUCCEEDED":
        try:
            with store._transaction() as db:
                last = db.execute("SELECT size_bytes FROM scene_steps WHERE session_id=? AND instance_id=? "
                                  "AND digest IS NOT NULL ORDER BY seq DESC LIMIT 1", (session, instance)).fetchone()
            digest, size = _copy(last[0] if last else 0)
        except Exception as exc:
            warning = getattr(exc, "code", "SNAPSHOT_FAILED")
    runtime = get_runtime()
    receipt = runtime._completed_requests.get(arguments.get("request_id")) if status == "SUCCEEDED" else None
    if codes and status == "SUCCEEDED" and name in {"project_save_copy", "project_export_model", "render_preview"} and payload.get("filepath"):
        arguments = dict(arguments, output_path=payload["filepath"])
    try:
        with store._transaction() as db:
            db.execute("""UPDATE scene_steps SET arguments=?,status=?,finished=?,error_code=?,snapshot_error=?,digest=?,
                       size_bytes=?,revision=?,checkpoint_id=?,label=?,branch=?,fingerprint=?,receipt=? WHERE step_id=?""",
                       (_args(arguments), status, time.time(), code, warning, digest, size, runtime.revision, payload.get("checkpoint_id"),
                        payload.get("label"), payload.get("branch"), receipt.get("fingerprint") if receipt else None,
                        json.dumps(receipt["result"], default=str) if receipt else None, step))
    except sqlite3.Error:
        # Never turn an already executed edit into an invitation to retry it.
        warning = "JOURNAL_COMMIT_FAILED"
    if isinstance(result, dict):
        result = dict(result, history_step={**codes, "step_id": step, "version_id": version, "snapshot": bool(digest and not warning)})
        if warning:
            result["history_step"]["warning"] = warning
    return result


def history(session, version_id=None, before=None, limit=30):
    if not 1 <= limit <= 100:
        return {"ok": False, "error": {"code": "INVALID_ARGUMENT", "message": "Use a limit from 1 to 100."}}
    with store._transaction() as db:
        _reconcile(db, session)
        book = naming.for_session(db, session)
        version_id = naming.resolve(book, version_id) or version_id
        rows = db.execute("""SELECT seq,step_id,instance_id,version_id,parent_step_id,tool,arguments,status,
            started,finished,error_code,snapshot_error,digest,size_bytes,revision,checkpoint_id,label,branch
            FROM scene_steps WHERE session_id=? AND (? IS NULL OR version_id=?) AND (? IS NULL OR seq<?)
            ORDER BY seq DESC LIMIT ?""", (session, version_id, version_id, before, before, limit + 1)).fetchall()
        versions = db.execute("""SELECT version_id,MAX(seq) last_seq,COUNT(*) steps,MAX(label) label,
            MAX(branch) branch,MAX(checkpoint_id) checkpoint_id FROM scene_steps WHERE session_id=?
            GROUP BY version_id ORDER BY last_seq DESC LIMIT 30""", (session,)).fetchall()
        steps = [dict(row, arguments=json.loads(row["arguments"]), **naming.tags(db, book, row)) for row in rows[:limit]]
        summaries = [dict(row, **naming.tags(db, book, row)) for row in versions]
    return {"ok": True, "enabled": enabled(), "steps": steps, "versions": summaries,
            "next_before": steps[-1]["seq"] if len(rows) > limit else None}


def source(session, step=None, instance=None):
    if not enabled():
        raise LaunchError("RECOVERY_DISABLED", "Configure a local recovery directory.")
    with store._transaction() as db:
        _reconcile(db, session)
        row = db.execute("""SELECT * FROM scene_steps WHERE session_id=? AND status='SUCCEEDED' AND digest IS NOT NULL
            AND (? IS NULL OR step_id=?) AND (? IS NULL OR instance_id=?) ORDER BY seq DESC LIMIT 1""",
            (session, step, step, instance, instance)).fetchone()
        if not row and step and instance is None:
            # The new exclusive writer may fork an explicitly chosen snapshot
            # from an earlier, closed session in this same project.
            row = db.execute("""SELECT t.* FROM scene_steps t
                JOIN project_sessions old ON old.session_id=t.session_id
                JOIN project_sessions new ON new.project_id=old.project_id
                JOIN sessions a ON a.session_id=new.session_id AND a.status='ACTIVE'
                JOIN sessions b ON b.session_id=old.session_id AND b.status='CLOSED'
                WHERE new.session_id=? AND t.step_id=? AND t.status='SUCCEEDED' AND t.digest IS NOT NULL""",
                (session, step)).fetchone()
    if not row:
        raise LaunchError("NO_RECOVERY_POINT", "No saved step for this session and target. Inspect version history.")
    return row


def materialize(row):
    root = _root()
    blob = root / (row["digest"] + ".blend")
    working = root / ("working-" + uuid.uuid4().hex + ".blend")
    _space(root, row["size_bytes"])
    try:
        with blob.open("rb") as src, working.open("xb") as dst:
            shutil.copyfileobj(src, dst)
        if _digest(working) != row["digest"]:
            raise OSError("Bad digest")
    except OSError as exc:
        working.unlink(missing_ok=True)
        raise LaunchError("RECOVERY_CORRUPT", "Snapshot missing or damaged. Choose an earlier saved step.") from exc
    return working


def fork(db, launch, session, item, row):
    step = "s_" + uuid.uuid4().hex
    now = time.time()
    db.execute("""INSERT INTO scene_steps(step_id,session_id,instance_id,version_id,parent_step_id,tool,
        arguments,status,started,finished,digest,size_bytes,revision) VALUES(?,?,?,?,?,'session_resume',
        '{}','SUCCEEDED',?,?,?,?,0)""", (step, session, item["instance_id"], "v_" + uuid.uuid4().hex,
                                        row["step_id"], now, now, row["digest"], row["size_bytes"]))
    db.execute("INSERT INTO restored_launches VALUES(?,?,?,?)", (launch, row["step_id"], row["instance_id"], step))


def reload_runtime(scope, runtime):
    """Preserve mutation revisions and the retry cache after a service restart."""
    with store._transaction() as db:
        row = db.execute("SELECT MAX(revision) FROM scene_steps WHERE session_id=? AND instance_id=?", scope).fetchone()
        runtime.revision = row[0] or 0
        runtime._next_action = runtime.revision + 1
        rows = db.execute("""SELECT request_id, fingerprint, receipt FROM scene_steps
            WHERE session_id=? AND instance_id=? AND receipt IS NOT NULL ORDER BY seq DESC LIMIT 128""", scope).fetchall()
    for row in reversed(rows):
        result = json.loads(row["receipt"])
        runtime._completed_requests[row["request_id"]] = {"fingerprint": row["fingerprint"], "result": result}
        runtime.register_references(result)
