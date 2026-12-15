# SPDX-FileCopyrightText: 2026 Blender Authors
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Local Blender Add-on discovery and socket client.

A session has one active Blender target at a time. Multiple sessions can
work on independent local instances.
Queued work can bind to an instance with use_instance so a later selection
change cannot redirect an already submitted job.
"""

from __future__ import annotations

__all__ = (
    "clear_instance_selection",
    "discover_instances",
    "get_active_instance",
    "get_connection_params",
    "list_instances",
    "select_instance",
    "send_code",
    "use_instance",
)

from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from contextvars import ContextVar
import ipaddress
import json
import os
import socket
import threading
import uuid
from typing import Any, Iterator

from blmcp import session_store
from blmcp.session_context import (
    current_session_id,
    set_current_instance_id,
    reset_current_instance_id,
)

_DEFAULT_HOST = "localhost"
_DEFAULT_PORT = 9876
_DEFAULT_DISCOVERY_PORTS = "9876-9890"
_TIMEOUT = 300.0
_DISCOVERY_TIMEOUT = 2.5
# The GUI processes Ping on the main thread. Drawing the first frame and
# shader compilation can take longer than a discovery scan on a busy desktop.
_OWNED_PING_TIMEOUT = 12.0
_RECV_BUFFER_SIZE = 65536
_MAX_RESPONSE_BYTES = 1024 * 1024
_MAX_TOOL_RESPONSE_BYTES = 64 * 1024 * 1024
_MAX_DISCOVERY_PORTS = 64

class BlenderRoutingError(ConnectionError):
    """A request was rejected before Blender could execute its code."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__("{}: {}".format(code, message))


class BlenderTransportError(ConnectionError):
    """A transport failure, including whether Blender may have received the request."""

    def __init__(self, message: str, *, execution_may_have_started: bool) -> None:
        self.execution_may_have_started = execution_may_have_started
        self.code = "UNKNOWN_OUTCOME" if execution_may_have_started else "BLENDER_INSTANCE_UNAVAILABLE"
        super().__init__("{}: {}".format(self.code, message))


_SELECTION_LOCK = threading.RLock()
_ACTIVE_INSTANCE: dict[str, Any] | None = None
_INSTANCE_CONTEXT: ContextVar[dict[str, Any] | None] = ContextVar(
    "blmcp_instance_context", default=None,
)


def _host() -> str:
    return os.environ.get("BLENDER_MCP_HOST", _DEFAULT_HOST)


def _parse_ports(specification: str | None = None) -> list[int]:
    """Parse a bounded comma-separated list/range such as 9876-9890,9980."""
    spec = specification or os.environ.get(
        "BLENDER_MCP_DISCOVERY_PORTS", _DEFAULT_DISCOVERY_PORTS,
    )
    ports: set[int] = set()
    for item in spec.split(","):
        item = item.strip()
        if not item:
            continue
        if "-" in item:
            start_text, end_text = item.split("-", 1)
            start, end = int(start_text.strip()), int(end_text.strip())
            if end < start:
                raise ValueError("Invalid Blender discovery range {!r}.".format(item))
            if end - start + 1 > _MAX_DISCOVERY_PORTS:
                raise ValueError("A discovery range may contain at most {} ports.".format(_MAX_DISCOVERY_PORTS))
            ports.update(range(start, end + 1))
        else:
            ports.add(int(item))
        if len(ports) > _MAX_DISCOVERY_PORTS:
            raise ValueError("Blender discovery is limited to {} candidate ports.".format(_MAX_DISCOVERY_PORTS))
    if any(port < 1024 or port > 65535 for port in ports):
        raise ValueError("Blender discovery ports must be between 1024 and 65535.")
    return sorted(ports)


def _validate_local_host(host: str) -> None:
    """Prevent an accidental network-wide scan; discovery is loopback-only."""
    try:
        address = ipaddress.ip_address(socket.gethostbyname(host))
    except (OSError, ValueError) as ex:
        raise ValueError("Cannot resolve Blender discovery host {!r}.".format(host)) from ex
    if not address.is_loopback:
        raise ValueError("Automatic Blender discovery is restricted to localhost/loopback.")


