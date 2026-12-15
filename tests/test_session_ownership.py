# SPDX-License-Identifier: GPL-3.0-or-later
"""Regression tests for Session ownership, port allocation and identity-bound routing."""
from __future__ import annotations

import asyncio
import importlib.util
import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from blmcp import session_store
from blmcp.session_context import current_session_id, use_session
from blmcp.state.runtime import get_runtime
from blmcp.tools_helpers import connection


def _instance(port: int, identity: str, *, capable: bool = True) -> dict:
    return {
        "instance_id": identity,
        "host": "127.0.0.1",
        "port": port,
        "reachable": True,
        "legacy_probe": False,
        "session_capable": capable,
        "capabilities": ["bound_execute"] if capable else [],
        "scene_name": "Scene_" + identity,
    }


class SessionStoreTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = TemporaryDirectory()
        self.env = patch.dict(os.environ, {
            "BLMCP_SESSIONS_DB": str(Path(self.directory.name) / "sessions.sqlite3"),
            "BLMCP_JOBS_DB": str(Path(self.directory.name) / "jobs.sqlite3"),
            "BLMCP_REQUIRE_SESSION": "1",
        }, clear=False)
        self.env.start()

    def tearDown(self) -> None:
        self.env.stop()
        self.directory.cleanup()


class TestSessionOwnership(SessionStoreTestCase):
    def test_one_session_can_own_multiple_instances_and_switch(self) -> None:
        session = session_store.open_session("session A")["session_id"]
        instances = [_instance(9881, "blender-b"), _instance(9880, "blender-a")]

        first = session_store.acquire_instance(session, instances)
        second = session_store.acquire_instance(session, instances)

        self.assertTrue(first["ok"])
        self.assertTrue(second["ok"])
        self.assertEqual(first["instance"]["port"], 9880)
        self.assertEqual(second["instance"]["port"], 9881)
        self.assertEqual(len(session_store.list_owned_instances(session)), 2)

        selected = session_store.select_owned_instance(session, "blender-a")
        self.assertTrue(selected["ok"])
        self.assertEqual(session_store.get_active_instance(session)["instance_id"], "blender-a")

    def test_an_instance_cannot_be_owned_by_two_sessions(self) -> None:
        session_a = session_store.open_session("A")["session_id"]
        session_b = session_store.open_session("B")["session_id"]
        target = _instance(9880, "blender-a")

        self.assertTrue(session_store.acquire_instance(session_a, [target])["ok"])
        conflict = session_store.acquire_instance(session_b, [target], instance_id="blender-a")

        self.assertFalse(conflict["ok"])
        self.assertEqual(conflict["error"]["code"], "INSTANCE_IN_USE")
        self.assertTrue(session_store.owns_instance(session_a, "blender-a"))
        self.assertFalse(session_store.owns_instance(session_b, "blender-a"))

    def test_lowest_free_port_is_reused_without_migrating_existing_owners(self) -> None:
        session_a = session_store.open_session("A")["session_id"]
        session_b = session_store.open_session("B")["session_id"]
        session_c = session_store.open_session("C")["session_id"]
        instances = [
            _instance(9882, "blender-c"),
            _instance(9880, "blender-a"),
            _instance(9881, "blender-b"),
        ]

        self.assertEqual(session_store.acquire_instance(session_a, instances)["instance"]["port"], 9880)
        self.assertEqual(session_store.acquire_instance(session_a, instances)["instance"]["port"], 9881)
        self.assertEqual(session_store.acquire_instance(session_b, instances)["instance"]["port"], 9882)

        self.assertTrue(session_store.release_instance(session_a, "blender-a")["ok"])
        self.assertEqual(session_store.acquire_instance(session_c, instances)["instance"]["port"], 9880)
        self.assertEqual(session_store.get_active_instance(session_a)["port"], 9881)
        self.assertEqual(session_store.get_active_instance(session_b)["port"], 9882)

    def test_concurrent_sessions_cannot_claim_the_same_instance(self) -> None:
        session_a = session_store.open_session("A")["session_id"]
        session_b = session_store.open_session("B")["session_id"]
        target = _instance(9880, "shared-blender")

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(
                lambda session_id: session_store.acquire_instance(session_id, [target]),
                [session_a, session_b],
            ))

        self.assertEqual(sum(1 for result in results if result["ok"]), 1)
        self.assertEqual(sum(1 for result in results if not result["ok"]), 1)
        self.assertEqual(len(session_store.instance_owners()), 1)

    def test_changed_process_identity_cannot_silently_reclaim_an_owned_port(self) -> None:
        owner = session_store.open_session("owner")["session_id"]
        newcomer = session_store.open_session("newcomer")["session_id"]
        old = _instance(9880, "old-process")
        replacement = _instance(9880, "new-process")

        self.assertTrue(session_store.acquire_instance(owner, [old])["ok"])
        result = session_store.acquire_instance(newcomer, [replacement], instance_id="new-process")

        self.assertFalse(result["ok"])
        self.assertEqual(result["error"]["code"], "INSTANCE_ID_CHANGED")
        self.assertTrue(session_store.owns_instance(owner, "old-process"))

    def test_legacy_addon_is_not_eligible_for_session_allocation(self) -> None:
        session = session_store.open_session("A")["session_id"]
        result = session_store.acquire_instance(
            session,
            [_instance(9988, "legacy-addon", capable=False)],
        )
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"]["code"], "INSTANCE_CAPABILITY_REQUIRED")

    def test_default_alias_is_explicit_and_can_be_repointed(self) -> None:
        first = session_store.open_session("default A", make_default=True)["session_id"]
        self.assertEqual(session_store.resolve_session_id("default"), first)

        second = session_store.open_session("default B")["session_id"]
        self.assertTrue(session_store.set_default_session(second)["ok"])
        self.assertEqual(session_store.resolve_session_id("default"), second)

    def test_session_list_does_not_disclose_bearer_session_ids(self) -> None:
        session = session_store.open_session("private token")["session_id"]
        listing = session_store.list_sessions()
        self.assertNotIn(session, json.dumps(listing))
        self.assertEqual(listing["sessions"][0]["session_hint"], session[:8])

    def test_close_releases_all_instances_and_invalidates_the_token(self) -> None:
        session = session_store.open_session("A", make_default=True)["session_id"]
        instances = [_instance(9880, "a"), _instance(9881, "b")]
        session_store.acquire_instance(session, instances)
        session_store.acquire_instance(session, instances)

        closed = session_store.close_session(session)

        self.assertEqual(closed["released_instance_count"], 2)
        self.assertEqual(session_store.instance_owners(), {})
        with self.assertRaisesRegex(ValueError, "SESSION_CLOSED"):
            session_store.resolve_session_id(session)
        with self.assertRaisesRegex(ValueError, "DEFAULT_SESSION_NOT_SET"):
            session_store.resolve_session_id("default")

    def test_instance_listing_marks_current_owner_and_other_sessions_as_busy(self) -> None:
        session_a = session_store.open_session("A")["session_id"]
        session_b = session_store.open_session("B")["session_id"]
        target = _instance(9880, "shared-blender")
        acquired = session_store.acquire_instance(session_a, [target])
        self.assertTrue(acquired["ok"], acquired)
        owners = session_store.instance_owners()
        self.assertEqual(owners["shared-blender"]["session_id"], session_a)

        with use_session(session_a):
            self.assertEqual(current_session_id(), session_a)
            with patch.object(connection, "discover_instances", side_effect=lambda **_kwargs: [dict(target)]):
                listing_a = connection.list_instances()
        with use_session(session_b):
            with patch.object(connection, "discover_instances", side_effect=lambda **_kwargs: [dict(target)]):
                listing_b = connection.list_instances()

        self.assertTrue(listing_a["instances"][0]["owned_by_current_session"])
        self.assertTrue(listing_a["instances"][0]["selected"])
        self.assertFalse(listing_a["instances"][0]["available"])
        self.assertFalse(listing_b["instances"][0]["owned_by_current_session"])
        self.assertFalse(listing_b["instances"][0]["available"])
        self.assertEqual(listing_b["instances"][0]["owner_session_hint"], session_a[:8])
    def test_runtime_state_isolated_by_session_and_instance(self) -> None:
        session = session_store.open_session("A")["session_id"]
        instances = [_instance(9880, "a"), _instance(9881, "b")]
        session_store.acquire_instance(session, instances)
        session_store.acquire_instance(session, instances)

        with use_session(session):
            self.assertEqual(session_store.get_active_instance(session)["instance_id"], "b")
            session_store.select_owned_instance(session, "a")
            runtime_a = get_runtime()
            session_store.select_owned_instance(session, "b")
            runtime_b = get_runtime()
            session_store.select_owned_instance(session, "a")
            runtime_a_again = get_runtime()

        self.assertIsNot(runtime_a, runtime_b)
        self.assertIs(runtime_a, runtime_a_again)


