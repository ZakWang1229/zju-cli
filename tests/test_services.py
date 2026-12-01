import io
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

from zju_cli.shared.config import Settings
from zju_cli.shared.errors import InputError, LocalFileError, RemoteError, SessionExpired
from zju_cli.shared.storage import staged_output
from zju_cli.backend.modules.courses import (
    HomeworkAdapter,
    HomeworkService,
    shanghai_date,
)
from zju_cli.backend.modules.courses.module import list_courses, todos
from zju_cli.backend.modules.classroom import ClassroomService


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.session = Mock()
        settings = Settings("student", "secret")
        self.courses = HomeworkService(settings, read=lambda operation: operation(self.session),
                                      session=lambda: self.session, on_progress=lambda message: None)
        self.site = type("Site", (), {
            "_read": lambda _self, operation: operation(self.session),
        })()
        self.classroom = ClassroomService(settings, read=lambda operation: operation((self.session, "user-1")),
                                          on_progress=lambda message: None)

    def test_deadline_uses_shanghai_timezone(self):
        self.assertEqual(shanghai_date("2026-10-03T20:00:00Z"), "2026-10-04")
        self.assertEqual(shanghai_date("2026-10-04T01:00:00+08:00"), "2026-10-04")
        self.assertIsNone(shanghai_date("invalid"))

    def test_platform_read_errors_propagate_to_module_boundary(self):
        self.session.json.side_effect = RemoteError("timeout")
        with self.assertRaises(RemoteError):
            todos(self.site)

    def test_session_expiry_is_visible_to_module_for_one_refresh(self):
        self.session.json.side_effect = SessionExpired("expired")
        with self.assertRaises(SessionExpired):
            todos(self.site)

    def test_business_json_maps_401_and_403(self):
        for code, expected in ((401, SessionExpired), (403, RemoteError)):
            with self.subTest(code=code):
                self.session.json.side_effect = HTTPError(
                    "https://courses.zju.edu.cn/api/todos",
                    code,
                    "error",
                    {},
                    io.BytesIO(),
                )
                with self.assertRaises(expected):
                    todos(self.site)

    def test_business_json_detects_cas_login_redirect(self):
        self.session.json.return_value = (
            200,
            {"todo_list": []},
            "https://zjuam.zju.edu.cn/cas/login",
        )
        with self.assertRaises(SessionExpired):
            todos(self.site)

    def test_classroom_detects_cas_login_redirect(self):
        self.session.json.return_value = (
            200,
            {"result": {"list": []}},
            "https://zjuam.zju.edu.cn/cas/login",
        )
        with self.assertRaises(SessionExpired):
            self.classroom.schedule("2026-10-04")

    def test_courses_pagination_keeps_all_pages(self):
        final = "https://courses.zju.edu.cn/api/result"
        self.session.json.side_effect = [(200, {"courses": [{"id": 1}], "pages": 2}, final),
                                         (200, {"courses": [{"id": 2}], "pages": 2}, final)]
        value = list_courses(self.site, "数学", ["ongoing"])
        self.assertEqual([row["id"] for row in value["courses"]], [1, 2])
        query = parse_qs(urlsplit(self.session.json.call_args_list[0].args[0]).query)
        self.assertEqual(json.loads(query["conditions"][0])["keyword"], "数学")

    def test_invalid_date_fails_before_login(self):
        for start, end in [("20261004", None), ("2026-02-30", None), ("2026-10-04", "2026-10-11"),
                           ("2026-10-04", "2026-10-03")]:
            with self.assertRaises(InputError):
                self.classroom.schedule(start, end)

    def test_api_error_is_not_an_empty_schedule(self):
        self.session.json.return_value = (
            200,
            {"code": 500, "msg": "error"},
            "https://yjapi.cmc.zju.edu.cn/result",
        )
        with self.assertRaises(RemoteError):
            self.classroom.schedule("2026-10-04")

    def test_homework_score_falls_back_when_final_null(self):
        final = "https://courses.zju.edu.cn/api/result"
        self.session.json.side_effect = [
            (200, {"homework_activities": [{"id": 42}], "pages": 1}, final),
            (200, {"activity_reads": [{"created_for_id": 7}]}, final),
            (200, {"list": [{"id": 100, "final_score": None, "score": 90}]}, final),
        ]
        self.assertEqual(self.courses.homework("1")["homeworks"][0]["score"], 90)

    def test_schedule_keeps_replay_metadata_without_transcript_field(self):
        self.session.json.return_value = (200, {"result": {"list": [{"course": [
            {"id": 42, "course_id": 1, "course_title": "lesson", "status_label": "回放",
             "start_at": 0, "end_at": 60}]}]}},
            "https://yjapi.cmc.zju.edu.cn/result")
        result = self.classroom.schedule("1970-01-01")
        self.assertEqual(result["count"], 1)
        self.assertEqual(result["courses"][0], {
            "sub_id": 42, "course_id": 1, "course_title": "lesson", "teacher_name": "",
            "room_name": "", "status_label": "回放", "start_at": "1970-01-01 08:00",
            "end_at": "1970-01-01 08:01"})

    def test_invalid_ids_fail_before_login(self):
        with self.assertRaises(InputError):
            self.courses.homework("../course")

    def test_publish_refuses_file_created_during_fetch(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "lesson.md"
            with self.assertRaises(LocalFileError):
                with staged_output(target, False) as temporary:
                    temporary.write_text("new")
                    target.write_text("original")
            self.assertEqual(target.read_text(), "original")
            self.assertEqual(list(Path(directory).iterdir()), [target])

    def test_submit_has_exactly_one_post_and_confirms(self):
        final = "https://courses.zju.edu.cn/api/result"
        self.session.json.side_effect = [
            (201, {"id": 10, "created_by_id": 7, "upload_url": "https://upload.example/file?token=secret"}, final),
            (200, {"message": "done"}, final),
            (200, {"list": [{"id": 100, "is_draft": False}]}, final),
        ]
        with tempfile.TemporaryDirectory() as directory, patch("zju_cli.backend.modules.courses.homework.httpx.put") as uploader:
            source = Path(directory) / "answer.txt"
            source.write_text("answer", encoding="utf-8")
            result = self.courses.submit("42", source)
            self.assertTrue(result["ok"])
            self.assertEqual(result["submission"]["submission_id"], 100)
            upload_call = uploader.call_args
            self.assertIn(b'answer\r\n--zju-', upload_call.kwargs["content"])
        posts = [call for call in self.session.json.call_args_list if call.kwargs.get("method") == "POST"]
        self.assertEqual(len(posts), 2)
        self.assertEqual(posts[1].kwargs["body"]["uploads"], [10])

    def test_signed_upload_rejects_redirect_without_leaking_url(self):
        response = Mock(is_success=False, status_code=307)
        with patch("zju_cli.backend.modules.courses.homework.httpx.put", return_value=response):
            with self.assertRaises(RemoteError) as raised:
                HomeworkAdapter(Mock()).upload_content(
                    {"upload_url": "https://storage.example/file?signature=secret"},
                    "answer.txt",
                    b"answer",
                    30,
                )
        self.assertIn("HTTP 307", str(raised.exception))
        self.assertNotIn("signature", str(raised.exception))

    def test_submit_timeout_never_replays_write(self):
        final = "https://courses.zju.edu.cn/api/result"
        self.session.json.side_effect = [
            (201, {"id": 10, "upload_url": "https://upload.example/file"}, final),
            RemoteError("timeout"),
        ]
        with tempfile.TemporaryDirectory() as directory, patch("zju_cli.backend.modules.courses.homework.httpx.put"):
            source = Path(directory) / "answer.txt"
            source.write_text("answer")
            with self.assertRaisesRegex(RemoteError, "check the assignment state"):
                self.courses.submit("42", source)
        self.assertEqual(self.session.json.call_count, 2)

    def test_retract_permission_refusal_sends_no_put(self):
        final = "https://courses.zju.edu.cn/api/result"
        self.session.json.side_effect = [
            (200, {"course_id": 1, "data": {"allow_retract": False}}, final),
            (200, {"activity_reads": [{"created_for_id": 7}]}, final),
            (200, {"list": [{"id": 100, "is_draft": False}]}, final),
        ]
        self.assertFalse(self.courses.retract("42")["ok"])
        self.assertTrue(all(call.kwargs.get("method") == "GET" for call in self.session.json.call_args_list))

    def test_retract_success(self):
        final = "https://courses.zju.edu.cn/api/result"
        self.session.json.side_effect = [
            (200, {"course_id": 1, "data": {"allow_retract": True}}, final),
            (200, {"activity_reads": [{"created_for_id": 7}]}, final),
            (200, {"list": [{"id": 100, "can_retract": True}]}, final),
            (200, {}, final),
        ]
        self.assertTrue(self.courses.retract("42")["ok"])
        self.assertEqual(self.session.json.call_args.kwargs["method"], "PUT")

    def test_replay_uses_player_details_and_preserves_cdn_signature(self):
        url = "https://vod.cmc.zju.edu.cn/pdefault/lesson.mp4?auth_key=cdn-signed"
        self.session.json.return_value = (200, {"code": 0, "data": {
            "tenant_code": "112", "content": {"save_playback": {"contents": url}}
        }}, "https://yjapi.cmc.zju.edu.cn/result")
        with patch("zju_cli.backend.modules.classroom.time.time", return_value=1700000000):
            result = self.classroom.playback_url("42", "1")
        signature = hashlib.md5(b"/pdefault/lesson.mp4user-11121700000000").hexdigest()
        self.assertEqual(result, url + "&t=user-1-1700000000-" + signature)
        requested = urlsplit(self.session.json.call_args.args[0])
        self.assertEqual(requested.path, "/courseapi/v3/portal-home-setting/get-sub-info")
        self.assertEqual(parse_qs(requested.query), {"course_id": ["1"], "sub_id": ["42"]})

    def test_replay_permission_failure_does_not_fall_back_to_storage_url(self):
        self.session.json.return_value = (200, {"code": 403, "data": None},
                                          "https://yjapi.cmc.zju.edu.cn/result")
        with self.assertRaises(RemoteError):
            self.classroom.playback_url("42", "1")
        self.session.json.assert_called_once()

    def test_failed_audio_preserves_existing_target(self):
        self.session.json.return_value = (200, {"code": 0, "data": {"tenant_code": "112",
            "content": json.dumps({"save_playback": {"contents": "https://video.example/file.mp4"}})}},
            "https://yjapi.cmc.zju.edu.cn/result")
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "lesson.m4a"
            target.write_bytes(b"notes")
            with patch("zju_cli.backend.modules.classroom.extract_audio", side_effect=LocalFileError("ffmpeg failed")):
                with self.assertRaises(LocalFileError):
                    self.classroom.audio("42", "1", target, overwrite=True)
            self.assertEqual(target.read_bytes(), b"notes")
            self.assertEqual(list(Path(directory).iterdir()), [target])

    def test_invalid_audio_timeout_fails_before_login(self):
        for value in (0, -1, float("nan")):
            with self.assertRaises(InputError):
                self.classroom.audio("42", "1", "lesson.m4a", timeout=value)
