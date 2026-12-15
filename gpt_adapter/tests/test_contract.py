"""Static contract tests for the GPT-facing adapter."""

from __future__ import annotations

import ast
import asyncio
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch


SERVER = Path(__file__).resolve().parents[1] / "blender_gpt_adapter" / "server.py"
README = Path(__file__).resolve().parents[1] / "README.md"


class TestAdapterBoundary(unittest.TestCase):
    def test_adapter_does_not_import_backend_internals_or_bpy(self) -> None:
        tree = ast.parse(SERVER.read_text(encoding="utf-8"))
        imports: list[str] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imports.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                imports.append(node.module or "")
        self.assertFalse(any(name == "blmcp" or name.startswith("blmcp.") for name in imports))
        self.assertNotIn("bpy", imports)

    def test_adapter_uses_backend_public_stdio_client(self) -> None:
        from blender_gpt_adapter.server import _backend_parameters

        source = SERVER.read_text(encoding="utf-8")
        self.assertIn("stdio_client", source)
        self.assertIn("ClientSession", source)
        self.assertIn("super-blender-mcp", source)
        self.assertNotIn("--enable-unrestricted", source)
        self.assertIn('"--profile", "creator"', source)
        with patch.dict(os.environ, {"BLMCP_UV": sys.executable}, clear=True):
            parameters = _backend_parameters()
            self.assertEqual(parameters.env["BLMCP_REQUIRE_SESSION"], "1")
            self.assertNotIn("BLENDER_MCP_AUTODISCOVER", parameters.env)
            os.environ["BLENDER_MCP_PORT"] = "9880"
            parameters_with_port = _backend_parameters()
        self.assertEqual(parameters_with_port.env["BLENDER_MCP_PORT"], "9880")
        self.assertEqual(parameters_with_port.env["BLMCP_REQUIRE_SESSION"], "1")
        self.assertNotIn("BLENDER_MCP_AUTODISCOVER", parameters_with_port.env)

    def test_backend_only_inherits_runtime_settings(self) -> None:
        from blender_gpt_adapter.server import _backend_parameters

        with patch.dict(os.environ, {"BLMCP_UV": sys.executable, "BLMCP_SERVER_PROJECT": str(SERVER.parents[2] / "mcp"),
                                     "BLMCP_ENABLE_UNRESTRICTED": "test-only", "BLMCP_UNSAFE_PYTHON": "test-only",
                                     "EDITOR_INSTRUCTIONS": "test-only", "BLMCP_LAUNCH_LIMIT": "6",
                                     "XDG_RUNTIME_DIR": "/run/user/test"}, clear=True):
            env = _backend_parameters().env
        self.assertNotIn("test-only", env.values())
        self.assertEqual(env["BLMCP_LAUNCH_LIMIT"], "6")
        self.assertEqual(env["XDG_RUNTIME_DIR"], "/run/user/test")

    def test_only_restricted_python_is_in_adapter(self) -> None:
        tree = ast.parse(SERVER.read_text(encoding="utf-8"))
        function_names = {
            node.name for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        self.assertIn("blender_execute_python", function_names)
        self.assertNotIn("blender_execute_python_unrestricted", function_names)

    def test_visual_tools_return_mcp_images(self) -> None:
        source = SERVER.read_text(encoding="utf-8")
        self.assertIn("async def blender_capture_viewport", source)
        self.assertIn("async def blender_render_preview", source)
        self.assertIn("return Image(data=", source)
        self.assertIn("get_screenshot_of_area_as_image", source)
        self.assertIn("mime_type.startswith(\"image/\")", source)

    def test_tool_annotations_use_mcp_hint_field_names(self) -> None:
        source = SERVER.read_text(encoding="utf-8")
        self.assertNotIn("ToolAnnotations(readOnly=", source)
        self.assertIn("ToolAnnotations(readOnlyHint=False", source)



    def test_adapter_exposes_local_instance_discovery_and_selection(self) -> None:
        source = SERVER.read_text(encoding="utf-8")
        for name in (
            "blender_instances_list",
            "blender_instance_status",
            "blender_instance_select",
            "blender_instance_clear_selection",
        ):
            with self.subTest(tool=name):
                self.assertIn("async def " + name, source)
        self.assertIn('"blender_instances_list"', source)
        self.assertIn('"blender_instance_select"', source)

    def test_adapter_exposes_task_and_project_lifecycle_without_owning_backend_logic(self) -> None:
        source = SERVER.read_text(encoding="utf-8")
        for name in (
            "blender_task_submit", "blender_task_status", "blender_task_list",
            "blender_task_cancel", "blender_task_capabilities",
            "blender_history_status", "blender_history_checkpoint", "blender_history_list",
            "blender_history_restore_copy", "blender_history_pin",
            "blender_project_info", "blender_save_project_copy", "blender_export_model",
        ):
            with self.subTest(tool=name):
                self.assertIn("async def " + name, source)
        self.assertIn('"task_submit"', source)
        self.assertIn('"project_save_copy"', source)
        self.assertIn('"history_checkpoint"', source)

    def test_demo_mutation_tools_are_present(self) -> None:
        source = SERVER.read_text(encoding="utf-8")
        for name in (
            "blender_create_object",
            "blender_delete_object",
            "blender_duplicate_object",
            "blender_manage_modifier",
            "blender_create_or_update_material",
            "blender_assign_material",
            "blender_create_or_update_camera",
            "blender_create_or_update_light",
            "blender_configure_render",
        ):
            with self.subTest(tool=name):
                self.assertIn("async def " + name, source)




class TestSessionAdapterContract(unittest.TestCase):
    def test_adapter_exposes_session_tools_and_session_id_on_scene_tools(self) -> None:
        from blender_gpt_adapter.server import mcp

        tools = {tool.name: tool for tool in asyncio.run(mcp.list_tools())}
        self.assertTrue({
            "blender_sessions_list", "blender_session_open", "blender_session_set_default",
            "blender_session_status", "blender_session_instances", "blender_session_close",
            "blender_instance_acquire", "blender_instance_release",
        } <= set(tools))
        self.assertIn("session_id", tools["blender_scene_summary"].inputSchema["properties"])
        self.assertIn("session_id", tools["blender_instance_acquire"].inputSchema["properties"])
        self.assertNotIn("session_id", tools["blender_session_open"].inputSchema["properties"])

    def test_backend_call_propagates_the_current_session_id(self) -> None:
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from blender_gpt_adapter.server import _call_backend
        from blender_gpt_adapter.session_context import bind_session, reset_session

        backend = SimpleNamespace(
            call_tool=AsyncMock(return_value=SimpleNamespace(
                structuredContent={"ok": True},
                content=[],
                isError=False,
            ))
        )
        context = SimpleNamespace(
            request_context=SimpleNamespace(
                lifespan_context={"backend_session": backend},
            )
        )
        token = bind_session("0123456789abcdef0123456789abcdef")
        try:
            result = asyncio.run(_call_backend(context, "scene_summary", {}))
        finally:
            reset_session(token)
        self.assertTrue(result["ok"])
        self.assertEqual(
            backend.call_tool.await_args.args[1]["session_id"],
            "0123456789abcdef0123456789abcdef",
        )

    def test_backend_rejects_scene_calls_without_a_session(self) -> None:
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from blender_gpt_adapter.server import _call_backend

        backend = SimpleNamespace(call_tool=AsyncMock())
        context = SimpleNamespace(
            request_context=SimpleNamespace(
                lifespan_context={"backend_session": backend},
            )
        )
        result = asyncio.run(_call_backend(context, "scene_summary", {}))
        self.assertEqual(result["error"]["code"], "SESSION_REQUIRED")
        backend.call_tool.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
