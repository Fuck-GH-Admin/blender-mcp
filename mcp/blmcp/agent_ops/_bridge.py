# SPDX-License-Identifier: GPL-3.0-or-later
"""Server-side plumbing shared by semantic agent operations."""

from __future__ import annotations

from blmcp.agent_ops.scheduling import local_lock, MUTATION_LOCK as MUTATION_LOCK

import time

from blmcp import naming
from blmcp.metrics import record_tool_call
from blmcp.security import SafeCodeViolation, validate_blender_code
from blmcp.state import get_runtime
from blmcp.state.runtime import request_fingerprint
from blmcp.tools_helpers.connection import send_code

__all__ = (
    "execute_fallback_code",
    "load_toolcode",
    "resolve_object",
    "resolve_objects",
    "run_mutation",
    "run_query",
    "wrap_fallback_code",
)


def load_toolcode(module_file: str, *, use_result: bool = True) -> str:
    """Load toolcode, converting NamedTuple results unless it returns a dict directly."""
    from blmcp.tools_helpers import toolcode_load_from_filepath, toolcode_wrap_with_calling_convention

    return toolcode_wrap_with_calling_convention(toolcode_load_from_filepath(module_file), use_result=use_result)


# Sentinel names used by `wrap_fallback_code`; never part of the tool contract.
_FALLBACK_BEFORE = "_blmcp_objects_before"


def wrap_fallback_code(code: str) -> str:
    """Wrap agent-generated code with a lightweight scene-change probe.

    The probe compares object name sets before and after execution and stores
    the verdict in the ``result`` dict (promoted to the envelope key
    ``scene_changed`` by :func:`execute_fallback_code`).  It deliberately
    does not advance the revision: only committed structured mutations do that.
    """
    prefix = (
        "import bpy as _blmcp_bpy\n"
        "{:s} = frozenset(obj.name for obj in _blmcp_bpy.data.objects)\n".format(_FALLBACK_BEFORE)
    )
    suffix = (
        "\ntry:\n"
        "    _blmcp_objects_after = frozenset(obj.name for obj in _blmcp_bpy.data.objects)\n"
        "    if isinstance(result, dict):\n"
        "        result[\"_scene_changed\"] = _blmcp_objects_after != {:s}\n"
        "        result[\"_scene_names\"] = sorted(_blmcp_objects_after)\n"
        "except Exception:  # noqa: BLE001 - the probe must never mask agent errors\n"
        "    pass\n"
    ).format(_FALLBACK_BEFORE)
    artifact_prefix = naming.script_prefix()
    if artifact_prefix:
        prefix += f"BLMCP_ARTIFACT_PREFIX = {artifact_prefix!r}\n"
    return prefix + code + suffix


def _short_message(value: object) -> str:
    lines = [line.strip() for line in str(value).splitlines() if line.strip()]
    return (lines[-1] if lines else "The Blender bridge returned an unspecified error.")[:320]


def _error(code: str, message: str, suggested_action: str | None = None) -> dict[str, object]:
    error: dict[str, object] = {"code": code, "message": message, "recoverable": True}
    if suggested_action:
        error["suggested_action"] = suggested_action
    return {"ok": False, "error": error, "revision": get_runtime().revision}


def _finish(tool: str, arguments: dict[str, object], result: dict[str, object], started: float, generated_python_chars: int) -> dict[str, object]:
    """Attach timing and append the local JSONL observation for one tool call."""
    record_tool_call(
        tool, arguments, result,
        generated_python_chars=generated_python_chars,
        duration_ms=(time.monotonic() - started) * 1000.0,
    )
    return result


def _connection_failure(ex: ConnectionError) -> dict[str, object]:
    message = str(ex)
    code = getattr(ex, "code", None)
    if isinstance(code, str):
        suggested = {
            "SESSION_REQUIRED": "blender_projects_list",
            "NO_ACTIVE_INSTANCE": "blender_instance_acquire",
            "INSTANCE_NOT_OWNED": "blender_instance_acquire",
            "INSTANCE_IN_USE": "blender_instances_list",
            "INSTANCE_ID_MISMATCH": "blender_instance_status",
            "INSTANCE_CAPABILITY_REQUIRED": "update_blender_addon",
            "BLENDER_INSTANCE_UNAVAILABLE": "blender_instances_list",
            "UNKNOWN_OUTCOME": "inspect_scene_before_retrying",
        }.get(code, "blender_instances_list")
        return _error(code, message, suggested)
    if getattr(ex, "execution_may_have_started", False):
        return _error(
            "UNKNOWN_OUTCOME",
            message,
            "inspect_scene_before_retrying",
        )
    if "Multiple Blender instances found" in message:
        return _error("BLENDER_INSTANCE_AMBIGUOUS", message, "blender_instances_list")
    return _error("BLENDER_INSTANCE_UNAVAILABLE", message, "blender_instances_list")