def _exchange(
    host: str,
    port: int,
    payload: dict[str, Any],
    timeout: float,
    max_response_bytes: int = _MAX_TOOL_RESPONSE_BYTES,
) -> dict[str, Any]:
    request = json.dumps(payload, separators=(",", ":"), ensure_ascii=False) + "\0"
    try:
        sock = socket.create_connection((host, port), timeout=timeout)
    except (OSError, TimeoutError) as ex:
        raise BlenderTransportError(
            "Cannot connect to Blender Add-on at {}:{}.".format(host, port),
            execution_may_have_started=False,
        ) from ex

    with sock:
        sock.settimeout(timeout)
        try:
            sock.sendall(request.encode("utf-8"))
        except (OSError, TimeoutError) as ex:
            raise BlenderTransportError(
                "Connection failed while sending a request to {}:{}.".format(host, port),
                execution_may_have_started=True,
            ) from ex

        buffer = bytearray()
        try:
            while b"\0" not in buffer:
                chunk = sock.recv(_RECV_BUFFER_SIZE)
                if not chunk:
                    break
                buffer.extend(chunk)
                if len(buffer) > max_response_bytes:
                    raise BlenderTransportError(
                        "Blender Add-on response exceeded the configured size limit.",
                        execution_may_have_started=True,
                    )
        except (OSError, TimeoutError) as ex:
            raise BlenderTransportError(
                "Connection was lost while waiting for Blender Add-on at {}:{}.".format(host, port),
                execution_may_have_started=True,
            ) from ex

    if not buffer:
        raise BlenderTransportError(
            "Blender Add-on closed the connection without a response at {}:{}.".format(host, port),
            execution_may_have_started=True,
        )
    line, _separator, _rest = buffer.partition(b"\0")
    try:
        response = json.loads(line.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as ex:
        raise BlenderTransportError(
            "Blender Add-on returned an invalid response at {}:{}.".format(host, port),
            execution_may_have_started=True,
        ) from ex
    if not isinstance(response, dict):
        raise BlenderTransportError(
            "Blender Add-on returned an invalid response envelope.",
            execution_may_have_started=True,
        )
    return response


def _legacy_probe_code(nonce: str) -> str:
    """Read-only identity probe for older upstream Add-ons without the ping message."""
    return (
        "import bpy, os\n"
        "result = {"
        "'protocol': 'super-blender-mcp-addon', "
        f"'probe_nonce': {nonce!r}, "
        "'instance_id': 'legacy:' + str(os.getpid()), "
        "'pid': os.getpid(), "
        "'blender_version': bpy.app.version_string, "
        "'blend_file_name': os.path.basename(bpy.data.filepath) if bpy.data.filepath else None, "
        "'is_saved': bool(bpy.data.filepath), "
        "'scene_name': bpy.context.scene.name if bpy.context.scene else None, "
        "'object_count': len(bpy.data.objects), "
        "'is_background': bool(bpy.app.background)"
        "}\n"
    )


def _probe_instance(host: str, port: int, timeout: float = _DISCOVERY_TIMEOUT, *, allow_legacy: bool = True) -> dict[str, Any] | None:
    """Identify an Add-on without executing client-supplied code when Ping is supported."""
    try:
        response = _exchange(host, port, {"type": "ping"}, timeout, _MAX_RESPONSE_BYTES)
    except ConnectionError:
        return None

    metadata = response.get("result")
    if (
        response.get("status") == "ok"
        and isinstance(metadata, dict)
        and metadata.get("protocol") == "super-blender-mcp-addon"
        and isinstance(metadata.get("instance_id"), str)
    ):
        capabilities = metadata.get("capabilities", [])
        return {
            **metadata,
            "host": host,
            "port": port,
            "reachable": True,
            "legacy_probe": False,
            "session_capable": isinstance(capabilities, list) and "bound_execute" in capabilities,
        }

    if not allow_legacy:
        return None
    message = str(response.get("message", ""))
    if response.get("status") != "error" or message != "Unknown request type: 'ping'":
        return None

    nonce = uuid.uuid4().hex
    try:
        response = _exchange(host, port, {
            "type": "execute",
            "code": _legacy_probe_code(nonce),
            "strict_json": True,
        }, timeout, _MAX_RESPONSE_BYTES)
    except ConnectionError:
        return None
    metadata = response.get("result")
    if (
        response.get("status") != "ok"
        or not isinstance(metadata, dict)
        or metadata.get("protocol") != "super-blender-mcp-addon"
        or metadata.get("probe_nonce") != nonce
    ):
        return None
    metadata = dict(metadata)
    metadata.pop("probe_nonce", None)
    return {
        **metadata,
        "host": host,
        "port": port,
        "reachable": True,
        "legacy_probe": True,
        "session_capable": False,
    }


def discover_instances(
    host: str | None = None,
    ports: str | None = None,
) -> list[dict[str, Any]]:
    """Discover all responding Blender Add-ons on an explicitly bounded loopback port set."""
    target_host = host or _host()
    _validate_local_host(target_host)
    candidates = _parse_ports(ports)
    configured = os.environ.get("BLENDER_MCP_PORT", "")
    if configured.isdigit():
        configured_port = int(configured)
        if 1024 <= configured_port <= 65535 and configured_port not in candidates:
            candidates.append(configured_port)
    if not candidates:
        return []
    found: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=min(16, len(candidates))) as executor:
        futures = {
            executor.submit(_probe_instance, target_host, port): port
            for port in sorted(set(candidates))
        }
        for future in as_completed(futures):
            instance = future.result()
            if instance is not None:
                found.append(instance)
    found.sort(key=lambda item: (int(item.get("port", 0)), str(item.get("instance_id", ""))))
    return found


