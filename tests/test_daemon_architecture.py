import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from zju_cli.shared.config import Settings
from zju_cli.backend.command_registry import CommandRegistry
from zju_cli.backend.daemon import Daemon
from zju_cli.shared.errors import InputError


class CommandRegistrationTests(unittest.TestCase):
    def test_registration_metadata_and_freeze(self):
        registry = CommandRegistry()
        handler = lambda value=1: {"value": value}
        registry.register("sample.run", handler, durable=True,
                          resumable=True, serial_group="sample")
        registry.register("sample.admin", lambda: {"ok": True})
        self.assertEqual(registry.dispatch("sample.run", {"value": 2}), {"value": 2})
        self.assertIn("sample.admin", registry.command_list()["commands"])
        self.assertEqual(registry.dispatch("sample.admin", {}), {"ok": True})
        registry.close_registration()
        with self.assertRaises(RuntimeError):
            registry.register("late", lambda: {})

    def test_dispatch_does_not_validate_handler_result(self):
        registry = CommandRegistry()
        result = object()
        registry.register("raw-result", lambda: result)
        self.assertIs(registry.dispatch("raw-result", {}), result)

    def test_parameter_schema_checks_optional_types_and_unknown_fields(self):
        registry = CommandRegistry()
        registry.register(
            "typed",
            lambda value=None: {"value": value},
            parameters_schema={
                "value": (int, type(None)),
                "label": str,
            },
        )
        self.assertEqual(
            registry.dispatch("typed", {"value": 2}),
            {"value": 2},
        )
        for parameters in (
            {"value": "2"},
            {"value": True},
            {"label": 2},
            {"extra": 1},
        ):
            with self.subTest(parameters=parameters):
                with self.assertRaises(InputError):
                    registry.dispatch("typed", parameters)
        metadata = registry.command_list()["metadata"]["typed"]
        self.assertEqual(
            metadata["parameters_schema"],
            {
                "value": ["int", "NoneType"],
                "label": ["str"],
            },
        )

    def test_dispatch_always_runs_registered_handler(self):
        registry = CommandRegistry()
        registry.register(
            "sample.task",
            lambda value=1: {"value": value},
            mode="job",
            durable=True,
        )
        self.assertEqual(
            registry.dispatch(
                "sample.task",
                {"value": 2},
                timeout=10,
                artifact_root="/tmp/output",
            ),
            {"value": 2},
        )