class TestSessionBoundConnection(SessionStoreTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.session_id = session_store.open_session("connection test")["session_id"]
        self.instance = _instance(9880, "expected-instance")
        session_store.acquire_instance(self.session_id, [self.instance])

    def test_session_requests_use_execute_bound_with_expected_instance_id(self) -> None:
        with use_session(self.session_id):
            with patch.object(connection, "_probe_instance", return_value=self.instance):
                with patch.object(
                    connection, "_exchange",
                    return_value={"status": "ok", "result": {"ok": True}},
                ) as exchange:
                    result = connection.send_code("result = {'ok': True}", strict_json=True)

        self.assertEqual(result["status"], "ok")
        payload = exchange.call_args.args[2]
        self.assertEqual(payload["type"], "execute_bound")
        self.assertEqual(payload["expected_instance_id"], "expected-instance")

    def test_owned_ping_tolerates_slow_gui_and_never_runs_legacy_code(self) -> None:
        with patch.object(connection, "_probe_instance", return_value=self.instance) as probe:
            connection.verify_session_instance(self.instance)
        self.assertGreater(probe.call_args.kwargs["timeout"], connection._DISCOVERY_TIMEOUT)
        self.assertIs(probe.call_args.kwargs["allow_legacy"], False)

    def test_reused_port_with_different_instance_id_is_rejected_before_execute(self) -> None:
        replacement = _instance(9880, "replacement-instance")
        with use_session(self.session_id):
            with patch.object(connection, "_probe_instance", return_value=replacement):
                with patch.object(connection, "_exchange") as exchange:
                    with self.assertRaisesRegex(ConnectionError, "INSTANCE_ID_MISMATCH"):
                        connection.send_code("result = {}", strict_json=True)
        exchange.assert_not_called()

    def test_unscoped_scene_operation_is_rejected_in_strict_mode(self) -> None:
        with self.assertRaisesRegex(ConnectionError, "SESSION_REQUIRED"):
            connection.get_connection_params()


class TestTaskSessionIsolation(SessionStoreTestCase):
    def test_active_task_blocks_release_and_close_without_waiting_for_mutation_lock(self) -> None:
        from blmcp import create_server
        from blmcp.agent_ops import tasking
        from blmcp.agent_ops._bridge import MUTATION_LOCK

        server = create_server("core")
        session_id = session_store.open_session("modeling")["session_id"]
        target = _instance(9880, "target-instance")
        self.assertTrue(session_store.acquire_instance(session_id, [target])["ok"])
        with tasking._db_session() as database:
            database.execute(
                "INSERT INTO jobs(job_id,session_id,tool,arguments_json,status,created_at,instance_id) "
                "VALUES(?,?,?,?,?,?,?)",
                ("job-running", session_id, "object_create", "{}", "RUNNING", 1, target["instance_id"]),
            )

        release = server._tool_manager.get_tool("blender_instance_release").fn
        close = server._tool_manager.get_tool("blender_session_close").fn
        with ThreadPoolExecutor(max_workers=1) as executor:
            with MUTATION_LOCK:
                released = executor.submit(
                    release, session_id=session_id, instance_id=target["instance_id"],
                ).result(timeout=2)
                closed = executor.submit(close, session_id=session_id).result(timeout=2)
        self.assertEqual(released["error"]["code"], "TASKS_IN_PROGRESS")
        self.assertEqual(closed["error"]["code"], "SESSION_BUSY")
        self.assertTrue(session_store.owns_instance(session_id, target["instance_id"]))

    def test_queued_tool_keeps_session_when_called_through_the_registry(self) -> None:
        from blmcp import create_server
        from blmcp.agent_ops import tasking

        create_server("core")
        session_id = session_store.open_session("modeling")["session_id"]
        target = _instance(9880, "target-instance")
        self.assertTrue(session_store.acquire_instance(session_id, [target])["ok"])

        with (
            patch.object(connection, "_probe_instance", return_value=target),
            patch.object(connection, "_exchange", return_value={"status": "ok", "result": {"ok": True}}) as exchange,
        ):
            with use_session(session_id):
                submitted = tasking._submit("object_create", {"primitive": "CUBE"}, request_id=None)
            self.assertTrue(submitted["ok"], submitted)
            result = tasking._FUTURES.pop(submitted["job_id"]).result(timeout=5)
            self.assertTrue(result["ok"], result)
            with use_session(session_id):
                job = tasking._status(submitted["job_id"])

        self.assertEqual(job["status"], "SUCCEEDED")
        self.assertEqual(exchange.call_args.args[2]["type"], "execute_bound")
        self.assertEqual(exchange.call_args.args[2]["expected_instance_id"], target["instance_id"])

    def test_jobs_and_idempotency_keys_are_scoped_to_the_session(self) -> None:
        from blmcp.agent_ops import tasking

        session_a = session_store.open_session("A")["session_id"]
        session_b = session_store.open_session("B")["session_id"]
        instance_a = _instance(9880, "a")
        instance_b = _instance(9881, "b")
        session_store.acquire_instance(session_a, [instance_a])
        session_store.acquire_instance(session_b, [instance_b])

        def operation(**_kwargs):
            return {"ok": True}

        with patch.object(tasking._registry, "get_operation", return_value=operation):
            with use_session(session_a):
                with patch.object(tasking, "get_active_instance", return_value=instance_a):
                    submitted_a = tasking._submit("object_create", {}, request_id="same-key")
                future_a = tasking._FUTURES.pop(submitted_a["job_id"])
                future_a.result(timeout=5)

            with use_session(session_b):
                with patch.object(tasking, "get_active_instance", return_value=instance_b):
                    submitted_b = tasking._submit("object_create", {}, request_id="same-key")
                future_b = tasking._FUTURES.pop(submitted_b["job_id"])
                future_b.result(timeout=5)
                hidden = tasking._status(submitted_a["job_id"])

            with use_session(session_a):
                visible = tasking._status(submitted_a["job_id"])

        self.assertTrue(submitted_a["ok"])
        self.assertTrue(submitted_b["ok"])
        self.assertNotEqual(submitted_a["job_id"], submitted_b["job_id"])
        self.assertEqual(hidden["error"]["code"], "JOB_NOT_FOUND")
        self.assertEqual(visible["status"], "SUCCEEDED")
        self.assertEqual(visible["session_id"], session_a)

    def test_old_global_request_id_schema_is_migrated_to_session_scoped_index(self) -> None:
        from blmcp.agent_ops import tasking

        db_path = Path(self.directory.name) / "legacy-jobs.sqlite3"
        legacy = sqlite3.connect(db_path)
        legacy.execute("""
            CREATE TABLE jobs (
                job_id TEXT PRIMARY KEY,
                request_id TEXT UNIQUE,
                tool TEXT NOT NULL,
                arguments_json TEXT NOT NULL,
                status TEXT NOT NULL,
                created_at REAL NOT NULL,
                started_at REAL,
                finished_at REAL,
                result_json TEXT,
                error TEXT,
                cancel_requested INTEGER NOT NULL DEFAULT 0,
                instance_json TEXT
            )
        """)
        legacy.execute(
            "INSERT INTO jobs(job_id,request_id,tool,arguments_json,status,created_at) "
            "VALUES('old-job','old-key','object_create','{}','SUCCEEDED',1)",
        )
        legacy.commit()
        legacy.close()

        with patch.dict(os.environ, {"BLMCP_JOBS_DB": str(db_path)}):
            db = tasking._connect()
            try:
                columns = {row["name"] for row in db.execute("PRAGMA table_info(jobs)")}
                indexes = db.execute("PRAGMA index_list(jobs)").fetchall()
                unique_columns = []
                for index in indexes:
                    if index["unique"]:
                        unique_columns.append([
                            row["name"] for row in db.execute(
                                "PRAGMA index_info({})".format(index["name"])
                            )
                        ])
                migrated = db.execute(
                    "SELECT session_id,worker_pid FROM jobs WHERE job_id='old-job'"
                ).fetchone()
                self.assertIn("session_id", columns)
                self.assertIn("instance_id", columns)
                self.assertIn("worker_pid", columns)
                self.assertEqual(migrated["session_id"], "legacy")
                self.assertIn(["session_id", "request_id"], unique_columns)
                self.assertNotIn(["request_id"], unique_columns)
                db.execute(
                    "INSERT INTO jobs(job_id,session_id,request_id,tool,arguments_json,status,created_at) "
                    "VALUES('a','session-a','same','object_create','{}','QUEUED',2)"
                )
                db.execute(
                    "INSERT INTO jobs(job_id,session_id,request_id,tool,arguments_json,status,created_at) "
                    "VALUES('b','session-b','same','object_create','{}','QUEUED',3)"
                )
                db.commit()
            finally:
                db.close()


class TestSessionToolSchemas(unittest.TestCase):
    def test_core_profile_exposes_session_tools_and_session_id_on_scene_tools(self) -> None:
        from blmcp import create_server

        server = create_server("core")
        tools = {tool.name: tool for tool in asyncio.run(server.list_tools())}
        self.assertTrue({
            "blender_sessions_list", "blender_session_open", "blender_session_set_default",
            "blender_session_status", "blender_session_instances", "blender_session_close",
            "blender_instance_acquire", "blender_instance_release",
        } <= set(tools))
        self.assertIn("session_id", tools["scene_summary"].inputSchema["properties"])
        self.assertIn("session_id", tools["blender_instance_acquire"].inputSchema["properties"])
        self.assertNotIn("session_id", tools["blender_session_open"].inputSchema["properties"])


class TestAddOnBoundExecutionContract(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        addon_path = Path(__file__).resolve().parents[1] / "addon" / "blender_mcp_addon" / "mcp_to_blender_server.py"
        spec = importlib.util.spec_from_file_location("addon_server_session_test", addon_path)
        if spec is None or spec.loader is None:
            raise RuntimeError("Could not load Blender Add-on server module for protocol test.")
        cls.addon = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = cls.addon
        spec.loader.exec_module(cls.addon)

    def test_wrong_instance_id_is_rejected_before_code_execution(self) -> None:
        payload = json.dumps({
            "type": "execute_bound",
            "expected_instance_id": "not-this-blender",
            "code": "result = {'executed': True}",
            "strict_json": True,
        }).encode("utf-8")
        with patch.object(self.addon, "_execute_code") as execute:
            result, strict_json = self.addon._execute_code_from_request(payload)
        self.assertFalse(strict_json)
        self.assertEqual(result.response["error_code"], "INSTANCE_ID_MISMATCH")
        execute.assert_not_called()

    def test_ping_advertises_bound_execution_capability(self) -> None:
        fake_bpy = SimpleNamespace(
            context=SimpleNamespace(scene=SimpleNamespace(name="Scene")),
            data=SimpleNamespace(filepath="", objects=[]),
            app=SimpleNamespace(version_string="5.3.0", binary_path="/blender", background=False),
        )
        with patch.dict(sys.modules, {"bpy": fake_bpy}):
            result = self.addon._instance_ping_response()
        self.assertIn("bound_execute", result["result"]["capabilities"])


if __name__ == "__main__":
    unittest.main()