def _configured_target() -> tuple[str, int] | None:
    raw_port = os.environ.get("BLENDER_MCP_PORT")
    if raw_port and raw_port.isdigit():
        port = int(raw_port)
        if 1024 <= port <= 65535:
            return _host(), port
        raise ValueError("BLENDER_MCP_PORT must be between 1024 and 65535.")
    return None


def _auto_discovery_requested() -> bool:
    raw_port = os.environ.get("BLENDER_MCP_PORT", "").strip().lower()
    enabled = os.environ.get("BLENDER_MCP_AUTODISCOVER", "").strip().lower()
    return raw_port == "auto" or enabled in {"1", "true", "yes", "on"}


def _session_required() -> bool:
    value = os.environ.get("BLMCP_REQUIRE_SESSION", "").strip().lower()
    return value in {"1", "true", "yes", "on"}


def verify_session_instance(expected: dict[str, Any]) -> dict[str, Any]:
    """Ping an owned endpoint and verify it still hosts the exact Add-on identity."""
    host = str(expected.get("host") or "")
    port = int(expected.get("port") or 0)
    live = _probe_instance(host, port, timeout=_OWNED_PING_TIMEOUT, allow_legacy=False)
    if live is None:
        raise BlenderRoutingError(
            "BLENDER_INSTANCE_UNAVAILABLE",
            "The owned Blender instance at {}:{} is not reachable.".format(host, port),
        )
    if live.get("instance_id") != expected.get("instance_id"):
        raise BlenderRoutingError(
            "INSTANCE_ID_MISMATCH",
            "The process at {}:{} is not the Blender instance owned by this session. "
            "Inspect the old session and explicitly release/reacquire the endpoint.".format(host, port),
        )
    if not live.get("session_capable"):
        raise BlenderRoutingError(
            "INSTANCE_CAPABILITY_REQUIRED",
            "This Blender Add-on does not support identity-bound execution. Update and restart the Add-on.",
        )
    return live


