# SPDX-License-Identifier: GPL-3.0-or-later
"""Focused offline regression tests for the December 2026 local validation pass."""

from __future__ import annotations

import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from blmcp.agent_ops._bridge import load_toolcode
from blmcp.agent_ops.object_manage_toolcode import _ORIGIN_TYPES
from blmcp.state.runtime import AgentRuntime, request_fingerprint


def setUpModule() -> None:
    directory = TemporaryDirectory()
    unittest.addModuleCleanup(directory.cleanup)
    jobs_db = patch.dict(os.environ, {"BLMCP_JOBS_DB": str(Path(directory.name) / "jobs.sqlite3")})
    jobs_db.start()
    unittest.addModuleCleanup(jobs_db.stop)


class TestRequestIdempotencyFingerprint(unittest.TestCase):
    def test_same_request_and_fingerprint_replays_cached_result(self) -> None:
        runtime = AgentRuntime()
        fingerprint = request_fingerprint("object_create", {"name": "Cube"})
        committed = runtime.commit({"ok": True}, "request-1", fingerprint)
        replay = runtime.completed_request("request-1", fingerprint)
        self.assertEqual(replay["action_id"], committed["action_id"])
        self.assertEqual(replay["status"], "already_completed")

    def test_same_request_id_with_different_fingerprint_is_rejected(self) -> None:
        runtime = AgentRuntime()
        first = request_fingerprint("object_create", {"name": "Cube"})
        second = request_fingerprint("object_delete", {"object": "Cube"})
        runtime.commit({"ok": True}, "request-1", first)
        conflict = runtime.completed_request("request-1", second)
        self.assertFalse(conflict["ok"])
        self.assertEqual(conflict["error"]["code"], "IDEMPOTENCY_KEY_CONFLICT")

    def test_fingerprint_is_order_independent_for_json_object_keys(self) -> None:
        left = request_fingerprint("object_transform", {"object": "Cube", "location": [1, 2, 3]})
        right = request_fingerprint("object_transform", {"location": [1, 2, 3], "object": "Cube"})
        self.assertEqual(left, right)


class TestUnknownSceneBaseline(unittest.TestCase):
    def test_partial_mutation_does_not_turn_unknown_baseline_into_empty_scene(self) -> None:
        runtime = AgentRuntime()
        runtime.commit({"ok": True, "delta": {"created": [{"name": "Sphere"}]}}, None)
        self.assertIsNone(runtime._known_objects)
        first_refresh = runtime.refresh_known_objects(frozenset({"Cube", "Camera", "Sphere"}))
        self.assertEqual(first_refresh["created"], [])
        self.assertEqual(first_refresh["deleted"], [])

    def test_known_baseline_tracks_structured_create_and_delete(self) -> None:
        runtime = AgentRuntime()
        runtime.refresh_known_objects(frozenset({"Cube"}))
        runtime.commit({"ok": True, "delta": {"created": [{"name": "Sphere"}]}}, None)
        self.assertEqual(runtime._known_objects, frozenset({"Cube", "Sphere"}))
        runtime.commit({"ok": True, "delta": {"deleted": [{"name": "Cube"}]}}, None)
        self.assertEqual(runtime._known_objects, frozenset({"Sphere"}))


class TestOriginMapping(unittest.TestCase):
    def test_geometry_center_uses_valid_operator_enum_and_bounds_center(self) -> None:
        self.assertEqual(_ORIGIN_TYPES["GEOMETRY_CENTER"], ("ORIGIN_GEOMETRY", "BOUNDS"))
        self.assertNotIn("ORIGIN_GEOMETRY_CENTER", str(_ORIGIN_TYPES))

    def test_generated_object_manage_toolcode_compiles(self) -> None:
        import blmcp.agent_ops.object_manage as object_manage

        source = load_toolcode(object_manage.__file__)
        compile(source, "object_manage_toolcode", "exec")



