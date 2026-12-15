# SPDX-License-Identifier: GPL-3.0-or-later
"""Sequential batch execution of registered structured operations (AX-03)."""

from __future__ import annotations

from blmcp.agent_ops.scheduling import local_lock

__all__ = ('register',)

import inspect
import time
from typing import Any

from blmcp.agent_ops._registry import all_operations, get_operation
from blmcp.metrics import record_tool_call
from blmcp.state import get_runtime
from blmcp.tools_helpers.connection import get_active_instance, use_instance
from mcp.server.fastmcp import FastMCP  # pylint: disable=import-error,no-name-in-module
from mcp.types import ToolAnnotations  # pylint: disable=import-error,no-name-in-module

_BATCH_LIMIT = 32


def register(mcp: FastMCP) -> None:
    @mcp.tool(annotations=ToolAnnotations(title="Scene Batch", destructiveHint=True, idempotentHint=False))
    def scene_batch(
        operations: list[dict[str, Any]],
        stop_on_error: bool = True,
    ) -> dict[str, object]:
        """Run a sequence of structured operations in one round trip. Each item is {"tool": name, "arguments": {...}}; execution stops at the first failing operation unless stop_on_error is false. Only structured operations are allowed; every item may carry its own request_id for retry safety."""
        arguments = locals().copy()
        started = time.monotonic()

        def _error(code: str, message: str) -> dict[str, object]:
            return {
                "ok": False,
                "error": {"code": code, "message": message, "recoverable": True},
                "revision": get_runtime().revision,
            }

        if not isinstance(operations, list) or not operations:
            result = _error("INVALID_ARGUMENT", "operations must be a non-empty list.")
        elif len(operations) > _BATCH_LIMIT:
            result = _error("INVALID_ARGUMENT", "operations is limited to {:d} items.".format(_BATCH_LIMIT))
        else:
            results: list[dict[str, object]] = []
            failed_at: int | None = None
            instance: dict[str, Any] | None = None
            instance_resolved = False
            instance_error: str | None = None

            with local_lock():
                for index, item in enumerate(operations):
                    if not isinstance(item, dict) or not isinstance(item.get("tool"), str):
                        entry = _error(
                            "INVALID_ARGUMENT",
                            "Each operation must be an object with a string 'tool' field.",
                        )
                    elif not isinstance(item.get("arguments", {}), dict):
                        entry = _error("INVALID_ARGUMENT", "'arguments' must be an object.")
                    else:
                        tool_name = item["tool"]
                        operation_arguments = item.get("arguments", {})
                        operation = get_operation(tool_name)
                        if operation is None:
                            entry = _error(
                                "INVALID_ARGUMENT",
                                "Unknown or non-batchable tool {!r} (available: {:s}).".format(
                                    tool_name, ", ".join(all_operations()),
                                ),
                            )
                        else:
                            signature = inspect.signature(operation)
                            accepts_extra = any(
                                parameter.kind == inspect.Parameter.VAR_KEYWORD
                                for parameter in signature.parameters.values()
                            )
                            unexpected = sorted(
                                key for key in operation_arguments
                                if key not in signature.parameters or key == "session_id"
                            )
                            if unexpected and not accepts_extra:
                                entry = _error(
                                    "INVALID_ARGUMENT",
                                    "Unexpected argument(s) for {!r}: {:s}".format(
                                        tool_name, ", ".join(unexpected),
                                    ),
                                )
                            else:
                                try:
                                    signature.bind(**operation_arguments)
                                except TypeError as ex:
                                    entry = _error(
                                        "INVALID_ARGUMENT",
                                        "Bad arguments for {!r}: {:s}".format(tool_name, str(ex)),
                                    )
                                else:
                                    if not instance_resolved:
                                        instance_resolved = True
                                        try:
                                            instance = get_active_instance()
                                            if not instance.get("reachable"):
                                                raise ConnectionError(
                                                    "No reachable Blender instance is selected."
                                                )
                                        except ConnectionError as ex:
                                            instance_error = str(ex)

                                    if instance_error is not None or instance is None:
                                        entry = _error(
                                            "OPERATION_FAILED",
                                            "Unable to execute {!r}: {:s}".format(
                                                tool_name,
                                                instance_error or "No Blender instance is selected.",
                                            ),
                                        )
                                    else:
                                        try:
                                            with use_instance(instance):
                                                entry = operation(**operation_arguments)
                                        except TypeError as ex:
                                            entry = _error(
                                                "INVALID_ARGUMENT",
                                                "Bad arguments for {!r}: {:s}".format(tool_name, str(ex)),
                                            )
                                        except Exception as ex:  # pylint: disable=broad-exception-caught
                                            entry = _error(
                                                "OPERATION_FAILED",
                                                "{:s}: {:s}".format(tool_name, str(ex)[:200]),
                                            )

                    results.append(entry)
                    if entry.get("ok") is not True and failed_at is None:
                        failed_at = index
                    if entry.get("ok") is not True and stop_on_error:
                        break

            result = {
                "ok": failed_at is None,
                "results": results,
                "failed_at": failed_at,
                "revision": get_runtime().revision,
            }

        record_tool_call("scene_batch", arguments, result, duration_ms=(time.monotonic() - started) * 1000.0)
        return result
