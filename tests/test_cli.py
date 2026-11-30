import io
import json
import unittest
from unittest.mock import patch

from zju_cli.frontend.cli import _exit_code, main, parser
from zju_cli.shared.errors import ConfigError
from zju_cli.frontend.remote_service import RemoteService


class CliTests(unittest.TestCase):
    def test_list_results_have_success_exit_code(self):
        self.assertEqual(_exit_code([]), 0)

    def test_daemon_only_exposes_foreground_run_and_status(self):
        daemon = next(
            action
            for action in parser()._actions
            if getattr(action, "dest", None) == "command"
        )
        lifecycle = daemon.choices["daemon"]
        choices = next(
            action
            for action in lifecycle._actions
            if getattr(action, "dest", None) == "session_command"
        )
        self.assertEqual(set(choices.choices), {"run", "status"})
        for removed in ("start", "restart", "stop", "autostart"):
            with self.subTest(removed=removed), patch("sys.stderr", io.StringIO()):
                with self.assertRaises(SystemExit):
                    parser().parse_args(["daemon", removed])

    def test_task_and_schedules_keep_target_command_separate(self):
        from zju_cli.frontend.cli import parser
        task = parser().parse_args(["task", "submit", "classroom.audio.download"])
        self.assertEqual((task.command, task.target_command), ("task", "classroom.audio.download"))
        schedule = parser().parse_args(["schedules", "create", "courses.todos", "--interval", "30"])
        self.assertEqual((schedule.command, schedule.target_command), ("schedules", "courses.todos"))
    def test_autosign_read_only_commands_use_daemon_without_credentials(self):
        for command in ("status","stop","list","history"):
            with patch("zju_cli.frontend.cli.DaemonClient") as client, \
                 patch("zju_cli.frontend.cli.Settings.load") as load, \
                 patch("sys.stdout",io.StringIO()):
                client.return_value.call.return_value = {
                    "enabled": False,
                    "activities": [],
                    "query_count": 0,
                }
                self.assertEqual(main(["autosign",command,"--json"]),0)
                load.assert_not_called()
                client.return_value.status.assert_not_called()
                client.return_value.call.assert_called_once_with({
                    "command": "courses.autosign." + command,
                    "parameters": {},
                })

    def test_autosign_answer_is_not_retried_and_invalid_date_rejected(self):
        with patch("zju_cli.frontend.cli.Settings.load",return_value=__import__('zju_cli.shared.config',fromlist=['Settings']).Settings("user","password")), \
             patch("zju_cli.frontend.cli.DaemonClient") as client, patch("sys.stdout",io.StringIO()):
            client.return_value.execute.return_value={"state":"success"}
            self.assertEqual(main(["autosign","answer","123","--code","0123","--json"]),0)
            client.return_value.execute.assert_called_once_with(
                "courses.autosign.answer",
                {"activity_id": "123", "code": "0123"})
        with patch("sys.stderr",io.StringIO()):
            self.assertEqual(main(["autosign","history","--date","bad","--json"]),2)

    def test_autosign_commands_use_courses_namespace(self):
        with patch("zju_cli.frontend.cli.Settings.load", return_value=__import__(
                "zju_cli.shared.config", fromlist=["Settings"]
             ).Settings("user", "password")), \
             patch("zju_cli.frontend.cli.DaemonClient") as client, \
             patch("sys.stdout", io.StringIO()):
            client.return_value.execute.return_value = {"state": "success"}
            self.assertEqual(main([
                "autosign", "answer", "123", "--code", "0123", "--json",
            ]), 0)
            client.return_value.execute.assert_called_once_with(
                "courses.autosign.answer",
                {"activity_id": "123", "code": "0123"},
            )
        with patch("zju_cli.frontend.cli.DaemonClient") as client, \
             patch("sys.stdout", io.StringIO()):
            client.return_value.status.return_value = {"running": True}
            client.return_value.call.return_value = {
                "activities": [],
                "query_count": 0,
            }
            self.assertEqual(main(["autosign", "list", "--json"]), 0)
            client.return_value.call.assert_called_once_with({
                "command": "courses.autosign.list",
                "parameters": {},
            })

    def test_transcript_command_is_removed(self):
        with patch("sys.stderr", io.StringIO()):
            with self.assertRaises(SystemExit) as raised:
                parser().parse_args(["transcript", "--sub-id", "42", "--out", "lesson.md"])
        self.assertEqual(raised.exception.code, 2)
        self.assertFalse(hasattr(RemoteService, "transcript"))

    def test_json_at_each_level(self):
        for arguments in (["--json", "homework", "list", "--course-id", "42"],
                          ["homework", "--json", "list", "--course-id", "42"],
                          ["homework", "list", "--course-id", "42", "--json"]):
            self.assertTrue(parser().parse_args(arguments).json)

    def test_submit_requires_yes_without_terminal(self):
        with patch("sys.stdin", io.StringIO()), patch("sys.stderr", io.StringIO()), patch("zju_cli.frontend.cli.Settings.load") as load:
            self.assertEqual(main(["homework", "submit", "--activity-id", "42", "--file", "answer.pdf"]), 2)
            load.assert_not_called()

    def test_json_result_excludes_logs(self):
        output, errors = io.StringIO(), io.StringIO()
        with patch("sys.stdout", output), patch("sys.stderr", errors), patch("zju_cli.frontend.cli.run", return_value={"count": 0, "todos": []}):
            self.assertEqual(main(["todos", "--json"]), 0)
        self.assertEqual(json.loads(output.getvalue()), {"count": 0, "todos": []})
        self.assertEqual(errors.getvalue(), "")

    def test_json_failure_uses_stderr_and_exit_code(self):
        output, errors = io.StringIO(), io.StringIO()
        with patch("sys.stdout", output), patch("sys.stderr", errors), patch("zju_cli.frontend.cli.run", side_effect=ConfigError("missing credentials")):
            self.assertEqual(main(["todos", "--json"]), 3)
        self.assertEqual(output.getvalue(), "")
        self.assertEqual(json.loads(errors.getvalue())["error"]["type"], "ConfigError")

    def test_refused_retraction_is_nonzero(self):
        with patch("sys.stdout", io.StringIO()), patch("zju_cli.frontend.cli.run", return_value={"ok": False}):
            self.assertEqual(main(["homework", "retract", "--activity-id", "42", "--yes"]), 4)
