# SPDX-License-Identifier: GPL-3.0-or-later
"""Fixed execution limits. Hold the ownership lock only while pinning a target."""
from __future__ import annotations

from collections import Counter
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
import inspect
import os
import threading
from typing import Any

from blmcp import session_store
from blmcp.session_context import current_session_id, current_instance_id
from blmcp.tools_helpers.connection import use_instance

WORKERS = 4
RENDERS = 2
MUTATION_LOCK = threading.RLock()  # short ownership and submission transactions
_slots = threading.BoundedSemaphore(WORKERS)
_renders = threading.BoundedSemaphore(RENDERS)
_locks: dict[str, threading.RLock] = {}
_busy: Counter[tuple[str, str]] = Counter()
_inside = ContextVar("scene_guard", default=False)
_output_locks = [threading.RLock() for _ in range(64)]


def busy(session: str, instance: str | None) -> bool:
    with MUTATION_LOCK:
        return any(s == session and (instance is None or i == instance) for s, i in _busy)


def local_lock():
    """Legacy callers have one mutable process-wide selection."""
    return nullcontext() if _inside.get() else MUTATION_LOCK


def _scene_tool(name: str) -> bool:
    return not name.startswith(("task_", "blender_", "history_")) or name == "history_checkpoint"


@contextmanager
def _pin(session: str):
    with MUTATION_LOCK:
        captured = current_instance_id()
        target = (session_store.get_owned_instance(session, captured) if captured
                  else session_store.get_active_instance(session))
        if target is not None:
            key = (session, target["instance_id"])
            lock = _locks.setdefault(key[1], threading.RLock())
            _busy[key] += 1
    if target is None:
        yield None
        return
    try:
        with lock, use_instance(target):
            yield target
    finally:
        with MUTATION_LOCK:
            _busy[key] -= 1
            if not _busy[key]:
                del _busy[key]
                _locks.pop(key[1], None)


def invoke(fn, args, kwargs):
    """Called by the Session wrapper for both public tools and registry jobs."""
    from blmcp import continuity

    session = current_session_id()
    name = fn.__name__
    if not session or not _scene_tool(name):
        return fn(*args, **kwargs)
    nested = _inside.get()
    arguments = dict(inspect.signature(fn).bind(*args, **kwargs).arguments)
    render = name == "render_preview" or (
        name.startswith("execute_blender_code") and "render" in str(arguments.get("code", "")).lower()
    )
    output = arguments.get("output_path")
    path_lock = nullcontext()
    if output:
        path = os.path.realpath(os.path.expanduser(output))
        path_lock = _output_locks[hash(path) % len(_output_locks)]
    with (_pin(session) if not nested else nullcontext(True)) as pinned:
        if not pinned:
            return {"ok": False, "error": {"code": "NO_ACTIVE_INSTANCE", "message": "Select or resume a Blender instance."}}
        with (_slots if not nested else nullcontext()), (_renders if render else nullcontext()), path_lock:
            token = _inside.set(True)
            try:
                if name == "scene_batch":
                    return fn(*args, **kwargs)
                return continuity.record(session, current_instance_id(), name, arguments, lambda: fn(*args, **kwargs))
            finally:
                _inside.reset(token)
