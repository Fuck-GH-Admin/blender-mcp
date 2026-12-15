# SPDX-License-Identifier: GPL-3.0-or-later
"""Local project index, session handoffs, and human-editable project journals."""
from __future__ import annotations

import hashlib
from itertools import islice
import os
from pathlib import Path
import re
import stat
import tempfile
import time
import uuid

from blmcp import naming, session_store as store


class ProjectError(ValueError):
    def __init__(self, code, message):
        self.code = code
        super().__init__(message)


def enabled():
    return bool(os.environ.get("BLMCP_PROJECTS_DIR"))


def root():
    if not enabled():
        raise ProjectError("PROJECTS_DISABLED", "Configure BLMCP_PROJECTS_DIR on the host.")
    return Path(os.environ["BLMCP_PROJECTS_DIR"]).expanduser().resolve()


def _dir(parent, name, *, create=False):
    if not name or name in (".", "..") or Path(name).name != name:
        raise ProjectError("INVALID_PATH", "Use a single directory name.")
    path = parent / name
    if create:
        path.mkdir(mode=0o700, exist_ok=True)
    if path.is_symlink() or not path.is_dir():
        raise ProjectError("INVALID_PATH", "Project directory missing or linked. Check it locally.")
    return path


def _layout(row):
    base = _dir(root(), row["folder"])
    return {"project_id": row["project_id"], "name": row["name"], "directory": str(base),
            "artifacts_dir": str(_dir(base, "artifacts")), "docs_dir": str(_dir(base, "docs")),
            "filename_pattern": f"{base.name}_V001_S0001_<title>.<ext>",
            "conventions": "Version V001 starts at step S0001. Checkpoint before a new milestone. "
                           "New branches and restores get a fresh number. Use a plain descriptive output filename. "
                           "Use 用户要求.md, 进展.md, 问题.md and 交接.md for shared notes.",
            "read_tool": "blender_project_read", "write_tool": "blender_project_write",
            "workflow": "Keep this project ID for all milestones, instances and handoffs. "
                        "Save outputs here. Record requirements, progress, issues and next steps in Markdown. "
                        "Use version_id for checkpoint notes. Keep session IDs private."}


def attach(db, session, name, created):
    """Called in the same transaction as session creation or legacy import."""
    project = "p_" + uuid.uuid4().hex
    slug = naming.slug(name)
    folder = f"{slug}-{project[2:12]}"
    base = root()
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    (base / folder).mkdir(mode=0o700)
    for child in ("artifacts", "docs"):
        _dir(base / folder, child, create=True)
    db.execute("INSERT INTO projects VALUES(?,?,?,?)", (project, name, folder, created))
    db.execute("INSERT INTO project_sessions VALUES(?,?)", (session, project))
    return _layout({"project_id": project, "name": name, "folder": folder})


def for_session(session):
    with store._transaction() as db:
        store._resolve_in_db(db, session)
        row = db.execute("""SELECT p.* FROM projects p JOIN project_sessions USING(project_id)
                            WHERE session_id=?""", (session,)).fetchone()
        if row:
            return _layout(row)
        # Accept sessions which predate this feature without renaming their files.
        old = db.execute("SELECT * FROM sessions WHERE session_id=?", (session,)).fetchone()
        return attach(db, session, old["name"], old["created_at"])


def _project(db, project):
    row = db.execute("SELECT * FROM projects WHERE project_id=?", (project,)).fetchone()
    if not row:
        raise ProjectError("PROJECT_NOT_FOUND", "Look up the project with blender_projects_list.")
    return row


def _writer(db, project):
    return db.execute("""SELECT s.session_id FROM project_sessions m JOIN sessions s USING(session_id)
                         WHERE m.project_id=? AND s.status='ACTIVE'""", (project,)).fetchone()


