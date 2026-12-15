"""Request-local Session identity for the GPT-facing adapter."""
from __future__ import annotations

from contextvars import ContextVar

_SESSION_ID: ContextVar[str | None] = ContextVar("blender_adapter_session_id", default=None)


def current_session_id() -> str | None:
    return _SESSION_ID.get()


def bind_session(session_id: str | None):
    return _SESSION_ID.set(session_id)


def reset_session(token) -> None:
    _SESSION_ID.reset(token)
