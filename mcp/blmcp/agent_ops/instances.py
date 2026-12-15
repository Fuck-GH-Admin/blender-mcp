# SPDX-License-Identifier: GPL-3.0-or-later
"""Discover Blender instances and manage exclusive Session ownership."""
from __future__ import annotations

__all__ = ("register",)

import asyncio
from typing import Any
import os

from blmcp import continuity, lifecycle, session_store
from blmcp.tools_helpers.blender_process import Mode, installations
from blmcp.session_context import current_session_id
from blmcp.agent_ops._bridge import MUTATION_LOCK
from blmcp.state import reset_runtime
from blmcp.state.runtime import clear_session_runtime
from blmcp.tools_helpers.connection import (
    BlenderRoutingError,
    discover_instances,
    get_active_instance,
    list_instances,
    select_instance,
    clear_instance_selection,
    verify_session_instance,
)
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations


def _error(code: str, message: str, recoverable: bool = True) -> dict[str, Any]:
    return {
        "ok": False,
        "error": {"code": code, "message": message, "recoverable": recoverable},
    }


def _required_session() -> str | None:
    return current_session_id()


def _strict_session_required() -> bool:
    return os.environ.get("BLMCP_REQUIRE_SESSION", "").strip().lower() in {"1", "true", "yes", "on"}


