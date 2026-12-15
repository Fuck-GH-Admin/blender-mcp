# SPDX-License-Identifier: GPL-3.0-or-later
"""Durable launch requests and exclusive instance allocation in the Session database."""
from __future__ import annotations

import os
import sqlite3
import uuid
from typing import Any

from blmcp import continuity, projects, session_store as store
from blmcp.agent_ops._bridge import MUTATION_LOCK
from blmcp.tools_helpers import blender_process as process
from blmcp.tools_helpers import connection
from blmcp.tools_helpers.blender_process import LaunchError, Mode

_PENDING = ("REQUESTED", "RESERVED", "STARTING", "ADDON_READY")


def _error(code: str, message: str) -> dict[str, Any]:
    return {"ok": False, "error": {"code": code, "message": message}}


def _refresh(db: sqlite3.Connection) -> int:
    """Reconcile process lifetimes, never expire ownership or replay a spawn."""
    count = 0
    for row in db.execute(
        "SELECT * FROM launches WHERE reserved=1 OR pid IS NOT NULL OR stage='REQUESTED'"
    ).fetchall():
        launch = row["launch_id"]
        pending = row["stage"] in _PENDING
        if pending and process.process_key(row["worker_pid"]) != row["worker_key"]:
            # A crash between spawn and recording pid is ambiguous. Keep the
            # reservation in this case until an operator reconciles the child.
            db.execute(
                "UPDATE launches SET stage='UNKNOWN_OUTCOME',error_code='UNKNOWN_OUTCOME',"
                "message='Launcher stopped. Inspect Blender locally before retrying.',"
                "reserved=CASE WHEN stage='RESERVED' THEN 0 ELSE reserved END WHERE launch_id=?",
                (launch,),
            )
            # A child cannot outlive a Linux reboot, even if its PID was never recorded.
            here = process.process_key(os.getpid()) or ""
            old = row["worker_key"] or ""
            if ":" in old and ":" in here and old.partition(":")[0] != here.partition(":")[0]:
                db.execute("UPDATE launches SET reserved=0,pid=NULL WHERE launch_id=?", (launch,))
                continue
            if row["stage"] == "RESERVED":
                continue
            pending = False
        if row["pid"] is not None and not pending and process.process_key(row["pid"]) != row["process_key"]:
            db.execute("UPDATE launches SET reserved=0,pid=NULL WHERE launch_id=?", (launch,))
            continue
        if row["reserved"] or row["pid"] is not None:
            count += 1
    return count


def reconcile() -> None:
    with store._transaction() as db:
        _refresh(db)


def status(session: str, launch: str) -> dict[str, Any]:
    with store._transaction() as db:
        _refresh(db)
        row = db.execute("SELECT * FROM launches WHERE session_id=? AND launch_id=?", (session, launch)).fetchone()
        restored = db.execute("SELECT * FROM restored_launches WHERE launch_id=?", (launch,)).fetchone()
        if restored:
            uncertain = db.execute("""SELECT COUNT(*) FROM scene_steps
                WHERE session_id=(SELECT session_id FROM scene_steps WHERE step_id=?) AND instance_id=?
                AND seq>(SELECT seq FROM scene_steps WHERE step_id=?)
                AND (status IN ('PENDING','UNKNOWN_OUTCOME') OR snapshot_error IS NOT NULL)""",
                (restored["source_step"], restored["source_instance"], restored["source_step"])).fetchone()[0]
    if not row:
        return _error("LAUNCH_NOT_FOUND", "Check launch_id and the session used to start Blender.")
    result = {
        "launch_id": launch, "stage": row["stage"], "mode": row["mode"],
        "port": row["port"], "instance_id": row["instance_id"],
    }
    if restored:
        result.update(restored_from=restored["source_step"], branch_step=restored["branch_step"],
                      uncertain_or_unsaved_steps=uncertain)
    if row["error_code"]:
        return {**result, **_error(row["error_code"], row["message"])}
    if row["stage"] != "BOUND":
        return {**result, "ok": True, "pending": True}
    # BOUND is the durable outcome. A retry after release must never reacquire.
    try:
        owned = store.get_owned_instance(session, row["instance_id"])
        if not owned:
            return {**result, **_error("INSTANCE_NOT_OWNED", "Binding released. Use a new request_id.")}
        if row["process_key"] and (not row["pid"] or process.process_key(row["pid"]) != row["process_key"]):
            return {**result, **_error("BLENDER_INSTANCE_UNAVAILABLE", "The launched process has exited.")}
        live = connection.verify_session_instance(owned)
        if row["pid"] and live.get("pid") != row["pid"]:
            return {**result, **_error("INSTANCE_ID_MISMATCH", "The launched PID changed. Inspect the instance.")}
        active = store.get_active_instance(session)
        return {**result, "ok": True, "instance": live, "active": bool(active and active["instance_id"] == row["instance_id"])}
    except connection.BlenderRoutingError as exc:
        return {**result, **_error(exc.code, str(exc))}
    except ValueError as exc:
        return {**result, **_error(str(exc).partition(":")[0], str(exc))}