def checkout(project, name):
    """Acquire a released project. No timeout or last-seen heuristic grants ownership."""
    if not name.strip() or len(name.strip()) > 80:
        raise ProjectError("INVALID_ARGUMENT", "Use a session name of 1 to 80 characters.")
    with store._transaction() as db:
        info = _layout(_project(db, project))
        if _writer(db, project):
            raise ProjectError("PROJECT_BUSY", "The current writer must finish work and close its session first.")
        sid, now = uuid.uuid4().hex, time.time()
        db.execute("INSERT INTO sessions(session_id,name,created_at,last_seen_at) VALUES(?,?,?,?)",
                   (sid, name.strip(), now, now))
        db.execute("INSERT INTO project_sessions VALUES(?,?)", (sid, project))
        return {"ok": True, "session_id": sid, "project": info, "status": "ACTIVE",
                "latest_saved_step": _latest(db, project), "latest_checkpoint": _latest(db, project, checkpoint=True),
                "next": "Review the handoff, last checkpoint and later changes. Resume the selected saved step_id "
                        "with blender_session_resume. For notes only use blender_project_write directly."}


def _latest(db, project, *, checkpoint=False):
    row = db.execute("""SELECT seq,step_id,version_id,tool,label,finished FROM scene_steps JOIN project_sessions USING(session_id)
                         WHERE project_id=? AND digest IS NOT NULL AND status='SUCCEEDED'
                         AND (?=0 OR checkpoint_id IS NOT NULL) ORDER BY seq DESC LIMIT 1""",
                     (project, checkpoint)).fetchone()
    return dict(row, **naming.tags(db, naming.versions(db, project), row)) if row else None


def _page(offset, limit):
    if not 0 <= offset <= 2**31 or not 1 <= limit <= 100:
        raise ProjectError("INVALID_ARGUMENT", "Use a nonnegative offset and limit 1 to 100.")


def _match(row, query):
    if not query or query in row["name"].casefold() or query == row["project_id"]:
        return True
    try:
        info = _layout(row)
    except (OSError, ProjectError):
        return False
    for key in ("artifacts_dir", "docs_dir"):
        for entry in _files(Path(info[key]), docs=key == "docs_dir"):
            if query in entry["path"].casefold():
                return True
    return False


def index(query="", offset=0, limit=30):
    _page(offset, limit)
    with store._transaction() as db:
        rows = db.execute("""SELECT p.*, COUNT(DISTINCT version_id) versions,
                    MAX(CASE WHEN s.status='ACTIVE' THEN 1 ELSE 0 END) busy,
                    MAX(COALESCE(t.finished,t.started,p.created_at)) updated
                FROM projects p JOIN project_sessions m USING(project_id)
                JOIN sessions s USING(session_id) LEFT JOIN scene_steps t USING(session_id)
                GROUP BY p.project_id ORDER BY updated DESC,p.project_id""").fetchall()
    # Search local filenames outside the DB transaction so a large tree cannot block scene edits.
    term = query.strip().casefold()
    matches = (r for r in rows if _match(r, term))
    page = list(islice(matches, offset, offset + limit + 1))
    return {"ok": True, "root": str(root()), "projects": [
        {"project_id": r["project_id"], "name": r["name"], "folder": r["folder"],
         "in_use": bool(r["busy"]), "versions": r["versions"], "last_scene_activity": r["updated"]}
        for r in page[:limit]], "next_offset": offset + limit if len(page) > limit else None,
        "next": "Read any project with blender_project_read. Only check out a released project to continue work."}


def _scope(db, project, version):
    book = naming.versions(db, project)
    if version is None:
        return book, None, None
    resolved = naming.resolve(book, version)
    if not resolved:
        raise ProjectError("VERSION_NOT_FOUND", "Choose a version ID or V-number listed for this project.")
    return book, resolved, book[resolved]["version_code"]


def _doc_name(name):
    return (0 < len(name) <= 100 and len(name.encode()) <= 240 and not name.startswith(".")
            and not re.search(r'[/\\\x00-\x1f]', name) and Path(name).suffix.lower() in (".md", ".txt"))


def _doc_path(info, version, code, name, *, create=False):
    if not _doc_name(name):
        raise ProjectError("INVALID_PATH", "Use a plain Markdown or TXT filename without directories.")
    base = Path(info["docs_dir"])
    if version is not None:
        # Keep earlier UUID-based note folders readable and editable in place.
        folder = version if (base / version).is_dir() else code
        if not create and not (base / folder).exists():
            raise ProjectError("DOCUMENT_NOT_FOUND", "No notes for this version yet.")
        base = _dir(base, folder, create=create)
    return base / name


def _regular(path):
    return stat.S_ISREG(path.st_mode) and path.st_nlink == 1


