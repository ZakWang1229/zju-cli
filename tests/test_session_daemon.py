import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
import wave
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock, patch

from zju_cli.backend.modules.zjuam import CasAuth, ZJUAM
from zju_cli.frontend.rpc import DaemonClient, endpoint
from zju_cli.shared.config import Settings
from zju_cli.shared.errors import RemoteError


FAKE_SERVER = r'''
import json, os, sys
from zju_cli.backend import server as d

class FakeSession:
    timeout = 2
    def close(self): pass
    def json(self, url, **kwargs):
        return 200, {"pid": os.getpid(), "todo_list": [], "courses": [],
                     "result": {"list": []}}, url

class FakeAuth:
    def __init__(self, settings): pass
    def new_session(self, timeout=None, refresh=False): return FakeSession()
    def status(self): return {"authenticated": False}
    def close(self): pass

from zju_cli.backend import daemon
from zju_cli.backend.modules.courses import CoursesAdapter
class FakeAutosign:
    def activities(self):
        return [{"rollcall_id": "900", "course_title": "Fake course",
                 "title": "Already complete", "is_number": True,
                 "status": "on_call", "rollcall_status": "in_progress"}]

CoursesAdapter.todos = lambda self: {"pid": os.getpid()}
CoursesAdapter.courses = lambda self, keyword="", statuses=None: {
    "count": 0, "courses": []}
original_init = daemon.Daemon.__init__
def init(self, settings, **kwargs):
    original_init(self, settings, auth=FakeAuth(settings), **kwargs)
    self.courses.autosign_service.coordinator.client = FakeAutosign()
    def audio(sub_id, course_id, target, **values):
        target.write_bytes(b"complete-audio")
        values["on_media_progress"]({"media_position": "00:00:01"})
        return {"ok": True, "bytes": 14, "out_path": str(target)}
    media_url = os.environ.get("ZJU_TEST_PLAYBACK_URL")
    if media_url:
        self.classroom.service.playback_url = lambda *args: media_url
    else:
        self.classroom.service.audio = audio
daemon.Daemon.__init__ = init
settings = d.Settings(*json.loads(os.environ["ZJU_TEST_SETTINGS"]))
d.serve(settings, handle_signals=True)
'''


class SessionPoolTests(unittest.TestCase):
    def test_bad_response_status_is_rejected(self):
        client = DaemonClient(Settings("test", "fake"))
        connection = Mock()
        response = connection.getresponse.return_value
        response.status = 500
        response.read.return_value = b'{"result":{"running":true}}'
        with patch("zju_cli.frontend.rpc.HTTPConnection", return_value=connection):
            with self.assertRaisesRegex(RemoteError, "HTTP 500"):
                client._exchange({"command": "daemon.status"})
        connection.close.assert_called_once()

    def test_lost_write_response_is_not_replayed(self):
        client = DaemonClient(Settings("test", "fake"))
        with patch.object(
            client,
            "_exchange",
            side_effect=ConnectionResetError,
        ) as exchange:
            with self.assertRaises(RemoteError):
                client.call({"command": "courses.todos", "parameters": {}})
        exchange.assert_called_once()

    def test_lifecycle_methods_are_absent(self):
        client = DaemonClient(Settings("test", "fake"))
        for name in ("start", "restart", "stop", "_start", "_wait_stopped"):
            self.assertFalse(hasattr(client, name))

    def test_endpoint_is_fixed(self):
        self.assertEqual(endpoint(), ("127.0.0.1", 28765))

    def test_one_cas_session_avoids_second_password_submission(self):
        session = Mock()
        session.request.side_effect = [
            (200, b'<form><input name="execution" value="one"></form>',
             "https://zjuam.zju.edu.cn/cas/login"),
            (200, b"", ZJUAM + "/"),
            (200, b"", ZJUAM + "/"),
        ]
        session.json.return_value = (
            200,
            {"modulus": "ca1", "exponent": "11"},
            "https://zjuam.zju.edu.cn",
        )
        with patch(
            "zju_cli.backend.modules.zjuam.CasHttpSession",
            return_value=session,
        ) as factory:
            auth = CasAuth(Settings("test", "fake"))
            self.assertIs(auth.login(), session)
            self.assertIs(auth.login(), session)
        factory.assert_called_once()
        self.assertEqual(
            session.request.call_args_list[0].args[0],
            ZJUAM + "/cas/login",
        )
        self.assertEqual(
            sum(
                call.kwargs.get("method") == "POST"
                for call in session.request.call_args_list
            ),
            1,
        )

    def test_expired_cas_can_show_password_form_again(self):
        session = Mock()
        form = (
            200,
            b'<form><input name="execution" value="one"></form>',
            "https://zjuam.zju.edu.cn/cas/login",
        )
        session.request.side_effect = [
            form,
            (200, b"", ZJUAM + "/"),
            form,
            (200, b"", ZJUAM + "/"),
        ]
        session.json.return_value = (
            200,
            {"modulus": "ca1", "exponent": "11"},
            "https://zjuam.zju.edu.cn",
        )
        with patch(
            "zju_cli.backend.modules.zjuam.CasHttpSession",
            return_value=session,
        ):
            auth = CasAuth(Settings("test", "fake"))
            auth.login()
            auth.login()
        self.assertEqual(
            sum(
                call.kwargs.get("method") == "POST"
                for call in session.request.call_args_list
            ),
            2,
        )