def _begin(session: str, request: str, action: str, mode: Mode) -> tuple[str, bool]:
    with store._transaction() as db:
        store._resolve_in_db(db, session)
        _refresh(db)
        previous = db.execute(
            "SELECT * FROM launches WHERE session_id=? AND request_id=?", (session, request),
        ).fetchone()
        if previous:
            if (previous["action"], previous["mode"]) != (action, mode):
                raise LaunchError("IDEMPOTENCY_KEY_CONFLICT", "Use a new request_id for a different operation or mode.")
            return previous["launch_id"], False
        if (action == "connect" or action.startswith("resume:")) and db.execute(
            "SELECT 1 FROM launches WHERE session_id=? AND (action='connect' OR action LIKE 'resume:%') "
            "AND stage IN ('REQUESTED','RESERVED','STARTING','ADDON_READY')", (session,),
        ).fetchone():
            raise LaunchError("LAUNCH_IN_PROGRESS", "Wait for this session's pending connection.")
        launch = uuid.uuid4().hex
        db.execute(
            "INSERT INTO launches(launch_id,session_id,request_id,action,mode,stage,worker_pid,worker_key) "
            "VALUES(?,?,?,?,?,'REQUESTED',?,?)",
            (launch, session, request, action, mode, os.getpid(), process.process_key(os.getpid())),
        )
        return launch, True


def _bind(db: sqlite3.Connection, session: str, launch: str, item: dict[str, Any]) -> None:
    db.execute("UPDATE launches SET reserved=0 WHERE launch_id=?", (launch,))
    allocation = store._acquire_in_db(db, session, [item], item["instance_id"])
    if not allocation["ok"]:
        raise LaunchError(allocation["error"]["code"], allocation["error"]["message"])
    db.execute(
        "UPDATE launches SET stage='BOUND',port=?,instance_id=? WHERE launch_id=?",
        (item["port"], item["instance_id"], launch),
    )


def _reuse(session: str, launch: str, mode: Mode, *, active_only=False) -> bool:
    active = store.get_active_instance(session)
    if active:
        try:
            live = connection.verify_session_instance(active)
        except connection.BlenderRoutingError:
            pass  # Never transfer a stale lease, even if that port is reachable again.
        else:
            if live.get("is_background") is (mode == "background"):
                with store._transaction() as db:
                    updated = db.execute(
                        "UPDATE launches SET stage='BOUND',port=?,instance_id=? WHERE launch_id=? "
                        "AND EXISTS (SELECT 1 FROM sessions WHERE session_id=? AND active_instance_id=?)",
                        (live["port"], live["instance_id"], launch, session, live["instance_id"]),
                    )
                    if not updated.rowcount:
                        raise LaunchError("INSTANCE_ID_CHANGED", "Active selection changed. Check session status.")
                return True

    if active_only:
        return False

    # Automatic reuse is limited to managed, unsaved instances or explicitly
    # designated pool ports. Personal projects require explicit acquisition.
    with store._transaction() as db:
        managed = {row["port"]: row for row in db.execute(
            "SELECT * FROM launches WHERE stage='BOUND' AND pid IS NOT NULL"
        )}
    spec = os.environ.get("BLMCP_REUSE_PORTS")
    pool = set(connection._parse_ports(spec)) if spec else set()
    for port in sorted(pool | managed.keys()):
        item = connection._probe_instance(process.HOST, port, allow_legacy=False)
        if not item or item.get("is_saved") is not False or item.get("is_background") is not (mode == "background"):
            continue
        row = managed.get(port)
        if row and (item.get("instance_id") != row["instance_id"] or item.get("pid") != row["pid"]
                    or process.process_key(row["pid"]) != row["process_key"]):
            continue
        if not item.get("session_capable"):
            continue
        with MUTATION_LOCK, store._transaction() as db:
            if db.execute("SELECT 1 FROM instance_ownership WHERE port=? OR instance_id=?",
                          (port, item["instance_id"])).fetchone():
                continue
            if db.execute("SELECT 1 FROM launches WHERE port=? AND reserved=1", (port,)).fetchone():
                continue
            _bind(db, session, launch, item)
            return True
    return False


def _dead_managed(db, instance_id):
    row = db.execute("SELECT pid,process_key FROM launches WHERE instance_id=? AND process_key IS NOT NULL",
                     (instance_id,)).fetchone()
    return bool(row and (not row["pid"] or process.process_key(row["pid"]) != row["process_key"]))


