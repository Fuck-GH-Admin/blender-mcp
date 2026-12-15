"""Expose a session_id parameter on each Blender-facing Adapter tool."""
from __future__ import annotations

import functools
import inspect
from types import FunctionType
from typing import Any, get_type_hints

from mcp.server.fastmcp import FastMCP

from blender_gpt_adapter.session_context import bind_session, reset_session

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
    "blender_adapter_status",
    "blender_task_capabilities",
}


class SessionAwareFastMCP(FastMCP):
    """Bind explicit per-call Session IDs without assuming tunnel connection identity."""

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

            bind = bind_session
            reset = reset_session
            if inspect.iscoroutinefunction(fn):
                async def wrapper_template(*args: Any, session_id: str | None = None, **kwargs: Any) -> Any:
                    token = bind(session_id)
                    try:
                        return await fn(*args, **kwargs)
                    finally:
                        reset(token)
            else:
                def wrapper_template(*args: Any, session_id: str | None = None, **kwargs: Any) -> Any:
                    token = bind(session_id)
                    try:
                        return fn(*args, **kwargs)
                    finally:
                        reset(token)

            # Preserve the original tool module globals for type resolution.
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
