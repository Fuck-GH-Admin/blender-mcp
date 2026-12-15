# SPDX-License-Identifier: GPL-3.0-or-later
"""Expose request-local session_id parameters on agent-profile MCP tools."""
from __future__ import annotations

import asyncio
import functools
import inspect
from types import FunctionType
from typing import Any, get_type_hints

from mcp.server.fastmcp import FastMCP

from blmcp.session_context import use_session

_SESSION_MANAGEMENT_TOOLS = {
    "blender_projects_list",
    "blender_project_read",
    "blender_project_create",
    "blender_project_checkout",
    "blender_sessions_list",
    "blender_session_open",
    "blender_session_set_default",
    "blender_session_status",
    "blender_session_instances",
    "blender_session_close",
}
_SESSION_OPTIONAL_TOOLS = {
    "blender_discover_installations",
    "task_capabilities",
}


class SessionAwareFastMCP(FastMCP):
    """Add a session_id schema field and bind it with ContextVar for each tool call."""

    async def call_tool(self, name, arguments):
        # FastMCP invokes synchronous functions on the event loop. Keep it free
        # for independent instances, cancellation and status calls.
        tool = self._tool_manager.get_tool(name)
        call = super().call_tool
        if tool is None or inspect.iscoroutinefunction(tool.fn):
            return await call(name, arguments)
        return await asyncio.to_thread(lambda: asyncio.run(call(name, arguments)))

    def tool(self, *args: Any, **kwargs: Any) -> Any:
        if len(args) == 1 and callable(args[0]) and not kwargs:
            return self.tool()(args[0])
        register = super().tool(*args, **kwargs)

        def decorate(fn: Any) -> Any:
            if fn.__name__ in _SESSION_MANAGEMENT_TOOLS or fn.__name__ in _SESSION_OPTIONAL_TOOLS:
                return register(fn)
            signature = inspect.signature(fn)
            if "session_id" in signature.parameters:
                return register(fn)

            parameter = inspect.Parameter(
                "session_id",
                kind=inspect.Parameter.KEYWORD_ONLY,
                default=None,
                annotation=str | None,
            )
            parameters = list(signature.parameters.values())
            insertion = next(
                (index for index, item in enumerate(parameters)
                 if item.kind == inspect.Parameter.VAR_KEYWORD),
                len(parameters),
            )
            parameters.insert(insertion, parameter)
            try:
                # Resolve postponed annotations while the original function
                # still has access to its defining module namespace.
                annotations = get_type_hints(fn, globalns=fn.__globals__)
            except (NameError, TypeError):
                annotations = dict(getattr(fn, "__annotations__", {}))
            annotations["session_id"] = str | None
            resolved_parameters = [
                item.replace(annotation=annotations[item.name])
                if item.name in annotations else item
                for item in parameters
            ]
            wrapped_signature = signature.replace(
                parameters=resolved_parameters,
                return_annotation=annotations.get("return", signature.return_annotation),
            )

            from blmcp.agent_ops.scheduling import invoke
            bind_session = use_session
            # Registry calls from a task or batch already have a bound context.
            if inspect.iscoroutinefunction(fn):
                async def wrapper_template(*args: Any, session_id: str | None = None, **kwargs: Any) -> Any:
                    if session_id is None:
                        return await fn(*args, **kwargs)
                    with bind_session(session_id):
                        return await fn(*args, **kwargs)
            else:
                def wrapper_template(*args: Any, session_id: str | None = None, **kwargs: Any) -> Any:
                    if session_id is None:
                        return invoke(fn, args, kwargs)
                    with bind_session(session_id):
                        return invoke(fn, args, kwargs)

            # The wrapper must resolve forward-referenced tool types in the
            # original module namespace (e.g. Primitive in object.py).
            wrapped = FunctionType(
                wrapper_template.__code__,
                fn.__globals__,
                fn.__name__,
                wrapper_template.__defaults__,
                wrapper_template.__closure__,
            )
            wrapped.__kwdefaults__ = wrapper_template.__kwdefaults__
            functools.update_wrapper(wrapped, fn)
            wrapped.__signature__ = wrapped_signature
            wrapped.__annotations__ = annotations
            wrapped.__doc__ = inspect.cleandoc(fn.__doc__) if fn.__doc__ else None
            return register(wrapped)

        return decorate