def _start(session: str, launch: str, mode: Mode, restore=None) -> None:
    executable, ports, limit, timeout = process.policy(mode)
    with store._transaction() as db:
        if _refresh(db) >= limit:
            raise LaunchError("LAUNCH_LIMIT", "Local managed process limit reached. Reuse an existing instance.")
        replace = restore["instance_id"] if restore and _dead_managed(db, restore["instance_id"]) else ""
        taken = {row[0] for row in db.execute(
            "SELECT port FROM instance_ownership WHERE NOT (instance_id=? AND session_id=?) "
            "UNION SELECT port FROM launches WHERE reserved=1 OR pid IS NOT NULL", (replace, session)
        )}
        port = next((p for p in ports if p not in taken and process.port_free(p)), None)
        if port is None:
            raise LaunchError("PORT_CONFLICT", "No free launch port. Review local reservations and old leases.")
        db.execute("UPDATE launches SET stage='RESERVED',port=?,reserved=1 WHERE launch_id=?", (port, launch))
    with store._transaction() as db:
        db.execute("UPDATE launches SET stage='STARTING' WHERE launch_id=?", (launch,))
    options = {"working": continuity.materialize(restore)} if restore else {}
    spawn_options = dict(options)
    if projects.enabled():
        spawn_options["cwd"] = projects.for_session(session)["artifacts_dir"]
    child = process.spawn(executable, mode, port, **spawn_options)
    key = process.process_key(child.pid)
    if not key:
        raise LaunchError("ADDON_NOT_READY", "Process identity unavailable. Inspect Blender locally.")
    with store._transaction() as db:
        db.execute("UPDATE launches SET pid=?,process_key=? WHERE launch_id=?", (child.pid, key, launch))
    item = process.ready(child, mode, port, timeout, **options)
    with store._transaction() as db:
        db.execute("UPDATE launches SET stage='ADDON_READY' WHERE launch_id=?", (launch,))
    with MUTATION_LOCK, store._transaction() as db:
        if process.process_key(child.pid) != key or child.poll() is not None:
            raise LaunchError("ADDON_NOT_READY", "The launched process exited before binding.")
        if replace and _dead_managed(db, replace):
            db.execute("DELETE FROM instance_ownership WHERE session_id=? AND instance_id=?", (session, replace))
        _bind(db, session, launch, item)
        if restore:
            continuity.fork(db, launch, session, item, restore)


def _recovery_source(session, mode, step, resume):
    if step is not None:
        return continuity.source(session, step=step)
    active = store.get_active_instance(session)
    if not active:
        if projects.enabled():
            # A fresh checkout has no session-local head. An automatic pool connection could
            # start from an empty or unrelated scene instead of the handoff checkpoint.
            with store._transaction() as db:
                pending = db.execute("""SELECT 1 FROM project_sessions cur
                    JOIN project_sessions old ON old.project_id=cur.project_id
                    JOIN scene_steps t ON t.session_id=old.session_id
                    WHERE cur.session_id=? AND t.status='SUCCEEDED' AND t.digest IS NOT NULL
                    AND NOT EXISTS (SELECT 1 FROM scene_steps WHERE session_id=cur.session_id) LIMIT 1""",
                    (session,)).fetchone()
            if pending:
                raise LaunchError("RESUME_STEP_REQUIRED", "Inspect blender_project_read and use blender_session_resume "
                                  "with the chosen step_id. Use blender_launch only for an intentional blank instance.")
        return continuity.source(session) if resume else None
    with store._transaction() as db:
        dead = _dead_managed(db, active["instance_id"])
    if dead:
        return continuity.source(session, instance=active["instance_id"])
    if resume:
        try:
            live = connection.verify_session_instance(active)
        except connection.BlenderRoutingError as exc:
            raise LaunchError("INSTANCE_UNVERIFIED", "Inspect the existing instance or choose an explicit saved step.") from exc
        if live.get("is_background") is not (mode == "background"):
            raise LaunchError("MODE_MISMATCH", "Use the active mode or choose a saved step to fork.")
    return None


def request(session: str, request_id: str, mode: Mode, *, connect: bool, resume: bool = False, step: str | None = None) -> dict[str, Any]:
    if step is not None and (not step.strip() or len(step) > 128):
        return _error("INVALID_ARGUMENT", "Supply a saved step_id or omit it.")
    if not request_id.strip() or len(request_id) > 128 or mode not in ("gui", "background"):
        return _error("INVALID_ARGUMENT", "Supply a 1-128 character request_id and gui or background mode.")
    try:
        action = ("resume:" + (step or "latest")) if resume else ("connect" if connect else "launch")
        launch, fresh = _begin(session, request_id, action, mode)
    except LaunchError as exc:
        return _error(exc.code, str(exc))
    except ValueError as exc:
        return _error(str(exc).partition(":")[0], str(exc))
    if fresh:
        try:
            restore = None
            if resume or (connect and continuity.enabled()):
                restore = _recovery_source(session, mode, step, resume)
            if restore is not None:
                _start(session, launch, mode, restore)
            elif not (connect or resume) or not _reuse(session, launch, mode, active_only=resume):
                if resume:
                    raise LaunchError("INSTANCE_UNVERIFIED", "Retry after confirming the active Blender.")
                _start(session, launch, mode)
        except (LaunchError, ValueError, OSError, connection.BlenderRoutingError) as exc:
            code = getattr(exc, "code", "INVALID_LAUNCH_CONFIG")
            message = str(exc) if isinstance(exc, LaunchError) else "Inspect local launch configuration and session."
            stage = "TIMED_OUT" if code == "LAUNCH_TIMEOUT" else "FAILED"
            with store._transaction() as db:
                db.execute(
                    "UPDATE launches SET stage=?,error_code=?,message=?,reserved=(pid IS NOT NULL) WHERE launch_id=?",
                    (stage, code, message, launch),
                )
    return status(session, launch)