def _files(base, docs=False):
    """Live directory listings pick up local edits without a separate sync step."""
    for folder, dirs, files in os.walk(base, followlinks=False):
        parent = Path(folder)
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and not (parent / d).is_symlink()
                         and (not docs or (parent == base and re.fullmatch("v_[0-9a-f]{32}|V[0-9]{3,}", d))))
        for name in sorted(files):
            if name.startswith(".") or (docs and not _doc_name(name)):
                continue
            path = parent / name
            try:
                meta = path.lstat()
            except FileNotFoundError:
                continue
            if not _regular(meta):
                continue
            entry = {"path": str(path.relative_to(base)), "size_bytes": meta.st_size, "modified": meta.st_mtime}
            if docs:
                entry.update(document=name, version_id=parent.name if parent != base else None)
            yield entry


def _documents(base, book, version):
    for entry in _files(base, True):
        folder = entry["version_id"]
        vid = naming.resolve(book, folder)
        if (folder and vid is None) or (version and vid != version):
            continue
        yield dict(entry, version_id=vid, version_code=book[vid]["version_code"] if vid else None)


_MAX_BYTES = 128 * 1024


def _read(path):
    try:
        if not _regular(path.lstat()):
            raise ProjectError("INVALID_PATH", "Documents must be regular, unlinked files.")
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
            if not _regular(os.fstat(f.fileno())):
                raise ProjectError("INVALID_PATH", "Use a regular file.")
            data = f.read(_MAX_BYTES + 1)
    except FileNotFoundError:
        return None, None
    if len(data) > _MAX_BYTES:
        raise ProjectError("DOCUMENT_TOO_LARGE", "Split this document into files of at most 128 KiB.")
    try:
        return data.decode("utf-8"), hashlib.sha256(data).hexdigest()
    except UnicodeError as ex:
        raise ProjectError("INVALID_TEXT", "Save the document as UTF-8.") from ex


def read(project, document=None, version_id=None, offset=0, limit=30):
    _page(offset, limit)
    with store._transaction() as db:
        info = _layout(_project(db, project))
        book, version_id, code = _scope(db, project, version_id)
        if document is not None:
            body, sha = _read(_doc_path(info, version_id, code, document))
            if sha is None:
                raise ProjectError("DOCUMENT_NOT_FOUND", "Check the project's document list.")
            return {"ok": True, "project_id": project,
                    "version_id": version_id, "version_code": code,
                    "document": document, "text": body, "sha256": sha}
        info.update(in_use=bool(_writer(db, project)), latest_saved_step=_latest(db, project),
                    latest_checkpoint=_latest(db, project, checkpoint=True))
        # Shared summaries intentionally exclude session credentials, Python and raw operation arguments.
        if version_id is None:
            section = "versions"
            rows = db.execute("""WITH versions AS (
                    SELECT version_id,COUNT(*) steps,MIN(seq) first_seq,MAX(seq) last_seq,MAX(label) label,
                    MAX(branch) branch,MAX(finished) finished,MAX(CASE WHEN digest IS NOT NULL
                    AND status='SUCCEEDED' THEN seq END) saved_seq
                    FROM scene_steps JOIN project_sessions USING(session_id) WHERE project_id=?
                    GROUP BY version_id)
                    SELECT v.version_id,v.steps,v.last_seq,v.label,v.branch,v.finished,t.step_id saved_step_id,
                           first.parent_step_id,parent.version_id parent_version_id
                    FROM versions v LEFT JOIN scene_steps t ON v.saved_seq=t.seq
                    JOIN scene_steps first ON v.first_seq=first.seq
                    LEFT JOIN scene_steps parent ON parent.step_id=first.parent_step_id
                    ORDER BY last_seq DESC LIMIT ? OFFSET ?""", (project, limit + 1, offset))
        else:
            section = "steps"
            rows = db.execute("""SELECT seq,step_id,parent_step_id,tool,started,finished,status,label,error_code,
                    snapshot_error,(digest IS NOT NULL AND status='SUCCEEDED') saved,
                    CASE WHEN status='SUCCEEDED' AND tool IN ('project_save_copy','project_export_model','render_preview')
                         THEN json_extract(arguments,'$.output_path') END output_path
                    FROM scene_steps JOIN project_sessions USING(session_id) WHERE project_id=? AND version_id=?
                    ORDER BY seq DESC LIMIT ? OFFSET ?""", (project, version_id, limit+1, offset))
        items = [dict(row) for row in rows]
        for item in items:
            if section == "versions":
                item.update(book[item["version_id"]])
                item["parent_version_code"] = book.get(item["parent_version_id"], {}).get("version_code")
            else:
                item.update(naming.tags(db, book, dict(item, version_id=version_id)))
            # Expose paths only for in-project artifacts. Older journal entries may point elsewhere.
            value = item.pop("output_path", None)
            if isinstance(value, str):
                base = Path(info["artifacts_dir"])
                target = base / value
                if target.is_relative_to(base) and ".." not in target.parts:
                    item["artifact"] = str(target.relative_to(base))
    docs = _documents(Path(info["docs_dir"]), book, version_id)
    pages = {section: items, "documents": list(islice(docs, offset, offset+limit+1)),
             "artifacts": list(islice(_files(Path(info["artifacts_dir"])), offset, offset+limit+1))}
    return {"ok": True, "project": info, "version_id": version_id, "version_code": code,
            **{key: value[:limit] for key, value in pages.items()},
            "next_offset": offset + limit if any(len(v) > limit for v in pages.values()) else None}


