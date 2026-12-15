# SPDX-License-Identifier: GPL-3.0-or-later
"""Local project inspection, non-destructive save copies and model export."""

from __future__ import annotations

__all__ = ("register",)

from typing import Literal

from blmcp import projects
from blmcp.session_context import current_session_id
from blmcp.agent_ops._bridge import load_toolcode, run_mutation, run_query
from blmcp.tools_helpers import toolcode_format_call
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

_TOOL_CALL = load_toolcode(__file__, use_result=False)


def save_internal_copy(output_path: str, overwrite: bool = False) -> dict[str, object]:
    """Trusted checkpoint storage and already-scoped user outputs."""
    from blmcp.agent_ops.project_files_toolcode import SaveCopyParams
    args = {"output_path": output_path, "overwrite": overwrite}
    return run_mutation("project_save_copy", args, toolcode_format_call(_TOOL_CALL, SaveCopyParams(output_path, overwrite)))


def register(mcp: FastMCP) -> None:
    from blmcp.agent_ops.project_files_toolcode import ExportParams, InfoParams
    from blmcp.agent_ops import _registry

    @mcp.tool(annotations=ToolAnnotations(title="Get Blender Project Info", readOnlyHint=True))
    def project_info() -> dict[str, object]:
        """Return active .blend path, dirty/saved state, Blender version, scene and object count."""
        return run_query("project_info", {}, toolcode_format_call(_TOOL_CALL, InfoParams()))

    @mcp.tool(annotations=ToolAnnotations(title="Save Blender Project Copy", destructiveHint=True, idempotentHint=False))
    def project_save_copy(output_path: str, overwrite: bool = False) -> dict[str, object]:
        """Save a recoverable .blend copy without changing the active project path. Existing files are never overwritten unless overwrite=true."""
        try:
            return save_internal_copy(projects.output_path(current_session_id(), output_path), overwrite)
        except projects.ProjectError as exc:
            return {"ok": False, "error": {"code": exc.code, "message": str(exc)}}

    @mcp.tool(annotations=ToolAnnotations(title="Export Blender Model", destructiveHint=True, idempotentHint=False))
    def project_export_model(
        output_path: str,
        format: Literal["GLB", "FBX", "OBJ", "STL", "USD"],
        selected_only: bool = True,
        apply_modifiers: bool = True,
    ) -> dict[str, object]:
        """Export selected objects (default) or the full scene to GLB, FBX, OBJ, STL or USD. Refuses to overwrite existing files."""
        try:
            output_path = projects.output_path(current_session_id(), output_path)
        except projects.ProjectError as exc:
            return {"ok": False, "error": {"code": exc.code, "message": str(exc)}}
        args = {"output_path": output_path, "format": format, "selected_only": selected_only, "apply_modifiers": apply_modifiers}
        return run_mutation("project_export_model", args, toolcode_format_call(_TOOL_CALL, ExportParams(output_path, format, selected_only, apply_modifiers)))

    _registry.register_operation("project_save_copy", project_save_copy)
    _registry.register_operation("project_export_model", project_export_model)