class DaemonProcessTests(unittest.TestCase):
    def setUp(self):
        self.runtime_temporary = tempfile.TemporaryDirectory()
        self.runtime_environment = patch.dict(
            os.environ,
            {
                "LOCALAPPDATA": self.runtime_temporary.name,
                "XDG_RUNTIME_DIR": self.runtime_temporary.name,
                "XDG_STATE_HOME": self.runtime_temporary.name,
                "XDG_CONFIG_HOME": self.runtime_temporary.name,
            },
        )
        self.runtime_environment.start()
        self.addCleanup(self.runtime_temporary.cleanup)
        self.addCleanup(self.runtime_environment.stop)
        self.settings = Settings(
            "test-" + uuid.uuid4().hex,
            "fake-password",
            timeout_seconds=2,
        )
        self.client = DaemonClient(self.settings)
        self.processes = []

    def tearDown(self):
        self._stop_all()

    def _popen_kwargs(self):
        kwargs = {
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "env": os.environ.copy(),
            "text": True,
        }
        if os.name == "nt":
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        return kwargs

    def _start_fake(self):
        env = os.environ.copy()
        env["ZJU_TEST_SETTINGS"] = json.dumps(
            [self.settings.username, self.settings.password, 2]
        )
        kwargs = self._popen_kwargs()
        kwargs["env"] = env
        process = subprocess.Popen([sys.executable, "-c", FAKE_SERVER], **kwargs)
        self.processes.append(process)
        self._wait_started(process)
        return process

    def _wait_started(self, process):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if process.poll() is not None:
                self.fail(f"foreground daemon exited with {process.returncode}")
            if self.client.status()["running"]:
                return
            time.sleep(0.05)
        self.fail("foreground daemon did not start")

    def _stop_process(self, process):
        if process.poll() is None:
            if os.name == "nt":
                process.send_signal(signal.CTRL_BREAK_EVENT)
            else:
                process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if not self.client.status()["running"]:
                break
            time.sleep(0.05)

    def _stop_all(self):
        for process in self.processes:
            self._stop_process(process)
        self.processes.clear()

    def _restart_fake(self):
        self._stop_all()
        return self._start_fake()

    def test_missing_foreground_daemon_is_reported_without_starting_one(self):
        self.assertFalse(self.client.status()["running"])
        with self.assertRaisesRegex(RemoteError, "daemon run"):
            self.client.execute("courses.todos", {})
        self.assertEqual(self.processes, [])

    def test_separate_cli_processes_share_one_foreground_daemon(self):
        self._start_fake()
        first = self.client.execute("courses.todos", {})
        env = {
            **os.environ,
            "ZJU_USER": self.settings.username,
            "ZJU_PASS": self.settings.password,
        }
        completed = subprocess.run(
            [
                sys.executable,
                "-m",
                "zju_cli",
                "courses",
                "--json",
                "--http-timeout",
                "2",
            ],
            env=env,
            capture_output=True,
            timeout=15,
        )
        self.assertEqual(
            completed.returncode,
            0,
            completed.stderr.decode(errors="replace"),
        )
        self.assertEqual(json.loads(completed.stdout)["count"], 0)
        second = self.client.execute("courses.todos", {})
        self.assertEqual(first["pid"], second["pid"])
        self.assertTrue(self.client.status()["accepting"])

    def test_concurrent_clients_share_one_daemon(self):
        self._start_fake()

        def query(_):
            return self.client.execute("courses.todos", {})["pid"]

        with ThreadPoolExecutor(max_workers=4) as executor:
            self.assertEqual(len(set(executor.map(query, range(4)))), 1)

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg not installed")
    def test_daemon_and_real_ffmpeg_continue_after_frontend_wait_timeout(self):
        root = Path(self.runtime_temporary.name)
        source, target = root / "source.wav", root / "download.wav"
        with wave.open(str(source), "wb") as audio:
            audio.setnchannels(1)
            audio.setsampwidth(2)
            audio.setframerate(8000)
            audio.writeframes(b"\x00\x00" * 8000)
        body = source.read_bytes()
        requested, release = threading.Event(), threading.Event()

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                requested.set()
                release.wait(10)
                self.send_response(200)
                self.send_header("Content-Type", "audio/wav")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}/source.wav?token=private"
            with patch.dict(os.environ, {"ZJU_TEST_PLAYBACK_URL": url}):
                self._start_fake()
                result = self.client.execute(
                    "classroom.audio.download",
                    {"sub_id": "42", "course_id": "1", "out": str(target)},
                    wait=True,
                    wait_timeout=0.01,
                )
            self.assertTrue(result["wait_timed_out"])
            self.assertTrue(requested.wait(5), "daemon did not start ffmpeg")
            self.assertFalse(target.exists())
            release.set()
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                task = self.client.call(
                    {
                        "command": "task.get",
                        "parameters": {"task_id": result["task_id"]},
                    }
                )
                if task["state"] in {"succeeded", "failed"}:
                    break
                time.sleep(0.05)
            self.assertEqual(task["state"], "succeeded", task)
            with wave.open(str(target), "rb") as audio:
                self.assertEqual(audio.getnframes(), 8000)
        finally:
            release.set()
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

    def test_scheduled_round_persists_across_foreground_restart(self):
        self._start_fake()

        def control(name, **parameters):
            return self.client.call(
                {
                    "command": name,
                    "parameters": parameters,
                }
            )

        schedule_id = control(
            "schedule.create",
            command="courses.todos",
            parameters={},
            interval=0.1,
            enabled=True,
        )
        deadline = time.monotonic() + 5
        rows = []
        while time.monotonic() < deadline:
            rows = control(
                "task.list",
                command="courses.todos",
                state="succeeded",
            )
            if rows:
                break
            time.sleep(0.05)
        self.assertTrue(rows)
        task_id = rows[0]["id"]
        control("schedule.disable", schedule_id=schedule_id)
        self._restart_fake()
        self.assertEqual(
            control("task.get", task_id=task_id)["state"],
            "succeeded",
        )
        self.assertFalse(
            control("schedule.get", schedule_id=schedule_id)["enabled"]
        )

    def test_autosign_state_survives_foreground_restart(self):
        self._start_fake()

        def sign(command, parameters=None):
            parameters = parameters or {}
            if command in {"status", "list", "history", "stop"}:
                return self.client.call(
                    {
                        "command": "courses.autosign." + command,
                        "parameters": parameters,
                    }
                )
            return self.client.execute(
                "courses.autosign." + command, parameters)

        self.assertFalse(sign("status")["enabled"])
        self.assertTrue(
            sign(
                "start",
                {"config": {"interval": 1000, "desktop": False}},
            )["enabled"]
        )
        self._restart_fake()
        self.assertTrue(sign("status")["enabled"])
        self.assertFalse(sign("stop")["enabled"])

    def test_command_request_does_not_require_username(self):
        self._start_fake()
        result = self.client.call(
            {
                "command": "courses.todos",
                "parameters": {},
            }
        )
        self.assertIn("pid", result)

    def test_unsigned_local_request_is_accepted(self):
        self._start_fake()
        connection = HTTPConnection("127.0.0.1", self.client.port, timeout=5)
        try:
            connection.request(
                "POST",
                "/rpc",
                b'{"command":"daemon.status"}',
                {"Content-Type": "application/json"},
            )
            response = connection.getresponse()
            self.assertEqual(response.status, 200)
            self.assertIn(b'"running"', response.read())
        finally:
            connection.close()

    def test_action_field_is_no_longer_accepted(self):
        self._start_fake()
        connection = HTTPConnection("127.0.0.1", self.client.port, timeout=5)
        try:
            connection.request(
                "POST",
                "/rpc",
                b'{"action":"daemon.status"}',
                {"Content-Type": "application/json"},
            )
            response = connection.getresponse()
            self.assertEqual(response.status, 400)
            self.assertEqual(json.loads(response.read())["error"], "InputError")
        finally:
            connection.close()

    def test_production_foreground_entry_runs_without_login(self):
        program = (
            "from zju_cli.backend.server import serve; "
            "from zju_cli.shared.config import Settings; "
            "serve(Settings("
            f"{self.settings.username!r}, {self.settings.password!r}, "
            "timeout_seconds=2"
            "), handle_signals=True)"
        )
        process = subprocess.Popen(
            [sys.executable, "-c", program],
            **self._popen_kwargs(),
        )
        self.processes.append(process)
        self._wait_started(process)
        self.assertTrue(self.client.status()["running"])
        self.assertEqual(set(self.client.status()), {"running", "accepting"})
        self._stop_process(process)
        self.assertEqual(process.returncode, 0)
        self.assertFalse(self.client.status()["running"])


if __name__ == "__main__":
    unittest.main()