def write(session, project, document, text, version_id=None, mode="append", expected_sha256=None):
    if not store._SESSION_ID_RE.fullmatch(session or ""):
        raise ProjectError("SESSION_REQUIRED", "Pass the active writer's explicit session_id.")
    if mode not in ("append", "replace", "create") or not text.strip() or "\x00" in text:
        raise ProjectError("INVALID_ARGUMENT", "Use append, create or replace with nonempty text.")
    with store._transaction() as db:
        writer = _writer(db, project)
        if not writer or writer[0] != session:
            raise ProjectError("NOT_PROJECT_WRITER", "Only the current project session may edit its documents.")
        book, version_id, code = _scope(db, project, version_id)
        path = _doc_path(_layout(_project(db, project)), version_id, code, document, create=True)
        before, sha = _read(path)
        if ((mode == "create" and sha is not None) or (mode == "replace" and not expected_sha256)
                or (expected_sha256 is not None and sha != expected_sha256)):
            raise ProjectError("REVISION_CONFLICT", "Read the latest text and supply its sha256 before replacing.")
        data = ((before or "") + text if mode == "append" else text).encode()
        if len(data) > _MAX_BYTES:
            raise ProjectError("DOCUMENT_TOO_LARGE", "Split the note into files of at most 128 KiB.")
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".pending-", delete=False) as f:
            temp = Path(f.name)
            try:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
                if _read(path)[1] != sha:
                    raise ProjectError("REVISION_CONFLICT", "Document changed locally. Read it again.")
                os.replace(temp, path)
                fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
            finally:
                temp.unlink(missing_ok=True)
        return {"ok": True, "project_id": project, "version_id": version_id, "version_code": code, "document": document,
                "path": str(path), "sha256": hashlib.sha256(data).hexdigest(), "size_bytes": len(data)}


def output_path(session, value, *, checkpoint=None):
    if not enabled() or not session:
        return value
    base = Path(for_session(session)["artifacts_dir"])
    path = base / Path(value).expanduser()
    if not path.is_relative_to(base) or ".." in path.parts or path.resolve() != path or path.is_symlink():
        raise ProjectError("INVALID_PATH", f"Save under {base} or use a relative filename.")
    codes = None
    if checkpoint:
        with store._transaction() as db:
            row = db.execute("""SELECT seq, version_id FROM scene_steps t JOIN project_sessions m USING(session_id)
                WHERE checkpoint_id=? AND m.project_id=(SELECT project_id FROM project_sessions WHERE session_id=?)""",
                (checkpoint, session)).fetchone()
            if row:
                codes = naming.tags(db, naming.for_session(db, session), row)
    try:
        path = naming.artifact(path, base.parent.name, codes)
    except ValueError as exc:
        raise ProjectError("INVALID_PATH", str(exc)) from exc
    if path.is_symlink() or (path.exists() and not _regular(path.lstat())):
        raise ProjectError("INVALID_PATH", "Use an unlinked regular file.")
    return str(path)
