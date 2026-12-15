# SPDX-License-Identifier: GPL-3.0-or-later
"""Project-wide display numbers over the immutable, append-only operation journal."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
import re

_active = ContextVar("project_step", default=None)


def versions(db, project):
    # The first operation fixes a version's place even if two branches later
    # interleave, or a new writer takes over. Never sort by last activity.
    rows = db.execute("""SELECT version_id,COUNT(*) steps, MAX(checkpoint_id) checkpoint_id
        FROM project_sessions JOIN scene_steps USING(session_id)
        WHERE project_id=? GROUP BY version_id ORDER BY MIN(seq)""", (project,))
    return {r["version_id"]: {"version_code": f"V{i:03d}", "steps": r["steps"],
            "version_state": "CHECKPOINT" if r["checkpoint_id"] else "WORKING"}
            for i, r in enumerate(rows, 1)}


def for_session(db, session):
    row = db.execute("SELECT project_id FROM project_sessions WHERE session_id=?", (session,)).fetchone()
    return versions(db, row[0]) if row else {}


def resolve(book, version):
    if version is None or version in book:
        return version
    return next((vid for vid, item in book.items() if item["version_code"] == version), None)


def tags(db, book, row):
    item = book.get(row["version_id"])
    if not item:
        return {}
    data = {"version_code": item["version_code"], "version_state": item["version_state"]}
    if "seq" in row.keys():
        number = db.execute("SELECT COUNT(*) FROM scene_steps WHERE version_id=? AND seq<=?",
                            (row["version_id"], row["seq"])).fetchone()[0]
        data["step_code"] = f"S{number:04d}"
    return data


@contextmanager
def bind(codes):
    token = _active.set(codes)
    try:
        yield
    finally:
        _active.reset(token)


def slug(text, limit=48):
    return re.sub(r"[^\w.-]+", "-", text).strip("-.")[:limit].rstrip("-.") or "project"


def prefix(folder, codes):
    return f"{folder}_{codes['version_code']}_{codes['step_code']}_"


def script_prefix():
    """Provide both script modes the same server-selected prefix as structured exports."""
    from blmcp import projects
    from blmcp.session_context import current_session_id

    session, codes = current_session_id(), _active.get()
    if session and codes and projects.enabled():
        base = Path(projects.for_session(session)["artifacts_dir"])
        return str(base / prefix(base.parent.name, codes))
    return None


def artifact(path: Path, folder: str, codes=None) -> Path:
    codes = _active.get() if codes is None else codes
    if not codes or not path.suffix:
        return path
    # A repeated save can use the last returned filename as input without
    # growing a chain of prefixes. Ignore user-supplied version numbers.
    title = re.sub(r"^" + re.escape(folder) + r"_V\d+_S\d+_", "", path.stem)
    title = re.sub(r"(?i)(?:^|[._ -])v\d+(?:\.\d+)*(?=[._ -]|$)", "-", title)
    if re.fullmatch("preview-[0-9a-f]{32}", title):
        title = "preview"
    stem = prefix(folder, codes)
    title = slug(title, 48)
    suffix = path.suffix.lower()
    budget = 248 - len((stem + suffix).encode())
    if budget <= 0:
        raise ValueError("File extension too long.")
    title = title.encode()[:budget].decode("utf-8", "ignore") or "file"
    return path.with_name(stem + title + suffix)