def get_active_instance() -> dict[str, Any]:
    """Resolve the active target from the current Session, or legacy process selection."""
    session_id = current_session_id()
    contextual = _INSTANCE_CONTEXT.get()

    if session_id is not None:
        try:
            if contextual is not None:
                expected = dict(contextual)
                if not session_store.owns_instance(session_id, str(expected.get("instance_id", ""))):
                    raise BlenderRoutingError(
                        "INSTANCE_NOT_OWNED",
                        "The queued request no longer owns its captured Blender instance.",
                    )
            else:
                expected = session_store.get_active_instance(session_id)
                if expected is None:
                    raise BlenderRoutingError(
                        "NO_ACTIVE_INSTANCE",
                        "Acquire or select a Blender instance for this session before scene operations.",
                    )
        except ValueError as exc:
            code = str(exc).split(":", 1)[0]
            raise BlenderRoutingError(code, str(exc)) from exc

        live = verify_session_instance(expected)
        set_current_instance_id(str(live["instance_id"]))
        session_store.touch_session(session_id)
        return live

    if contextual is not None:
        return dict(contextual)
    if _session_required():
        raise BlenderRoutingError(
            "SESSION_REQUIRED",
            "Pass your active session_id. Check blender_projects_list for handoff.",
        )

    with _SELECTION_LOCK:
        if _ACTIVE_INSTANCE is not None:
            return dict(_ACTIVE_INSTANCE)

    configured = _configured_target()
    if configured is not None:
        host, port = configured
        instance = _probe_instance(host, port)
        if instance is not None:
            return instance
        return {
            "instance_id": "configured:{}:{}".format(host, port),
            "host": host,
            "port": port,
            "reachable": False,
            "legacy_probe": False,
            "session_capable": False,
        }

    if _auto_discovery_requested():
        instances = discover_instances()
        if len(instances) == 1:
            set_active_instance(instances[0])
            return dict(instances[0])
        if not instances:
            raise BlenderRoutingError(
                "BLENDER_INSTANCE_UNAVAILABLE",
                "No Blender Add-on found. Start Blender and enable its MCP Add-on, "
                "or configure BLENDER_MCP_DISCOVERY_PORTS.",
            )
        raise BlenderRoutingError(
            "BLENDER_INSTANCE_AMBIGUOUS",
            "Multiple Blender instances found. Call blender_instances_list and select the intended instance. Found: {}".format(
                ", ".join("{}:{} ({})".format(item["host"], item["port"], item.get("blend_file_name") or "unsaved")
                          for item in instances)
            ),
        )

    host, port = _host(), _DEFAULT_PORT
    instance = _probe_instance(host, port)
    if instance is not None:
        return instance
    return {
        "instance_id": "default:{}:{}".format(host, port),
        "host": host,
        "port": port,
        "reachable": False,
        "legacy_probe": False,
        "session_capable": False,
    }


def get_connection_params() -> tuple[str, int]:
    """Resolve the connection for the current Session or legacy process selection."""
    if current_session_id() is not None:
        instance = get_active_instance()
        return str(instance["host"]), int(instance["port"])
    contextual = _INSTANCE_CONTEXT.get()
    if contextual is not None:
        return str(contextual["host"]), int(contextual["port"])
    if _session_required():
        raise BlenderRoutingError(
            "SESSION_REQUIRED",
            "Pass a valid session_id with this Blender operation.",
        )
    with _SELECTION_LOCK:
        if _ACTIVE_INSTANCE is not None:
            return str(_ACTIVE_INSTANCE["host"]), int(_ACTIVE_INSTANCE["port"])
    configured = _configured_target()
    if configured is not None:
        return configured
    if _auto_discovery_requested():
        instance = get_active_instance()
        if not instance.get("reachable"):
            raise BlenderRoutingError("BLENDER_INSTANCE_UNAVAILABLE", "The selected Blender instance is not reachable.")
        return str(instance["host"]), int(instance["port"])
    return _host(), _DEFAULT_PORT


def list_instances(host: str | None = None, ports: str | None = None) -> dict[str, Any]:
    """List discovered Blender processes and report exclusive session ownership."""
    instances = discover_instances(host=host, ports=ports)
    owners = session_store.instance_owners()
    reserved = session_store.reserved_ports()
    session_id = current_session_id()
    active_id = None
    if session_id is not None:
        try:
            active = session_store.get_active_instance(session_id)
            active_id = active.get("instance_id") if active else None
        except ValueError:
            active_id = None

    with _SELECTION_LOCK:
        legacy_active = dict(_ACTIVE_INSTANCE) if _ACTIVE_INSTANCE is not None else None
    if legacy_active is None:
        configured = _configured_target()
        if configured is not None:
            legacy_active = {"host": configured[0], "port": configured[1]}

    for instance in instances:
        owner = owners.get(str(instance.get("instance_id")))
        if owner is None:
            owner = next(
                (entry for entry in owners.values()
                 if int(entry.get("port", -1)) == int(instance.get("port", -2))),
                None,
            )
        owned_by_current = bool(
            owner and session_id and owner.get("session_id") == session_id
        )
        instance["owner_session_name"] = owner.get("session_name") if owner else None
        instance["owner_session_hint"] = owner.get("session_hint") if owner else None
        instance["available"] = owner is None and instance["port"] not in reserved
        instance["owned_by_current_session"] = owned_by_current
        if session_id is not None:
            instance["selected"] = bool(
                owned_by_current and instance.get("instance_id") == active_id
            )
        else:
            instance["selected"] = bool(
                legacy_active
                and instance.get("host") == legacy_active.get("host")
                and int(instance.get("port", -1)) == int(legacy_active.get("port", -2))
            )
    return {
        "ok": True,
        "count": len(instances),
        "instances": instances,
        "selected_instance_id": next(
            (item["instance_id"] for item in instances if item["selected"]), None,
        ),
        "discovery_ports": os.environ.get("BLENDER_MCP_DISCOVERY_PORTS", _DEFAULT_DISCOVERY_PORTS),
        "session_hint": session_id[:8] if session_id else None,
    }


