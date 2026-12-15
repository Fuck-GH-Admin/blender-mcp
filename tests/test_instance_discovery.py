# SPDX-License-Identifier: GPL-3.0-or-later
"""Focused local-instance discovery and selection regression tests."""

from __future__ import annotations

import os
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from blmcp.tools_helpers import connection



_MODULE_DIRECTORY = None
_MODULE_DATABASE_PATCH = None


def setup_module(module) -> None:
    global _MODULE_DIRECTORY, _MODULE_DATABASE_PATCH
    _MODULE_DIRECTORY = TemporaryDirectory()
    _MODULE_DATABASE_PATCH = patch.dict(
        os.environ,
        {"BLMCP_JOBS_DB": os.path.join(_MODULE_DIRECTORY.name, "jobs.sqlite3")},
    )
    _MODULE_DATABASE_PATCH.start()


def teardown_module(module) -> None:
    if _MODULE_DATABASE_PATCH is not None:
        _MODULE_DATABASE_PATCH.stop()
    if _MODULE_DIRECTORY is not None:
        _MODULE_DIRECTORY.cleanup()


class TestPortParsing(unittest.TestCase):
    def test_parses_default_and_custom_port_ranges(self) -> None:
        self.assertEqual(connection._parse_ports("9876-9878,9880"), [9876, 9877, 9878, 9880])

    def test_rejects_unbounded_or_invalid_ranges(self) -> None:
        with self.assertRaises(ValueError):
            connection._parse_ports("1-65535")
        with self.assertRaises(ValueError):
            connection._parse_ports("99999")


class TestInstanceSelection(unittest.TestCase):
    def tearDown(self) -> None:
        connection.clear_instance_selection()

    def test_auto_mode_selects_the_only_discovered_instance(self) -> None:
        instance = {
            "instance_id": "blender-a", "host": "127.0.0.1", "port": 9880,
            "reachable": True, "legacy_probe": False,
        }
        with patch.dict(os.environ, {"BLENDER_MCP_AUTODISCOVER": "1"}, clear=True):
            with patch("blmcp.tools_helpers.connection.discover_instances", return_value=[instance]):
                self.assertEqual(connection.get_connection_params(), ("127.0.0.1", 9880))

    def test_auto_mode_refuses_to_guess_between_multiple_instances(self) -> None:
        instances = [
            {"instance_id": "blender-a", "host": "127.0.0.1", "port": 9876, "reachable": True},
            {"instance_id": "blender-b", "host": "127.0.0.1", "port": 9880, "reachable": True},
        ]
        with patch.dict(os.environ, {"BLENDER_MCP_AUTODISCOVER": "1"}, clear=True):
            with patch("blmcp.tools_helpers.connection.discover_instances", return_value=instances):
                with self.assertRaisesRegex(ConnectionError, "Multiple Blender instances"):
                    connection.get_connection_params()

    def test_explicit_selection_overrides_configured_port(self) -> None:
        instance = {
            "instance_id": "blender-b", "host": "127.0.0.1", "port": 9880,
            "reachable": True, "legacy_probe": False,
        }
        with patch.dict(os.environ, {"BLENDER_MCP_PORT": "9876"}, clear=True):
            with patch("blmcp.tools_helpers.connection.discover_instances", return_value=[instance]):
                selected = connection.select_instance("blender-b")
            self.assertTrue(selected["ok"])
            self.assertEqual(connection.get_connection_params(), ("127.0.0.1", 9880))


    def test_custom_port_range_is_used_for_instance_selection(self) -> None:
        instance = {
            "instance_id": "blender-custom",
            "host": "127.0.0.1",
            "port": 9999,
            "reachable": True,
            "legacy_probe": False,
        }
        with patch("blmcp.tools_helpers.connection.discover_instances", return_value=[instance]) as discover:
            result = connection.select_instance("blender-custom", ports="9999")
        self.assertTrue(result["ok"])
        discover.assert_called_once_with(ports="9999")

    def test_task_context_remains_bound_when_global_selection_changes(self) -> None:
        first = {"instance_id": "a", "host": "127.0.0.1", "port": 9876, "reachable": True}
        second = {"instance_id": "b", "host": "127.0.0.1", "port": 9880, "reachable": True}
        with patch.dict(os.environ, {}, clear=True):
            connection.set_active_instance(first)
            with connection.use_instance(second):
                self.assertEqual(connection.get_connection_params(), ("127.0.0.1", 9880))
            self.assertEqual(connection.get_connection_params(), ("127.0.0.1", 9876))

    def test_discovery_rejects_non_loopback_hosts(self) -> None:
        with self.assertRaisesRegex(ValueError, "loopback"):
            connection.discover_instances(host="192.0.2.1", ports="9876")