def register(mcp: FastMCP) -> None:
    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def blender_discover_installations() -> dict[str, Any]:
        """Inspect configured Blender source, version hint, enabled modes and desktop without starting it."""
        return installations()

    async def launch(request_id: str, mode: Mode, *, connect: bool) -> dict[str, Any]:
        session = current_session_id()
        if not session:
            return _error("SESSION_REQUIRED", "Reuse your session_id. Check blender_projects_list for handoff.")
        return await asyncio.to_thread(lifecycle.request, session, request_id, mode, connect=connect)

    @mcp.tool(annotations=ToolAnnotations(destructiveHint=False, idempotentHint=True))
    async def blender_launch(request_id: str, mode: Mode) -> dict[str, Any]:
        """Launch a new isolated Blender when locally enabled. Keep request_id stable on retries."""
        return await launch(request_id, mode, connect=False)

    @mcp.tool(annotations=ToolAnnotations(destructiveHint=False, idempotentHint=True))
    async def blender_connect_or_launch(request_id: str, mode: Mode) -> dict[str, Any]:
        """Reuse a matching active or free pool Blender, otherwise launch an isolated instance when enabled."""
        return await launch(request_id, mode, connect=True)

    @mcp.tool(annotations=ToolAnnotations(destructiveHint=False, idempotentHint=True))
    async def blender_session_resume(request_id: str, mode: Mode, step_id: str | None = None) -> dict[str, Any]:
        """Reconnect to a live Blender or recover the latest durable copy. An explicit saved step forks a new Blender."""
        session = current_session_id()
        if not session:
            return _error("SESSION_REQUIRED", "Pass the original session_id.")
        return await asyncio.to_thread(lifecycle.request, session, request_id, mode, connect=True, resume=True, step=step_id)

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
    def blender_version_history(version_id: str | None = None, before: int | None = None, limit: int = 30) -> dict[str, Any]:
        """List this session's versions and operations newest first. Use next_before for pagination and step_id to fork a saved step."""
        session = current_session_id()
        if not session:
            return _error("SESSION_REQUIRED", "Pass the original session_id.")
        return continuity.history(session, version_id, before, limit)

    @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
    async def blender_launch_status(launch_id: str) -> dict[str, Any]:
        """Check a launch in this session, including current ownership and reachability."""
        session = current_session_id()
        if not session:
            return _error("SESSION_REQUIRED", "Reuse your session_id. Check blender_projects_list for handoff.")
        return await asyncio.to_thread(lifecycle.status, session, launch_id)

    @mcp.tool(annotations=ToolAnnotations(title="List Blender Sessions", readOnlyHint=True))
    def blender_sessions_list() -> dict[str, Any]:
        """List session names and ownership counts without revealing session bearer tokens."""
        return session_store.list_sessions()

    @mcp.tool(annotations=ToolAnnotations(title="Open Blender Session", destructiveHint=False, idempotentHint=False))
    def blender_session_open(name: str, make_default: bool = False) -> dict[str, Any]:
        """New work only. Keep your existing session for upgrades and notes. Check out released projects by ID."""
        return session_store.open_session(name, make_default=make_default)

    @mcp.tool(annotations=ToolAnnotations(title="Set Default Blender Session", destructiveHint=False, idempotentHint=True))
    def blender_session_set_default(session_id: str) -> dict[str, Any]:
        """Set the persistent default alias. Use only when you intentionally want calls using 'default' to share this session."""
        return session_store.set_default_session(session_id)

    @mcp.tool(annotations=ToolAnnotations(title="Blender Session Status", readOnlyHint=True))
    def blender_session_status(session_id: str = "default") -> dict[str, Any]:
        """Inspect a session, its active Blender instance and all instances it owns."""
        return session_store.session_status(session_id)

    @mcp.tool(annotations=ToolAnnotations(title="List Session Blender Instances", readOnlyHint=True))
    def blender_session_instances(session_id: str = "default") -> dict[str, Any]:
        """List all Blender instances owned by a session."""
        try:
            resolved = session_store.resolve_session_id(session_id)
            instances = session_store.list_owned_instances(resolved)
            active = session_store.get_active_instance(resolved)
            return {
                "ok": True,
                "session_id": resolved,
                "active_instance_id": active.get("instance_id") if active else None,
                "count": len(instances),
                "instances": instances,
            }
        except ValueError as exc:
            code = str(exc).split(":", 1)[0]
            return _error(code, str(exc), recoverable=False)

    @mcp.tool(annotations=ToolAnnotations(title="Close Blender Session", destructiveHint=True, idempotentHint=True))
    def blender_session_close(session_id: str) -> dict[str, Any]:
        """Close a session and release every owned Blender instance after its accepted tasks have finished."""
        try:
            resolved = session_store.resolve_session_id(session_id)
        except ValueError as exc:
            code = str(exc).split(":", 1)[0]
            return _error(code, str(exc), recoverable=False)
        from blmcp.agent_ops.tasking import has_active_jobs

        busy = _error(
            "SESSION_BUSY",
            "This session still has queued or running Blender tasks. Wait for them to finish before closing it.",
        )
        # Return while a running task holds the mutation lock. Recheck after
        # acquiring it to cover tasks accepted between the two checks.
        if has_active_jobs(session_id=resolved):
            return busy
        with MUTATION_LOCK:
            if has_active_jobs(session_id=resolved):
                return busy
            lifecycle.reconcile()
            result = session_store.close_session(resolved)
            if result.get("ok") is True:
                clear_session_runtime(resolved)
            return result

    @mcp.tool(annotations=ToolAnnotations(title="List Blender Instances", readOnlyHint=True))
    def blender_instances_list(ports: str | None = None) -> dict[str, Any]:
        """Discover Blender instances and report their owner, availability and selected state."""
        try:
            return list_instances(ports=ports)
        except (ValueError, OSError) as exc:
            return _error("DISCOVERY_FAILED", str(exc))

    @mcp.tool(annotations=ToolAnnotations(title="Active Blender Instance", readOnlyHint=True))
    def blender_instance_status() -> dict[str, Any]:
        """Report the Blender instance currently selected by this session."""
        try:
            instance = get_active_instance()
        except BlenderRoutingError as exc:
            return _error(exc.code, str(exc))
        except (ConnectionError, ValueError) as exc:
            return _error("BLENDER_INSTANCE_UNAVAILABLE", str(exc))
        return {"ok": bool(instance.get("reachable")), "active_instance": instance}

    @mcp.tool(annotations=ToolAnnotations(title="Acquire Blender Instance", destructiveHint=False, idempotentHint=False))
    def blender_instance_acquire(
        instance_id: str | None = None,
        ports: str | None = None,
    ) -> dict[str, Any]:
        """Acquire another free Blender, preferring the lowest port. A session may own multiple instances."""
        session_id = _required_session()
        if session_id is None:
            return _error("SESSION_REQUIRED", "Reuse your session_id. Check blender_projects_list for handoff.")
        try:
            instances = discover_instances(ports=ports)
            with MUTATION_LOCK:
                result = session_store.acquire_instance(session_id, instances, instance_id=instance_id)
                if result.get("ok") is not True:
                    return result
                selected_id = str(result["instance"]["instance_id"])
                try:
                    live = get_active_instance()
                except (ConnectionError, ValueError) as exc:
                    if not result.get("already_owned"):
                        session_store.release_instance(session_id, selected_id)
                    code = getattr(exc, "code", "BLENDER_INSTANCE_UNAVAILABLE")
                    return _error(code, str(exc))
                return {
                    **result,
                    "instance": live,
                    "allocation_policy": "lowest_available_port_first",
                    "owned_instance_count": len(session_store.list_owned_instances(session_id)),
                }
        except (ValueError, OSError) as exc:
            return _error("DISCOVERY_FAILED", str(exc))

    @mcp.tool(annotations=ToolAnnotations(title="Select Owned Blender Instance", destructiveHint=False, idempotentHint=True))
    def blender_instance_select(instance_id: str, ports: str | None = None) -> dict[str, Any]:
        """Switch only to a Blender instance already owned by this session."""
        session_id = _required_session()
        with MUTATION_LOCK:
            if session_id is None:
                if _strict_session_required():
                    return _error("SESSION_REQUIRED", "Reuse your session_id. Check blender_projects_list for handoff.")
                from blmcp.agent_ops.tasking import has_active_jobs
                if has_active_jobs():
                    return _error("TASKS_IN_PROGRESS", "Wait for queued/running Blender tasks before switching instances.")
                result = select_instance(instance_id, ports=ports)
                if result.get("ok") is True:
                    reset_runtime()
                return result
            try:
                expected = session_store.get_owned_instance(session_id, instance_id)
            except ValueError as exc:
                code = str(exc).split(":", 1)[0]
                return _error(code, str(exc), recoverable=False)
            if expected is None:
                return session_store.select_owned_instance(session_id, instance_id)
            try:
                live = verify_session_instance(expected)
            except BlenderRoutingError as exc:
                return _error(exc.code, str(exc))
            result = session_store.select_owned_instance(session_id, instance_id)
            if result.get("ok") is not True:
                return result
            return {"ok": True, "selected_instance": live}

    @mcp.tool(annotations=ToolAnnotations(title="Clear Active Blender Instance", destructiveHint=False, idempotentHint=True))
    def blender_instance_clear_selection() -> dict[str, Any]:
        """Clear this session's active target without releasing any instance it owns."""
        session_id = _required_session()
        with MUTATION_LOCK:
            if session_id is None:
                if _strict_session_required():
                    return _error("SESSION_REQUIRED", "Reuse your session_id. Check blender_projects_list for handoff.")
                from blmcp.agent_ops.tasking import has_active_jobs
                if has_active_jobs():
                    return _error("TASKS_IN_PROGRESS", "Wait for queued/running Blender tasks before clearing selection.")
                clear_instance_selection()
                reset_runtime()
                return {"ok": True, "selection_cleared": True}
            return session_store.clear_active_instance(session_id)

    @mcp.tool(annotations=ToolAnnotations(title="Release Blender Instance", destructiveHint=True, idempotentHint=True))
    def blender_instance_release(instance_id: str) -> dict[str, Any]:
        """Release one Blender instance owned by this session so another session can acquire it."""
        session_id = _required_session()
        if session_id is None:
            return _error("SESSION_REQUIRED", "Reuse your session_id. Check blender_projects_list for handoff.")
        from blmcp.agent_ops.tasking import has_active_jobs

        busy = _error(
            "TASKS_IN_PROGRESS",
            "This Blender instance still has queued or running tasks. Wait for them to finish before releasing it.",
        )
        if has_active_jobs(session_id=session_id, instance_id=instance_id):
            return busy
        with MUTATION_LOCK:
            if has_active_jobs(session_id=session_id, instance_id=instance_id):
                return busy
            return session_store.release_instance(session_id, instance_id)
