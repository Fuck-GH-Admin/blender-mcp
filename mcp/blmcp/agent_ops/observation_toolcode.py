# SPDX-License-Identifier: GPL-3.0-or-later
"""Blender-side implementation of compact scene and object observation."""


from __future__ import annotations

__all__ = (
    'InspectObjectParams', 'InspectObjectResult', 'RefreshParams', 'RefreshResult',
    'SceneSummaryParams', 'SceneSummaryResult', 'SearchParams', 'SearchResult',
    'main', 'inspect_object', 'refresh', 'scene_summary', 'search',
)

from collections import Counter
from typing import NamedTuple


class SceneSummaryParams(NamedTuple):
    pass


class SearchParams(NamedTuple):
    name_pattern: str | None
    object_type: str | None
    collection: str | None
    material: str | None
    visible: bool | None
    limit: int


class InspectObjectParams(NamedTuple):
    object: str


class RefreshParams(NamedTuple):
    pass


# @include_begin: _toolcode_runtime.py
# @include_end


class SceneSummaryResult(NamedTuple):
    ok: bool
    scene_name: str | None = None
    object_count: int | None = None
    object_types: dict[str, int] | None = None
    collection_count: int | None = None
    active: dict[str, str] | None = None
    selected: list[dict[str, str]] | None = None
    camera: dict[str, str] | None = None
    mode: str | None = None
    render_engine: str | None = None
    frame_current: int | None = None
    frame_start: int | None = None
    frame_end: int | None = None
    resolution: dict[str, int] | None = None
    render_samples: int | None = None
    error: dict[str, object] | None = None


class SearchResult(NamedTuple):
    ok: bool
    objects: list[dict[str, object]] | None = None
    total_matches: int | None = None
    truncated: bool | None = None
    error: dict[str, object] | None = None


class InspectObjectResult(NamedTuple):
    ok: bool
    object: dict[str, object] | None = None
    error: dict[str, object] | None = None


class RefreshResult(NamedTuple):
    ok: bool
    object_count: int | None = None
    names: list[str] | None = None
    active: dict[str, str] | None = None
    selected: list[dict[str, str]] | None = None
    error: dict[str, object] | None = None


def scene_summary() -> SceneSummaryResult:
    import bpy  # pylint: disable=import-error,no-name-in-module

    active = bpy.context.view_layer.objects.active
    scene = bpy.context.scene
    render = scene.render
    engine = scene.render.engine
    samples = None
    if engine == "CYCLES" and hasattr(scene, "cycles"):
        samples = int(scene.cycles.samples)
    elif hasattr(scene, "eevee"):
        samples = int(getattr(scene.eevee, "taa_render_samples", 0)) or None
    return SceneSummaryResult(
        ok=True,
        scene_name=scene.name,
        object_count=len(bpy.data.objects),
        object_types=dict(sorted(Counter(obj.type for obj in bpy.data.objects).items())),
        collection_count=len(bpy.data.collections),
        active=object_ref(active) if active else None,
        selected=sorted((object_ref(obj) for obj in _selected_objects(bpy.context)), key=lambda ref: ref["id"]),
        camera=object_ref(scene.camera) if scene.camera else None,
        mode=_context_mode(bpy.context),
        render_engine=engine,
        frame_current=int(scene.frame_current),
        frame_start=int(scene.frame_start),
        frame_end=int(scene.frame_end),
        resolution={
            "width": int(render.resolution_x),
            "height": int(render.resolution_y),
            "percentage": int(render.resolution_percentage),
        },
        render_samples=samples,
    )


def search(params: SearchParams) -> SearchResult:
    import fnmatch
    import bpy  # pylint: disable=import-error,no-name-in-module

    if not 1 <= params.limit <= 100:
        return SearchResult(
            ok=False,
            error={"code": "INVALID_ARGUMENT", "message": "limit must be between 1 and 100.", "recoverable": True},
        )
    matches: list[dict[str, object]] = []
    for obj in sorted(bpy.data.objects, key=lambda item: item.name.casefold()):
        if params.name_pattern and not fnmatch.fnmatchcase(obj.name.casefold(), params.name_pattern.casefold()):
            continue
        if params.object_type and obj.type != params.object_type:
            continue
        if params.collection and all(col.name != params.collection for col in obj.users_collection):
            continue
        if params.material:
            material_names = [slot.material.name for slot in obj.material_slots if slot.material]
            if params.material not in material_names:
                continue
        if params.visible is not None and bool(obj.visible_get()) != params.visible:
            continue
        matches.append({
            **object_ref(obj),
            "type": obj.type,
            "location": [round(float(value), 4) for value in obj.matrix_world.translation],
            "dimensions": [round(float(value), 4) for value in obj.dimensions],
        })
    return SearchResult(
        ok=True,
        objects=matches[:params.limit],
        total_matches=len(matches),
        truncated=len(matches) > params.limit,
    )