class DaemonArchitectureTests(unittest.TestCase):
    def test_handle_rpc_routes_registered_commands_without_action(self):
        with tempfile.TemporaryDirectory() as temporary:
            daemon = Daemon(
                Settings("test", "secret"),
                state_dir=Path(temporary) / "state",
            )
            try:
                status = daemon.handle_rpc({"command": "daemon.status"})
                self.assertTrue(status["running"])
                self.assertNotIn("platforms", status)

                registry = daemon.handle_rpc({"command": "command.list"})
                self.assertIn("courses.list", registry["commands"])

                with patch.object(daemon, "begin_stop") as begin_stop:
                    with self.assertRaises(InputError):
                        daemon.handle_rpc({"action": "stop"})
                begin_stop.assert_not_called()
            finally:
                daemon.close()

    def test_control_command_uses_registry_dispatch(self):
        with tempfile.TemporaryDirectory() as temporary:
            daemon = Daemon(
                Settings("test", "secret"),
                state_dir=Path(temporary) / "state",
            )
            try:
                with patch.object(
                        daemon.command_registry, "dispatch",
                        return_value={"running": True}) as dispatch:
                    result = daemon.handle_rpc({
                        "command": "daemon.status",
                        "parameters": {},
                    })
                self.assertEqual(result, {"running": True})
                dispatch.assert_called_once_with(
                    "daemon.status",
                    {},
                    timeout=None,
                    artifact_root=None,
                )
            finally:
                daemon.close()

    def test_autosign_status_uses_bound_account(self):
        with tempfile.TemporaryDirectory() as temporary:
            daemon = Daemon(
                Settings("test", "secret"),
                state_dir=Path(temporary) / "state",
            )
            try:
                with patch.object(
                        daemon.command_registry, "dispatch",
                        return_value={"enabled": False}) as dispatch:
                    result = daemon.handle_rpc({
                        "command": "courses.autosign.status",
                        "parameters": {},
                    })
                self.assertEqual(result, {"enabled": False})
                dispatch.assert_called_once_with(
                    "courses.autosign.status",
                    {},
                    timeout=None,
                    artifact_root=None,
                )
            finally:
                daemon.close()

    def test_internal_platform_methods_use_supplied_session(self):
        with tempfile.TemporaryDirectory() as temporary:
            auth = Mock()
            daemon = Daemon(Settings("test", "secret"), auth=auth, state_dir=Path(temporary))
            session = Mock()
            try:
                session.json.return_value = (200, {"status": "on_call"}, "https://courses.zju.edu.cn/api")
                from zju_cli.backend.modules.courses import AutosignAdapter
                self.assertEqual(
                    AutosignAdapter(session).rollcall_details("42"),
                    {"status": "on_call"},
                )
                session.json.return_value = (200, {"result": {"data": {"item": [
                    {"sub_id": "42", "content": {"playback": {"url": "https://media.test/audio"}}}]}}},
                    "https://yjapi.cmc.zju.edu.cn/api")
                self.assertEqual(daemon.classroom.playback_url("42", "1", session=session), "https://media.test/audio")
                auth.new_session.assert_not_called()
            finally:
                daemon.close()

    def test_partial_initialization_cleans_up_and_preserves_failure(self):
        with tempfile.TemporaryDirectory() as temporary:
            error = RuntimeError("module initialization failed")
            with patch("zju_cli.backend.daemon.Cc98Module", side_effect=error), \
                 patch("zju_cli.backend.modules.zjuam.ZjuamModule.close") as close:
                with self.assertRaises(RuntimeError) as caught:
                    Daemon(Settings("test", "secret"), state_dir=Path(temporary))
                self.assertIs(caught.exception, error)
                close.assert_called_once()
    def test_modules_register_public_names_and_share_daemon_dependencies(self):
        with tempfile.TemporaryDirectory() as temporary:
            daemon = Daemon(Settings("test", "secret"), state_dir=Path(temporary) / "state")
            try:
                self.assertIsInstance(daemon.command_registry, CommandRegistry)
                self.assertNotIsInstance(daemon, CommandRegistry)
                self.assertEqual(
                    set(daemon.command_registry._commands),
                    set(daemon.command_registry.command_list()["commands"]),
                )
                self.assertIs(daemon.courses.daemon, daemon)
                self.assertIsNotNone(
                    daemon.courses.autosign_service)
                self.assertIs(daemon.classroom.daemon, daemon)
                commands = daemon.command_registry.command_list()["commands"]
                self.assertIn("courses.list", commands)
                self.assertIn("classroom.schedule", commands)
                self.assertIn("courses.autosign.status", commands)
                self.assertIn("courses.autosign.list", commands)
                self.assertIn("courses.autosign.discover", commands)
                self.assertIn("courses.autosign.answer", commands)
                self.assertIn("courses.autosign.history", commands)
                self.assertIn("task.submit", commands)
                self.assertIn("schedule.create", commands)
                self.assertIn("courses.autosign.check", commands)
                self.assertNotIn("daemon.stop", commands)
                self.assertEqual(
                    daemon.command_registry.dispatch("zjuam.status", {})["authenticated"],
                    False)
            finally:
                daemon.close()

    def test_schedule_round_is_persisted_as_a_task(self):
        import time
        called = __import__("threading").Event()
        with tempfile.TemporaryDirectory() as temporary, \
             patch("zju_cli.shared.storage.default_data_dir", return_value=Path(temporary) / "data"):
            from zju_cli.backend.modules.courses import CoursesAdapter
            with patch.object(
                CoursesAdapter,
                "todos",
                side_effect=lambda: called.set() or {"count": 0},
            ):
                daemon = Daemon(
                    Settings("test", "secret"),
                    state_dir=Path(temporary) / "state",
                )
            try:
                schedule = daemon.schedules.create("courses.todos", {}, 0.1, enabled=True)
                self.assertTrue(called.wait(3))
                deadline = time.monotonic() + 3
                while time.monotonic() < deadline:
                    rows = daemon.tasks.list(command="courses.todos", state="succeeded")
                    if rows:
                        break
                    time.sleep(0.02)
                self.assertTrue(rows)
                self.assertEqual(rows[0]["result"], {"count": 0})
                daemon.schedules.disable(schedule)
            finally:
                daemon.close()


if __name__ == "__main__":
    unittest.main()