class TestHistoryInstanceScope(unittest.TestCase):
    def test_same_history_branch_name_is_isolated_per_blender_process(self) -> None:
        from blmcp.agent_ops.history import _branch_display, _branch_key

        first = _branch_key("blender-a", "main")
        second = _branch_key("blender-b", "main")
        self.assertNotEqual(first, second)
        self.assertEqual(_branch_display(first), ("blender-a", "main"))
        self.assertEqual(_branch_display("main"), ("legacy", "main"))
        with self.assertRaises(ValueError):
            _branch_key("blender-a", "bad::branch")


class TestTaskInstanceBinding(unittest.TestCase):
    def test_queued_job_keeps_the_instance_captured_at_submission(self) -> None:
        from blmcp.agent_ops import tasking

        target = {
            "instance_id": "blender-task-target",
            "host": "127.0.0.1",
            "port": 9880,
            "reachable": True,
        }
        observed = []
        with TemporaryDirectory() as directory:
            with patch.dict(os.environ, {"BLMCP_JOBS_DB": os.path.join(directory, "jobs.sqlite3")}):
                tasking._initialize()

                def operation() -> dict:
                    observed.append(connection.get_connection_params())
                    return {"ok": True}

                with patch.object(tasking, "get_active_instance", return_value=target):
                    with patch.object(tasking._registry, "get_operation", return_value=operation):
                        submitted = tasking._submit("object_create", {}, None)
                        self.assertTrue(submitted["ok"])
                        future = tasking._FUTURES.pop(submitted["job_id"])
                        future.result(timeout=5)
                self.assertEqual(observed, [("127.0.0.1", 9880)])
                self.assertEqual(tasking._status(submitted["job_id"])["instance"]["instance_id"], "blender-task-target")


class TestAddonHandshake(unittest.TestCase):

    def test_instance_tools_are_registered_in_core_profile(self) -> None:
        import asyncio

        from blmcp import create_server

        names = {tool.name for tool in asyncio.run(create_server("core").list_tools())}
        self.assertTrue({
            "blender_instances_list", "blender_instance_status",
            "blender_instance_select", "blender_instance_clear_selection",
        } <= names)

    def test_addon_ping_protocol_source_compiles(self) -> None:
        from pathlib import Path

        addon_file = Path(__file__).resolve().parents[1] / "addon" / "blender_mcp_addon" / "mcp_to_blender_server.py"
        compile(addon_file.read_text(encoding="utf-8"), str(addon_file), "exec")

    def test_uses_non_executing_ping_for_new_addon(self) -> None:
        metadata = {
            "protocol": "super-blender-mcp-addon",
            "capabilities": ["bound_execute"],
            "instance_id": "unique-process-id",
            "blender_version": "5.3.0",
        }
        with patch("blmcp.tools_helpers.connection._exchange", return_value={"status": "ok", "result": metadata}) as exchange:
            result = connection._probe_instance("127.0.0.1", 9880)
        self.assertEqual(result["instance_id"], "unique-process-id")
        self.assertFalse(result["legacy_probe"])
        self.assertTrue(result["session_capable"])
        self.assertEqual(exchange.call_args.args[2], {"type": "ping"})

    def test_legacy_addon_uses_only_the_fixed_read_only_probe(self) -> None:
        def fake_exchange(_host, _port, payload, _timeout, _max_response_bytes):
            if payload.get("type") == "ping":
                return {"status": "error", "message": "Unknown request type: 'ping'"}
            code = payload["code"]
            compile(code, "legacy_probe", "exec")
            self.assertIn("'probe_nonce': 'fixed-nonce'", code)
            self.assertIn("bpy.data.filepath", code)
            self.assertIn("os.getpid()", code)
            self.assertNotIn("bpy.ops", code)
            return {
                "status": "ok",
                "result": {
                    "protocol": "super-blender-mcp-addon",
                    "probe_nonce": "fixed-nonce",
                    "instance_id": "legacy:123",
                    "pid": 123,
                },
            }

        with patch("blmcp.tools_helpers.connection.uuid.uuid4", return_value=SimpleNamespace(hex="fixed-nonce")):
            with patch("blmcp.tools_helpers.connection._exchange", side_effect=fake_exchange):
                result = connection._probe_instance("127.0.0.1", 9880)
        self.assertEqual(result["instance_id"], "legacy:123")
        self.assertTrue(result["legacy_probe"])


if __name__ == "__main__":
    unittest.main()