def inspect_object(params: InspectObjectParams) -> InspectObjectResult:
    import bpy  # pylint: disable=import-error,no-name-in-module

    obj = bpy.data.objects.get(params.object)
    if obj is None:
        return InspectObjectResult(
            ok=False,
            error={
                "code": "OBJECT_NOT_FOUND",
                "message": "Object {!r} does not exist.".format(params.object),
                "recoverable": True,
                "suggested_action": "search_objects",
            },
        )

    from mathutils import Vector  # pylint: disable=import-error,no-name-in-module

    world_corners = [obj.matrix_world @ Vector(corner) for corner in obj.bound_box]
    if world_corners:
        world_bounds = {
            "min": [round(float(min(corner[index] for corner in world_corners)), 5) for index in range(3)],
            "max": [round(float(max(corner[index] for corner in world_corners)), 5) for index in range(3)],
        }
    else:
        world_bounds = None

    rotation: dict[str, object] = {
        "mode": obj.rotation_mode,
        "euler_radians": [round(float(value), 6) for value in obj.rotation_euler],
    }
    if obj.rotation_mode == "QUATERNION":
        rotation["quaternion"] = [round(float(value), 6) for value in obj.rotation_quaternion]
    elif obj.rotation_mode == "AXIS_ANGLE":
        rotation["axis_angle"] = [round(float(value), 6) for value in obj.rotation_axis_angle]

    details: dict[str, object] = {
        **object_ref(obj),
        "type": obj.type,
        "location_local": [round(float(value), 5) for value in obj.location],
        "location_world": [round(float(value), 5) for value in obj.matrix_world.translation],
        "rotation": rotation,
        "scale": [round(float(value), 5) for value in obj.scale],
        "dimensions_world": [round(float(value), 5) for value in obj.dimensions],
        "world_bounds": world_bounds,
        "visible_viewport": bool(obj.visible_get()),
        "visible_render": not bool(obj.hide_render),
        "collections": sorted(collection.name for collection in obj.users_collection),
        "parent": object_ref(obj.parent) if obj.parent else None,
        "children": sorted((object_ref(child) for child in obj.children), key=lambda item: item["name"]),
        "materials": [
            {"slot": index, "name": slot.material.name if slot.material else None}
            for index, slot in enumerate(obj.material_slots)
        ],
        "modifiers": [
            {
                "name": modifier.name,
                "type": modifier.type,
                "show_viewport": bool(modifier.show_viewport),
                "show_render": bool(modifier.show_render),
            }
            for modifier in obj.modifiers
        ],
    }
    return InspectObjectResult(ok=True, object=details)


def refresh(params: RefreshParams) -> RefreshResult:
    import bpy  # pylint: disable=import-error,no-name-in-module

    active = bpy.context.view_layer.objects.active
    return RefreshResult(
        ok=True,
        object_count=len(bpy.data.objects),
        names=sorted(obj.name for obj in bpy.data.objects),
        active=object_ref(active) if active else None,
        selected=sorted((object_ref(obj) for obj in _selected_objects(bpy.context)), key=lambda ref: ref["id"]),
    )


def main(params: object) -> SceneSummaryResult | SearchResult | InspectObjectResult | RefreshResult:
    if isinstance(params, SceneSummaryParams):
        return scene_summary()
    if isinstance(params, SearchParams):
        return search(params)
    if isinstance(params, InspectObjectParams):
        return inspect_object(params)
    if isinstance(params, RefreshParams):
        return refresh(params)
    return SearchResult(ok=False, error={"code": "INVALID_ARGUMENT", "message": "Unsupported observation parameters.", "recoverable": True})
