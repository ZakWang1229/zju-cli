from concurrent.futures import ThreadPoolExecutor
import tempfile
import threading
import unittest
import time
import shutil
import subprocess
from http.cookiejar import Cookie, CookieJar
from pathlib import Path
from urllib.parse import quote
from unittest.mock import Mock, patch

from zju_cli.backend.daemon import Daemon
from zju_cli.backend.modules.courses import CoursesAdapter
from zju_cli.shared.config import Settings
from zju_cli.shared.errors import BusyError, SessionExpired
from zju_cli.backend.modules.classroom import extract_audio


class FakeSession:
    def __init__(self, timeout=30):
        self.timeout = timeout
        self.cookies = CookieJar()
        self.cookies.set_cookie(Cookie(
            0, "JWTUser", quote('{"sub":"user-1"}'), None, False,
            ".zju.edu.cn", True, True, "/", True, True, None, True,
            None, None, {},
        ))

    def clone(self, timeout=None):
        copy = type(self)(self.timeout if timeout is None else timeout)
        for cookie in self.cookies:
            copy.cookies.set_cookie(cookie)
        return copy

    def request(self, url, **kwargs):
        return 200, b"", url

    def json(self, url, **kwargs):
        return 200, {}, url

    def close(self):
        self.cookies.clear()


class FakeAuth:
    def new_session(self, timeout=None):
        return FakeSession(timeout)

    def status(self):
        return {"authenticated": True}

    def close(self):
        pass


def make_daemon(temporary):
    return Daemon(
        Settings("one", "secret"),
        auth=FakeAuth(),
        state_dir=Path(temporary) / "state",
    )


def run_task(app, command, parameters):
    task_id = app.tasks.submit_request(command, parameters)
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        task = app.tasks.get(task_id)
        if task["state"] in {"succeeded", "failed", "cancelled", "interrupted"}:
            break
        time.sleep(0.01)
    if task["state"] != "succeeded":
        raise AssertionError(task)
    return task["result"]


