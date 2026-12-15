# SPDX-License-Identifier: GPL-3.0-or-later
"""Local Linux launch policy. No command, script, path or environment comes from MCP."""
from __future__ import annotations

import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Literal

from blmcp.tools_helpers.connection import _parse_ports, _probe_instance

Mode = Literal["gui", "background"]
HOST = "127.0.0.1"


class LaunchError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _executable() -> str | None:
    return shutil.which(os.environ.get("BLENDER_PATH", "blender"))


def _modes() -> list[str]:
    allowed = os.environ.get("BLMCP_LAUNCH_MODES", "").split(",")
    return [mode for mode in ("gui", "background") if mode in allowed and sys.platform == "linux"]


def _desktop_env() -> dict[str, str]:
    keys = {"DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY", "XDG_SESSION_TYPE"}
    if os.environ.get("BLMCP_LAUNCH_SYSTEMD_SCOPE") != "1":
        return {k: os.environ[k] for k in keys if os.environ.get(k)}
    # Lingering user services can predate the graphical login. Fetch only
    # display variables for the current user, never interpret shell syntax.
    try:
        result = subprocess.run(
            ["systemctl", "--user", "show-environment"], capture_output=True,
            text=True, check=True, timeout=3,
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    values = {}
    for line in result.stdout.splitlines():
        name, _, value = line.partition("=")
        if name in keys and value:
            values[name] = value
    return values


def _desktop() -> bool:
    env = _desktop_env()
    return bool(env.get("DISPLAY") or env.get("WAYLAND_DISPLAY"))


def installations() -> dict[str, Any]:
    """Inspect configuration and distribution layout without running Blender."""
    executable = _executable()
    entries = []
    if executable:
        directory = Path(executable).resolve().parent
        versions = [p.name for p in directory.glob("*.*") if re.fullmatch(r"\d+\.\d+", p.name)
                    and (p / "scripts").is_dir()]
        entries.append({
            "source": "BLENDER_PATH" if "BLENDER_PATH" in os.environ else "PATH",
            "version": versions[0] if len(versions) == 1 else None,
            "modes": ["gui", "background"] if sys.platform == "linux" else [],
        })
    return {"ok": True, "installations": entries, "enabled_modes": _modes(), "desktop_configured": _desktop()}


def policy(mode: Mode) -> tuple[str, list[int], int, int]:
    if mode not in _modes():
        raise LaunchError("LAUNCH_DISABLED", "Enable this mode locally in BLMCP_LAUNCH_MODES on Linux.")
    executable = _executable()
    if not executable:
        raise LaunchError("BLENDER_NOT_INSTALLED", "Set BLENDER_PATH to the local Blender executable.")
    if mode == "gui" and not _desktop():
        raise LaunchError("GUI_UNAVAILABLE", "Start the service in a logged-in desktop session.")
    try:
        ports = _parse_ports(os.environ.get("BLMCP_LAUNCH_PORTS"))
        limit = int(os.environ.get("BLMCP_LAUNCH_LIMIT", "6"))
        timeout = int(os.environ.get("BLMCP_LAUNCH_TIMEOUT", "30"))
        if not ports or not 1 <= limit <= 64 or not 1 <= timeout <= 300:
            raise ValueError
    except ValueError as exc:
        raise LaunchError("INVALID_LAUNCH_CONFIG", "Check the local launch ports, limit and timeout.") from exc
    return executable, ports, limit, timeout


def port_free(port: int) -> bool:
    with socket.socket() as sock:
        try:
            sock.bind((HOST, port))
        except OSError:
            return False
    return True


def process_key(pid: int) -> str | None:
    """Linux boot and process start ticks disambiguate recycled PIDs."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        if stat[0] in {"Z", "X"}:
            return None
        boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        return f"{boot}:{stat[19]}"
    except (OSError, IndexError):
        return None


def spawn(executable: str, mode: Mode, port: int, *, working: Path | None = None, cwd: str | None = None) -> subprocess.Popen[bytes]:
    # Only a verified private working copy can replace the empty factory scene.
    setup = (
        "import bpy; bpy.context.preferences.use_preferences_save=False"
        + ("; bpy.data.batch_remove(list(bpy.data.objects))" if working is None else "")
    )
    args = [executable, "--factory-startup", "--disable-autoexec", "--online-mode"]
    if mode == "background":
        args.extend(["--background", "--addons", "bl_ext.user_default.mcp"])
    if working is not None:
        args.append(str(working))
    args.extend(["--python-exit-code", "12"])
    if mode == "gui":
        # --addons alone omits the preferences entry needed by GUI register().
        setup += (
            "; bpy.context.preferences.view.show_splash=False"
            "; bpy.ops.preferences.addon_enable(module='bl_ext.user_default.mcp')"
            "; prefs=bpy.context.preferences.addons['bl_ext.user_default.mcp'].preferences"
            f"; prefs.host='{HOST}'; prefs.port={port}; bpy.ops.blmcp.server_start()"
        )
    args.extend(["--python-expr", setup])
    if mode == "background":
        args.extend(["--command", "blender_mcp", "--host", HOST, "--port", str(port)])
    if os.environ.get("BLMCP_LAUNCH_SYSTEMD_SCOPE") == "1":
        # A separate user scope survives tunnel unit restarts, retaining the exec PID.
        args = ["systemd-run", "--user", "--quiet", "--scope", *args]
    env = {key: os.environ[key] for key in (
        "HOME", "USER", "LOGNAME", "PATH", "LANG", "LC_ALL", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS", "XDG_CONFIG_HOME",
        "XDG_CACHE_HOME", "XDG_DATA_HOME", "BLENDER_USER_EXTENSIONS",
    ) if key in os.environ}
    if mode == "gui":
        env.update(_desktop_env())
        if not (env.get("DISPLAY") or env.get("WAYLAND_DISPLAY")):
            raise LaunchError("GUI_UNAVAILABLE", "No desktop is available for this user.")
    try:
        # Do not write recents, startup files or preferences in the user's profile.
        env["BLENDER_USER_CONFIG"] = tempfile.mkdtemp(prefix="blmcp-config-")
        proc = subprocess.Popen(
            args, env=env, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, start_new_session=True,
        )
    except OSError as exc:
        raise LaunchError("LAUNCH_FAILED", "Check Blender executable and user service configuration.") from exc
    # Reap on normal exit without terminating a Blender when its client disconnects.
    def reap() -> None:
        proc.wait()
        # Blender can write user data here. Only remove a still-empty directory.
        try:
            Path(env["BLENDER_USER_CONFIG"]).rmdir()
        except OSError:
            pass

    threading.Thread(target=reap, daemon=True).start()
    return proc


def ready(proc: subprocess.Popen[bytes], mode: Mode, port: int, timeout: int, *, working: Path | None = None) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise LaunchError("ADDON_NOT_READY", "Blender exited early. Check the installed MCP Add-on and display.")
        live = _probe_instance(HOST, port, timeout=0.5, allow_legacy=False)
        if live:
            if live.get("pid") != proc.pid:
                raise LaunchError("PORT_CONFLICT", "Another process answered. Inspect the reserved port locally.")
            if not live.get("session_capable") or not live.get("instance_id"):
                raise LaunchError("INSTANCE_CAPABILITY_REQUIRED", "Install a bound_execute capable Add-on locally.")
            valid_project = (live.get("is_saved") is False and live.get("object_count") == 0) if working is None else (
                live.get("is_saved") is True and live.get("blend_file_name") == working.name
            )
            if live.get("is_background") is not (mode == "background") or not valid_project:
                raise LaunchError("ADDON_NOT_READY", "Unexpected Blender mode or project. Inspect the new process.")
            return live
        time.sleep(0.15)
    raise LaunchError("LAUNCH_TIMEOUT", "Inspect the process and Add-on before issuing a new launch request.")
