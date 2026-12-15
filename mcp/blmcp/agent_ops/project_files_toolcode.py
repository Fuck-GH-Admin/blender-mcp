# SPDX-License-Identifier: GPL-3.0-or-later
"""Blender-side project save and model export operations."""

from __future__ import annotations

__all__ = ("ExportParams", "InfoParams", "SaveCopyParams", "main")

import os
from typing import NamedTuple


class InfoParams(NamedTuple):
    pass


class SaveCopyParams(NamedTuple):
    output_path: str
    overwrite: bool


class ExportParams(NamedTuple):
    output_path: str
    format: str
    selected_only: bool
    apply_modifiers: bool


# @include_begin: _toolcode_runtime.py
# @include_end


def _target_path(path: str, extension: str, overwrite: bool) -> str:
    if not isinstance(path, str) or not path.strip():
        raise ToolError("INVALID_ARGUMENT", "output_path cannot be empty.")
    output = os.path.abspath(os.path.expanduser(path))
    if os.path.splitext(output)[1].lower() != extension:
        raise ToolError("INVALID_ARGUMENT", "output_path must use the {!r} extension.".format(extension))
    parent = os.path.dirname(output)
    if not os.path.isdir(parent):
        raise ToolError("INVALID_ARGUMENT", "Output directory does not exist: {!r}".format(parent))
    if os.path.exists(output) and not overwrite:
        raise ToolError("FILE_EXISTS", "Refusing to overwrite existing file {!r}; pass overwrite=true explicitly.".format(output))
    return output


def project_info(params: InfoParams) -> dict[str, object]:
    import bpy  # pylint: disable=import-error,no-name-in-module

    path = bpy.data.filepath
    return {
        "ok": True,
        "filepath": path or None,
        "is_saved": bool(path),
        "is_dirty": bool(bpy.data.is_dirty),
        "blend_version": bpy.app.version_string,
        "scene": bpy.context.scene.name,
        "object_count": len(bpy.data.objects),
    }


def save_copy(params: SaveCopyParams) -> dict[str, object]:
    import bpy  # pylint: disable=import-error,no-name-in-module

    try:
        output = _target_path(params.output_path, ".blend", params.overwrite)
        result = bpy.ops.wm.save_as_mainfile(filepath=output, check_existing=False, copy=True)
        if "FINISHED" not in result or not os.path.isfile(output):
            raise ToolError("SAVE_FAILED", "Blender did not confirm a completed .blend copy.")
        return {
            "ok": True,
            "filepath": output,
            "size_bytes": os.path.getsize(output),
            "active_project_path": bpy.data.filepath or None,
            "active_path_unchanged": bpy.data.filepath != output,
        }
    except ToolError as ex:
        return {"ok": False, "error": {"code": ex.code, "message": ex.message, "recoverable": True}}


def export_model(params: ExportParams) -> dict[str, object]:
    import bpy  # pylint: disable=import-error,no-name-in-module

    formats = {
        "GLB": (".glb", bpy.ops.export_scene.gltf if hasattr(bpy.ops.export_scene, "gltf") else None),
        "FBX": (".fbx", bpy.ops.export_scene.fbx if hasattr(bpy.ops.export_scene, "fbx") else None),
        "OBJ": (".obj", bpy.ops.wm.obj_export if hasattr(bpy.ops.wm, "obj_export") else None),
        "STL": (".stl", bpy.ops.wm.stl_export if hasattr(bpy.ops.wm, "stl_export") else None),
        "USD": (".usd", bpy.ops.wm.usd_export if hasattr(bpy.ops.wm, "usd_export") else None),
    }
    spec = formats.get(params.format)
    if spec is None:
        return {"ok": False, "error": {"code": "INVALID_ARGUMENT", "message": "format must be GLB, FBX, OBJ, STL or USD.", "recoverable": True}}
    extension, operator = spec
    if operator is None:
        return {"ok": False, "error": {"code": "UNSUPPORTED_FORMAT", "message": "The current Blender build does not provide the {} exporter.".format(params.format), "recoverable": True}}
    try:
        output = _target_path(params.output_path, extension, False)
        kwargs: dict[str, object] = {"filepath": output}
        if params.format == "GLB":
            kwargs["export_format"] = "GLB"
            kwargs["use_selection"] = params.selected_only
            kwargs["export_apply"] = params.apply_modifiers
        elif params.format == "FBX":
            kwargs["use_selection"] = params.selected_only
            kwargs["use_mesh_modifiers"] = params.apply_modifiers
        elif params.format == "OBJ":
            kwargs["export_selected_objects"] = params.selected_only
            kwargs["apply_modifiers"] = params.apply_modifiers
        elif params.format == "STL":
            kwargs["export_selected_objects"] = params.selected_only
            kwargs["apply_modifiers"] = params.apply_modifiers
        elif params.format == "USD":
            kwargs["selected_objects_only"] = params.selected_only
        status = operator(**kwargs)
        if "FINISHED" not in status or not os.path.isfile(output):
            raise ToolError("EXPORT_FAILED", "Blender exporter did not produce the requested file.")
        return {
            "ok": True,
            "filepath": output,
            "format": params.format,
            "size_bytes": os.path.getsize(output),
            "selected_only": params.selected_only,
        }
    except ToolError as ex:
        return {"ok": False, "error": {"code": ex.code, "message": ex.message, "recoverable": True}}
    except Exception as ex:  # pylint: disable=broad-exception-caught
        return {"ok": False, "error": {"code": "EXPORT_FAILED", "message": "{}: {}".format(type(ex).__name__, str(ex)[:400]), "recoverable": True}}


def main(params: object) -> dict[str, object]:
    if isinstance(params, InfoParams):
        return project_info(params)
    if isinstance(params, SaveCopyParams):
        return save_copy(params)
    if isinstance(params, ExportParams):
        return export_model(params)
    return {"ok": False, "error": {"code": "INVALID_ARGUMENT", "message": "Unsupported project file operation.", "recoverable": True}}