class DaemonIntegrationTests(unittest.TestCase):
    def test_courses_threads_share_login_and_refresh_expired_seed_once(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        with patch("zju_cli.backend.daemon.discover_plugins", return_value=[]):
            app = make_daemon(directory)
        self.addCleanup(app.close)
        courses = app.courses
        attempted = threading.Barrier(2, timeout=3)

        def request():
            seen = []

            def read(session):
                seen.append(session)
                if len(seen) == 1:
                    attempted.wait()
                    raise SessionExpired("expired Courses session")
                return seen

            return courses._read(read)

        with patch.object(
            courses, "_open_session", wraps=courses._open_session,
        ) as login, ThreadPoolExecutor(max_workers=2) as executor:
            requests = [executor.submit(request) for _ in range(2)]
            first, second = [request.result(timeout=5) for request in requests]

        self.assertEqual(login.call_count, 1)
        self.assertEqual(len({id(session.cookies) for session in first + second}), 4)

    def test_audio_conflict_preserves_target_and_allows_export(self):
        with tempfile.TemporaryDirectory() as temporary:
            app = make_daemon(temporary)
            target = Path(temporary) / "output.wav"
            def audio(sub_id, course_id, source, **kwargs):
                target.write_bytes(b"existing")
                source.write_bytes(b"complete-audio")
                return {"ok": True, "bytes": 14, "out_path": str(source)}
            app.classroom.service.audio = audio
            try:
                task_id = app.tasks.submit_request("classroom.audio.download", {"sub_id": "42", "course_id": "1",
                    "out": str(target)})
                deadline = time.monotonic() + 3
                while time.monotonic() < deadline:
                    row = app.tasks.get(task_id)
                    if row["state"] in {"succeeded", "failed"}:
                        break
                    time.sleep(0.01)
                self.assertEqual(row["state"], "succeeded", row)
                self.assertIn("output_error", row["result"])
                self.assertEqual(target.read_bytes(), b"existing")
                exported = Path(temporary) / "recovered.wav"
                result = run_task(
                    app,
                    "classroom.audio.export",
                    {"source_task_id": task_id, "out": str(exported)})
                self.assertEqual(exported.read_bytes(), b"complete-audio")
                self.assertEqual(result["out_path"], str(exported))
                self.assertNotIn("output_error", result)
            finally:
                app.close()

    def test_cancelling_audio_during_extraction_does_not_export(self):
        with tempfile.TemporaryDirectory() as temporary:
            app = make_daemon(temporary)
            entered, release = threading.Event(), threading.Event()
            target = Path(temporary) / "output.wav"
            def audio(sub_id, course_id, source, **kwargs):
                entered.set()
                release.wait(3)
                kwargs["should_stop"]()
                source.write_bytes(b"complete-audio")
                return {"ok": True, "bytes": 14}
            app.classroom.service.audio = audio
            try:
                task_id = app.tasks.submit_request("classroom.audio.download", {"sub_id": "42", "course_id": "1",
                    "out": str(target)})
                self.assertTrue(entered.wait(3))
                app.tasks.cancel(task_id)
                release.set()
                deadline = time.monotonic() + 3
                while time.monotonic() < deadline:
                    row = app.tasks.get(task_id)
                    if row["state"] == "cancelled":
                        break
                    time.sleep(0.01)
                self.assertEqual(row["state"], "cancelled")
                self.assertFalse(target.exists())
            finally:
                release.set()
                app.close()

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg not installed")
    def test_stop_reaps_real_ffmpeg_and_pauses_download(self):
        started = threading.Event()
        children = []
        real_popen = subprocess.Popen
        def spawn(arguments, **kwargs):
            # Replace only input discovery with an infinite local test signal.
            command = [arguments[0], "-nostdin", "-hide_banner", "-loglevel", "error",
                "-re", "-f", "lavfi", "-i", "sine=frequency=440", "-progress", "pipe:1", "-f", "null", "-"]
            child = real_popen(command, **kwargs)
            children.append(child)
            started.set()
            return child
        with tempfile.TemporaryDirectory() as temporary:
            with patch.object(
                CoursesAdapter, "todos", return_value={"count": 0}):
                app = make_daemon(temporary)
                app.classroom.service.audio = lambda sub_id, course_id, target, **kwargs: extract_audio(
                    "unused-local-input", target, should_stop=kwargs["should_stop"],
                    on_media_progress=kwargs["on_media_progress"])
                try:
                    with patch(
                        "zju_cli.backend.modules.classroom.subprocess.Popen",
                        side_effect=spawn,
                    ):
                        task_id = app.tasks.submit_request("classroom.audio.download", {"sub_id": "42", "course_id": "1",
                            "out": str(Path(temporary) / "audio.wav"), "overwrite": False,
                            "ffmpeg_bin": "ffmpeg", "timeout": None})
                        self.assertTrue(started.wait(3))
                        self.assertIsNone(children[0].poll())
                        self.assertEqual(run_task(app, "courses.todos", {}),
                                         {"count": 0})
                        app.close()
                    self.assertIsNotNone(children[0].poll())
                    task = app.tasks.get(task_id)
                    self.assertEqual(task["state"], "interrupted")
                finally:
                    app.close()
                    for child in children:
                        if child.poll() is None:
                            child.terminate()
                            child.wait(timeout=5)

    def test_audio_creation_execution_and_persistence_through_app(self):
        with tempfile.TemporaryDirectory() as temporary:
            app = make_daemon(temporary)
            def audio(sub_id, course_id, target, **kwargs):
                kwargs["on_media_progress"]({"media_position": "00:00:01"})
                target.write_bytes(b"complete-audio")
                return {"ok": True, "bytes": 14, "sub_id": sub_id, "course_id": course_id}
            app.classroom.service.audio = audio
            target = Path(temporary) / "output.wav"
            try:
                task_id = app.tasks.submit_request("classroom.audio.download", {"sub_id": "42", "course_id": "1",
                    "out": str(target), "overwrite": False, "ffmpeg_bin": "ffmpeg", "timeout": None})
                deadline = time.monotonic() + 3
                while time.monotonic() < deadline:
                    job = app.tasks.get(task_id)
                    if job["state"] in {"succeeded", "failed"}:
                        break
                    time.sleep(0.01)
                self.assertEqual(job["state"], "succeeded", job)
                self.assertEqual(target.read_bytes(), b"complete-audio")
                self.assertEqual(job["command"], "classroom.audio.download")
                self.assertEqual(job["version"], 1)
                self.assertEqual(job["recovery"]["audio"]["bytes"], 14)
                self.assertNotIn(b"secret", (Path(temporary) / "state" / "tasks.sqlite3").read_bytes())
                target.unlink()
                app.tasks._update(task_id, state="interrupted")
                with patch.object(app.classroom.service, "audio", side_effect=AssertionError("must reuse complete audio")):
                    app.tasks.resume(task_id)
                    deadline = time.monotonic() + 3
                    while time.monotonic() < deadline:
                        resumed = app.tasks.get(task_id)
                        if resumed["state"] in {"succeeded", "failed"}:
                            break
                        time.sleep(0.01)
                    self.assertEqual(resumed["state"], "succeeded", resumed)
                    self.assertEqual(target.read_bytes(), b"complete-audio")
            finally:
                app.close()

    def test_slow_business_does_not_hold_status_lock_and_stop_waits(self):
        entered, release = threading.Event(), threading.Event()
        with tempfile.TemporaryDirectory() as temporary:
            def todos(_self):
                entered.set()
                release.wait(5)
                return {"count": 0}
            with patch.object(CoursesAdapter, "todos", new=todos):
                app = make_daemon(temporary)
                task_id = app.tasks.submit_request(
                    "courses.todos", {})
                try:
                    self.assertTrue(entered.wait(2))
                    self.assertTrue(app.status()["accepting"])
                    app.begin_stop()
                    self.assertFalse(app.status()["accepting"])
                    with self.assertRaises(BusyError):
                        app.tasks.submit_request("courses.todos", {})
                finally:
                    release.set()
                    app.close()
                self.assertEqual(
                    app.tasks.get(task_id)["state"], "cancelled")
