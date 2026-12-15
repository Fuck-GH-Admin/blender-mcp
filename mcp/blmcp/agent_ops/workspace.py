# SPDX-License-Identifier: GPL-3.0-or-later
"""Public project operations run without a selected Blender instance."""
from __future__ import annotations

from typing import Any, Literal

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from blmcp import projects, session_store


def _call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except projects.ProjectError as exc:
        return {"ok": False, "error": {"code": exc.code, "message": str(exc)}}
    except OSError:
        return {"ok": False, "error": {"code": "PROJECT_IO_ERROR", "message": "Check local project files."}}


def register(mcp: FastMCP) -> None:
    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def blender_projects_list(query: str = "", offset: int = 0, limit: int = 30) -> dict[str, Any]:
        """Find projects by project name, ID or filename across chats without starting Blender."""
        return _call(projects.index, query, offset, limit)

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def blender_project_read(project_id: str, document: str | None = None, version_id: str | None = None,
                             offset: int = 0, limit: int = 30) -> dict[str, Any]:
        """List files and versions, inspect one version's steps, or read a project or version document."""
        return _call(projects.read, project_id, document, version_id, offset, limit)

    @mcp.tool(annotations=ToolAnnotations(destructiveHint=False, idempotentHint=False))
    def blender_project_create(name: str, distinct_from: str | None = None) -> dict[str, Any]:
        """Create a new work and writer. Supply distinct_from only for an intentionally separate work."""
        if not projects.enabled():
            return {"ok": False, "error": {"code": "PROJECTS_DISABLED", "message": "Configure BLMCP_PROJECTS_DIR."}}
        return _call(session_store.open_session, name, distinct_from=distinct_from)

    @mcp.tool(annotations=ToolAnnotations(destructiveHint=False, idempotentHint=False))
    def blender_project_checkout(project_id: str, name: str) -> dict[str, Any]:
        """Create a new exclusive session for a released project. Never takes over a live session."""
        return _call(projects.checkout, project_id, name)

    @mcp.tool(annotations=ToolAnnotations(destructiveHint=True, idempotentHint=False))
    def blender_project_write(session_id: str, project_id: str, document: str, text: str,
                              version_id: str | None = None, mode: Literal["append", "create", "replace"] = "append",
                              expected_sha256: str | None = None) -> dict[str, Any]:
        """Write a Markdown or TXT document as the current writer. Replace requires the last read hash."""
        return _call(projects.write, session_id, project_id, document, text, version_id, mode, expected_sha256)