class TestSceneObservationExpansion(unittest.TestCase):
    def test_inspect_object_toolcode_compiles(self) -> None:
        import blmcp.agent_ops.observation as observation

        source = load_toolcode(observation.__file__)
        compile(source, "observation_toolcode", "exec")

    def test_inspect_object_is_registered_in_core_profile(self) -> None:
        import asyncio

        from blmcp import create_server

        names = {tool.name for tool in asyncio.run(create_server("core").list_tools())}
        self.assertIn("inspect_object", names)
        self.assertIn("scene_summary", names)
        self.assertIn("search_objects", names)



class TestRenderPreviewOutput(unittest.TestCase):
    def test_render_toolcode_compiles_and_forces_png(self) -> None:
        import blmcp.agent_ops.render as render

        source = load_toolcode(render.__file__)
        compile(source, "render_toolcode", "exec")
        self.assertIn('render.image_settings.file_format = "PNG"', source)
        self.assertIn("render.image_settings.file_format,", source)



class TestTaskLifecycleAndProjectFiles(unittest.TestCase):
    def test_tasking_module_compiles(self) -> None:
        import blmcp.agent_ops.tasking as tasking

        compile(Path(tasking.__file__).read_text(encoding="utf-8"), "tasking", "exec")

    def test_project_file_toolcode_returns_a_dictionary(self) -> None:
        import blmcp.agent_ops.project_files as project_files
        from blmcp.agent_ops.project_files_toolcode import InfoParams
        from blmcp.tools_helpers import toolcode_format_call

        source = toolcode_format_call(project_files._TOOL_CALL, InfoParams())
        blender = SimpleNamespace(
            data=SimpleNamespace(filepath="", is_dirty=True, objects=[object()]),
            app=SimpleNamespace(version_string="5.3.0"),
            context=SimpleNamespace(scene=SimpleNamespace(name="Scene")),
        )
        namespace = {}
        with patch.dict(sys.modules, {"bpy": blender}):
            exec(compile(source, "project_files_toolcode", "exec"), namespace)
        self.assertEqual(namespace["result"], {
            "ok": True,
            "filepath": None,
            "is_saved": False,
            "is_dirty": True,
            "blend_version": "5.3.0",
            "scene": "Scene",
            "object_count": 1,
        })

    def test_history_module_compiles(self) -> None:
        import blmcp.agent_ops.history as history

        compile(Path(history.__file__).read_text(encoding="utf-8"), "history", "exec")

    def test_worker_persists_terminal_status_and_result(self) -> None:
        from blmcp.agent_ops import tasking

        instance = {
            "instance_id": "test-instance", "host": "127.0.0.1", "port": 9880, "reachable": True,
        }
        cases = {
            "SUCCEEDED": {"ok": True, "error": None},
            "FAILED": {"ok": False, "error": {"code": "INVALID_ARGUMENT"}},
            "UNKNOWN_OUTCOME": {"ok": False, "error": {"code": "UNKNOWN_OUTCOME"}},
        }
        for expected_status, result in cases.items():
            with self.subTest(status=expected_status):
                with patch.object(tasking, "get_active_instance", return_value=instance):
                    with patch.object(tasking._registry, "get_operation", return_value=lambda: result):
                        submitted = tasking._submit("object_create", {}, request_id=None)
                        self.assertTrue(submitted["ok"], submitted)
                        job_id = submitted["job_id"]
                        tasking._FUTURES.pop(job_id).result(timeout=5)
                job = tasking._status(job_id)
                self.assertEqual(job["status"], expected_status)
                self.assertEqual(job["result"], result)
                self.assertIsNotNone(job["finished_at"])

    def test_history_tools_are_registered_in_core_profile(self) -> None:
        import asyncio

        from blmcp import create_server

        names = {tool.name for tool in asyncio.run(create_server("core").list_tools())}
        self.assertTrue({
            "history_status", "history_checkpoint", "history_list",
            "history_restore_copy", "history_pin",
        } <= names)

    def test_task_lifecycle_tools_are_registered_in_core_profile(self) -> None:
        import asyncio

        from blmcp import create_server

        names = {tool.name for tool in asyncio.run(create_server("core").list_tools())}
        self.assertTrue({"task_submit", "task_status", "task_list", "task_cancel", "task_capabilities"} <= names)
        self.assertTrue({"project_info", "project_save_copy", "project_export_model"} <= names)


if __name__ == "__main__":
    unittest.main()