def set_active_instance(instance: dict[str, Any]) -> None:
    """Set the process-wide default target after the caller has validated it."""
    global _ACTIVE_INSTANCE
    if not instance.get("reachable") or not isinstance(instance.get("host"), str) or not isinstance(instance.get("port"), int):
        raise ValueError("Only a reachable, discovered Blender instance can be selected.")
    with _SELECTION_LOCK:
        _ACTIVE_INSTANCE = dict(instance)


def select_instance(instance_id: str, ports: str | None = None) -> dict[str, Any]:
    """Refresh discovery and select one exact running Blender process."""
    if not instance_id:
        return {"ok": False, "error": {"code": "INVALID_ARGUMENT", "message": "instance_id is required."}}
    instances = discover_instances(ports=ports)
    match = next((item for item in instances if item.get("instance_id") == instance_id), None)
    if match is None:
        return {
            "ok": False,
            "error": {
                "code": "INSTANCE_NOT_FOUND",
                "message": "The requested Blender instance is no longer discoverable. Refresh the instance list.",
            },
        }
    set_active_instance(match)
    return {"ok": True, "selected_instance": match}


def clear_instance_selection() -> dict[str, Any]:
    """Clear the process selection and return to configured/default resolution."""
    global _ACTIVE_INSTANCE
    with _SELECTION_LOCK:
        _ACTIVE_INSTANCE = None
    return {"ok": True, "selection_cleared": True}


@contextmanager
def use_instance(instance: dict[str, Any]) -> Iterator[None]:
    """Bind a captured Blender target to a worker task without global selection."""
    if not instance.get("reachable"):
        raise BlenderRoutingError("BLENDER_INSTANCE_UNAVAILABLE", "The task's captured Blender instance is not reachable.")
    session_id = current_session_id()
    if session_id is not None:
        try:
            if not session_store.owns_instance(session_id, str(instance.get("instance_id", ""))):
                raise BlenderRoutingError(
                    "INSTANCE_NOT_OWNED",
                    "The current session does not own the Blender instance captured by this task.",
                )
        except ValueError as exc:
            code = str(exc).split(":", 1)[0]
            raise BlenderRoutingError(code, str(exc)) from exc
    token = _INSTANCE_CONTEXT.set(dict(instance))
    instance_token = set_current_instance_id(str(instance.get("instance_id")) if instance.get("instance_id") else None)
    try:
        yield
    finally:
        reset_current_instance_id(instance_token)
        _INSTANCE_CONTEXT.reset(token)


def send_code(code: str, strict_json: bool) -> dict[str, object]:
    """Send code to the active Blender, using an identity-bound request for Sessions."""
    session_id = current_session_id()
    if session_id is not None:
        instance = get_active_instance()
        response = _exchange(
            str(instance["host"]),
            int(instance["port"]),
            {
                "type": "execute_bound",
                "expected_instance_id": str(instance["instance_id"]),
                "code": code,
                "strict_json": strict_json,
            },
            _TIMEOUT,
        )
        if response.get("status") == "error" and response.get("error_code") == "INSTANCE_ID_MISMATCH":
            raise BlenderRoutingError(
                "INSTANCE_ID_MISMATCH",
                str(response.get("message", "The Blender Add-on rejected a mismatched instance identity.")),
            )
        return response

    if _session_required():
        raise BlenderRoutingError(
            "SESSION_REQUIRED",
            "Pass a valid session_id with this Blender operation.",
        )
    with _SELECTION_LOCK:
        host, port = get_connection_params()
        return _exchange(
            host,
            port,
            {"type": "execute", "code": code, "strict_json": strict_json},
            _TIMEOUT,
        )
