# SPDX-License-Identifier: GPL-3.0-or-later
"""Request-local Blender session and instance identity."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar, Token
from typing import Iterator

_SESSION_ID: ContextVar[str | None] = ContextVar("blmcp_session_id", default=None)
_INSTANCE_ID: ContextVar[str | None] = ContextVar("blmcp_instance_id", default=None)


def current_session_id() -> str | None:
    return _SESSION_ID.get()


def current_instance_id() -> str | None:
    return _INSTANCE_ID.get()


def set_current_instance_id(instance_id: str | None) -> Token[str | None]:
    return _INSTANCE_ID.set(instance_id)


def reset_current_instance_id(token: Token[str | None]) -> None:
    _INSTANCE_ID.reset(token)


@contextmanager
def use_session(session_id: str | None) -> Iterator[str | None]:
    """Bind a validated session token for the lifetime of one MCP request."""
    from blmcp.session_store import resolve_session_id

    resolved = resolve_session_id(session_id) if session_id else None
    session_token = _SESSION_ID.set(resolved)
    instance_token = _INSTANCE_ID.set(None)
    try:
        yield resolved
    finally:
        _INSTANCE_ID.reset(instance_token)
        _SESSION_ID.reset(session_token)