def _bridge_result(response: dict[str, object]) -> dict[str, object]:
    if response.get("status") != "ok":
        return _error("BLENDER_EXECUTION_FAILED", _short_message(response.get("message")), "scene_summary")
    result = response.get("result")
    if not isinstance(result, dict):
        return _error("INVALID_BRIDGE_RESULT", "The Blender operation returned a non-object result.")
    return result


def resolve_object(identifier: str) -> str:
    return get_runtime().resolve_object(identifier)


def resolve_objects(identifiers: list[str]) -> list[str]:
    return [resolve_object(identifier) for identifier in identifiers]


def run_query(
    tool: str,
    arguments: dict[str, object],
    code: str,
    *,
    record: bool = True,
) -> dict[str, object]:
    """Run trusted read-only toolcode and normalize its envelope."""
    started = time.monotonic()
    with local_lock():
        try:
            result = _bridge_result(send_code(code, strict_json=True))
        except ConnectionError as ex:
            result = _connection_failure(ex)
        if result.get("ok") is True:
            result = dict(result)
            result["revision"] = get_runtime().revision
            get_runtime().register_references(result)
    return _finish(tool, arguments, result, started, 0) if record else result


def run_mutation(
    tool: str,
    arguments: dict[str, object],
    code: str,
    *,
    expected_revision: int | None = None,
    request_id: str | None = None,
) -> dict[str, object]:
    """Run trusted toolcode with revision checks and fingerprinted retry acknowledgements."""
    started = time.monotonic()
    with local_lock():
        runtime = get_runtime()
        fingerprint = request_fingerprint(tool, arguments) if request_id else None
        cached = runtime.completed_request(request_id, fingerprint)
        if cached is not None:
            return _finish(tool, arguments, cached, started, 0)
        if expected_revision is not None:
            stale = runtime.stale_error(expected_revision)
            if stale is not None:
                return _finish(tool, arguments, stale, started, 0)

        try:
            result = _bridge_result(send_code(code, strict_json=True))
        except ConnectionError as ex:
            result = _connection_failure(ex)
        if result.get("ok") is not True:
            result = dict(result)
            result.setdefault("revision", runtime.revision)
            return _finish(tool, arguments, result, started, 0)
        return _finish(tool, arguments, runtime.commit(result, request_id, fingerprint), started, 0)


def execute_fallback_code(
    tool: str,
    arguments: dict[str, object],
    code: str,
    *,
    unsafe_python: bool,
    debug: bool,
) -> dict[str, object]:
    """Execute agent-generated code through the optional safe AST guard."""
    started = time.monotonic()
    with local_lock():
        if not unsafe_python:
            try:
                validate_blender_code(code)
            except SafeCodeViolation as ex:
                return _finish(
                    tool, arguments,
                    _error("SAFE_CODE_REJECTED", str(ex), "use_structured_tool_or_rewrite_code"),
                    started, len(code),
                )

        try:
            response = send_code(wrap_fallback_code(code), strict_json=False)
        except ConnectionError as ex:
            return _finish(tool, arguments, _connection_failure(ex), started, len(code))
        if response.get("status") != "ok":
            failure_result = _error("BLENDER_EXECUTION_FAILED", _short_message(response.get("message")), "search_api_docs")
            if debug:
                failure_result["debug"] = str(response.get("message", ""))[:4000]
            return _finish(tool, arguments, failure_result, started, len(code))
        result: dict[str, object] = {"ok": True, "result": response.get("result")}
        payload = result["result"]
        if isinstance(payload, dict):
            scene_changed = payload.pop("_scene_changed", None)
            if isinstance(scene_changed, bool):
                result["scene_changed"] = scene_changed
            names = payload.pop("_scene_names", None)
            if isinstance(names, list):
                get_runtime().update_known_objects(frozenset(str(name) for name in names))
        for key in ("stdout", "stderr"):
            if key in response:
                result[key] = str(response[key])[:4000]
        return _finish(tool, arguments, result, started, len(code))
