# SPDX-License-Identifier: GPL-3.0-or-later
"""Out-of-band call metrics for upstream-registered tools.

Benchmark v2 requires symmetric per-call metrics on the ``official`` profile,
but upstream tool modules must stay untouched.  Instead of editing them, this
wrapper patches the registered tool callables *after* registration, recording
the same JSONL observation the agent-native layer produces.

This is measurement plumbing for the ``official`` baseline profile only.
"""

from __future__ import annotations

import time

from blmcp.metrics.context import record_tool_call
from blmcp.settings import agent_mode_enabled

__all__ = ("wrap_official_tools",)

_PYTHON_ARGUMENT_TOOLS = ("execute_blender_code", "execute_blender_code_for_cli")


def _derive_ok(result: object) -> bool | None:
    """Map upstream result conventions onto the compact ok flag."""
    if not isinstance(result, dict):
        return None
    if "ok" in result:
        return bool(result["ok"])
    if result.get("status") == "error":
        return False
    if result.get("status") == "ok":
        return True
    return None


def _wrapped_call(name: str, original: object, kwargs: dict[str, object]) -> object:
    started = time.monotonic()
    try:
        result = original(**kwargs)
    except Exception as ex:  # pylint: disable=broad-exception-caught
        record_tool_call(
            name, kwargs,
            {"ok": False, "error": {"code": "TOOL_RAISED", "message": str(ex)[:200]}},
            generated_python_chars=0,
            duration_ms=(time.monotonic() - started) * 1000.0,
        )
        raise
    generated = len(kwargs["code"]) if name in _PYTHON_ARGUMENT_TOOLS and isinstance(kwargs.get("code"), str) else 0
    # record_tool_call derives ok from an `ok` key; upstream results use
    # status conventions, so inject the derived flag into the recorded copy.
    recordable = dict(result) if isinstance(result, dict) else result
    derived_ok = _derive_ok(result)
    if isinstance(recordable, dict) and "ok" not in recordable and derived_ok is not None:
        recordable["ok"] = derived_ok
    record_tool_call(
        name, kwargs, recordable,
        generated_python_chars=generated,
        duration_ms=(time.monotonic() - started) * 1000.0,
    )
    return result


def wrap_official_tools(server: object) -> int:
    """Patch every registered upstream tool callable with call metrics.

    Agent-profile tools record through the bridge already; wrapping them here
    would double-count, so this only acts on the upstream (official) profile.
    """
    if agent_mode_enabled():
        return 0
    tools = server._tool_manager._tools  # noqa: SLF001 - SDK 1.x internal, read-only patch point
    count = 0
    for name, tool in tools.items():
        original = tool.fn
        if getattr(original, "_blmcp_metrics_wrapped", False):
            continue

        def wrapper(_original: object = original, _name: str = name, **kwargs: object) -> object:
            return _wrapped_call(_name, _original, kwargs)

        wrapper._blmcp_metrics_wrapped = True  # type: ignore[attr-defined]
        tool.fn = wrapper
        count += 1
    return count
