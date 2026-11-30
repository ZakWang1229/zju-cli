"""Course and homework business operations."""
from pathlib import Path
import uuid
from urllib.parse import urlsplit

import httpx

from zju_cli.shared.errors import (
    LocalFileError,
    RemoteError,
    SessionExpired,
)

from .adapter import (
    CoursesHttpClient,
    TODO_TYPES,
    identifier,
    required_list,
    shanghai_date,
)


class HomeworkAdapter:
    def __init__(self, session):
        self.http = CoursesHttpClient(session)

    def reserve_upload(self, name, size):
        status, reserve = self.http.json(
            "/api/uploads",
            method="POST",
            body={
                "name": name,
                "size": size,
                "parent_type": "submission_upload",
                "parent_id": 0,
                "is_scorm": False,
                "embed_material_type": "",
            },
        )
        if (
            status != 201
            or not reserve.get("id")
            or not reserve.get("upload_url")
        ):
            raise RemoteError(
                "Placeholder upload failed or returned incomplete fields")
        return reserve

    def upload_content(self, reserve, name, content, timeout):
        url = reserve["upload_url"]
        if urlsplit(url).scheme != "https":
            raise RemoteError("Upload URL is not HTTPS")
        boundary = "zju-" + uuid.uuid4().hex
        filename = (
            name.replace('"', "_")
            .replace("\r", "_")
            .replace("\n", "_")
        )
        multipart = (
            f'--{boundary}\r\n'
            'Content-Disposition: form-data; name="file"; '
            f'filename="{filename}"\r\n'
            "Content-Type: application/octet-stream\r\n\r\n"
        ).encode("utf-8")
        multipart += content + f"\r\n--{boundary}--\r\n".encode()
        try:
            response = httpx.put(
                url,
                content=multipart,
                headers={
                    "Content-Type": (
                        "multipart/form-data; boundary=" + boundary
                    )
                },
                timeout=timeout,
                follow_redirects=False,
            )
            if not response.is_success:
                raise RemoteError(
                    "Attachment upload failed "
                    f"(HTTP {response.status_code})"
                )
        except httpx.HTTPError as exc:
            raise RemoteError("Attachment upload failed") from exc

    def submit(self, activity_id, upload_id, comment):
        return self.http.json(
            f"/api/course/activities/{activity_id}/submissions",
            method="POST",
            body={
                "uploads": [upload_id],
                "comment": comment,
                "slides": [],
                "is_draft": False,
            },
        )

    def activity(self, activity_id):
        return self.http.json(
            f"/api/activities/{activity_id}")[1]

    def retract(self, submission_id):
        return self.http.json(
            f"/api/submissions/{submission_id}/retract",
            method="PUT",
            body={},
        )

    def _json(self, *args, **kwargs):
        return self.http.json(*args, **kwargs)

    def _paged(self, *args, **kwargs):
        return self.http.paged(*args, **kwargs)

    def _read(self, operation):
        return operation(self.http.session)

    def user_id(self, session, course_id):
        _, data = self._json(
            f"/api/course/{course_id}/activity-reads-for-user",
        )
        rows = required_list(data, "activity_reads")
        user_id = (
            rows[0].get("created_for_id")
            or rows[0].get("created_by_id")
            if rows else None
        )
        if not user_id:
            raise RemoteError("Unable to resolve the current user ID")
        return user_id

    def submission(self, session, activity_id, user_id):
        _, data = self._json(
            f"/api/activities/{activity_id}/students/"
            f"{user_id}/submission_list",
        )
        rows = required_list(data, "list")
        return rows[0] if rows else None

    def homework(self, course_id, include_submission=True):
        course_id = identifier(course_id)

        def fetch(session):
            activities = self._paged(
                f"/api/courses/{course_id}/homework-activities",
                "homework_activities",
            )
            warnings = []
            user_id = None
            if include_submission and activities:
                try:
                    user_id = self.user_id(session, course_id)
                except SessionExpired:
                    raise
                except RemoteError:
                    warnings.append(
                        "Current user ID could not be resolved; "
                        "submission details were not loaded"
                    )
            homeworks = []
            for activity in activities:
                item = {
                    "activity_id": activity.get("id"),
                    "title": activity.get("title") or "",
                    "type": TODO_TYPES.get(
                        activity.get("type"),
                        activity.get("type") or "",
                    ),
                    "deadline": shanghai_date(
                        activity.get("end_time")
                        or activity.get("deadline")
                    ),
                    "end_time_utc": (
                        activity.get("end_time")
                        or activity.get("deadline")
                    ),
                    "is_ended": bool(activity.get("is_closed")),
                    "in_progress": bool(activity.get("is_in_progress")),
                    "submitted": bool(activity.get("submitted")),
                    "allow_retract": bool(
                        (activity.get("data") or {}).get("allow_retract")
                    ),
                    "weight_percent": activity.get("score_percentage"),
                    "score": None,
                }
                if user_id:
                    try:
                        submission = self.submission(
                            session, activity["id"], user_id)
                        if submission:
                            final_score = submission.get("final_score")
                            item["score"] = (
                                final_score
                                if final_score is not None
                                else submission.get("score")
                            )
                            item["submission"] = (
                                self.submission_summary(submission))
                    except SessionExpired:
                        raise
                    except RemoteError:
                        warnings.append(
                            "Failed to load submission details for "
                            f"assignment {activity.get('id')}"
                        )
                homeworks.append(item)
            result = {
                "course_id": (
                    int(course_id)
                    if course_id.isdigit() else course_id
                ),
                "count": len(homeworks),
                "homeworks": homeworks,
            }
            if warnings:
                result["warnings"] = warnings
            return result

        return self._read(fetch)

    @staticmethod
    def submission_summary(submission):
        return {
            "submission_id": submission.get("id"),
            "is_draft": submission.get("is_draft"),
            "can_retract": submission.get("can_retract"),
            "submitted_at": submission.get("submitted_at"),
            "files": [
                upload.get("name")
                for upload in submission.get("uploads") or []
            ],
            "score": submission.get("score"),
            "final_score": submission.get("final_score"),
            "rubric_score": submission.get("rubric_score"),
            "graded_at": submission.get("score_at"),
            "instructor_comment": (
                submission.get("instructor_comment") or ""
            ),
        }


class HomeworkService:
    def __init__(self, settings, *, read, session, on_progress=None):
        self.settings = settings
        self._read = read
        self._session = session
        self.on_progress = on_progress or (lambda message: None)

    def homework(self, course_id, include_submission=True):
        course_id = identifier(course_id)
        return self._read(
            lambda session: HomeworkAdapter(session).homework(
                course_id, include_submission))

    @staticmethod
    def _submission_summary(submission):
        return HomeworkAdapter.submission_summary(submission)

    def submit(self, activity_id, file_path, comment=""):
        activity_id = identifier(activity_id)
        source = Path(file_path).expanduser().absolute()
        try:
            content = source.read_bytes()
        except OSError as exc:
            raise LocalFileError(
                f"Cannot read submission file: {source}") from exc
        session = self._session()
        self.on_progress("预留上传文件 …")
        adapter = HomeworkAdapter(session)
        reserve = adapter.reserve_upload(source.name, len(content))
        self.on_progress(f"上传 {source.name}（{len(content)} bytes） …")
        adapter.upload_content(
            reserve,
            source.name,
            content,
            getattr(session, "timeout", self.settings.timeout_seconds),
        )
        self.on_progress("提交作业 …")
        try:
            _, submitted = adapter.submit(
                activity_id, reserve["id"], comment)
        except (RemoteError, SessionExpired) as exc:
            raise RemoteError(
                "Submission was not confirmed; "
                "check the assignment state before retrying"
            ) from exc
        result = {
            "ok": True,
            "activity_id": activity_id,
            "file": source.name,
            "upload_id": reserve["id"],
            "message": submitted.get("message") or "Submitted",
        }
        try:
            user_id = reserve.get("created_by_id")
            if not user_id:
                raise RemoteError("Upload response is missing the user ID")
            submission = HomeworkAdapter(session).submission(
                session, activity_id, user_id)
            if not submission:
                raise RemoteError("Submission list is empty")
            result["submission"] = self._submission_summary(submission)
        except (RemoteError, SessionExpired):
            result["warnings"] = [
                "Submission succeeded but verification failed; "
                "check the assignment state"
            ]
        return result

    def retract(self, activity_id):
        activity_id = identifier(activity_id)

        def fetch(session):
            adapter = HomeworkAdapter(session)
            activity = adapter.activity(activity_id)
            course_id = activity.get("course_id")
            if not course_id:
                raise RemoteError(
                    "Assignment API did not return a course ID")
            user_id = adapter.user_id(session, course_id)
            return (
                session,
                activity,
                adapter.submission(session, activity_id, user_id),
            )

        session, activity, submission = self._read(fetch)
        if not submission:
            return {
                "ok": False,
                "activity_id": activity_id,
                "message": "Assignment has no submission",
            }
        if submission.get("is_draft"):
            return {
                "ok": True,
                "activity_id": activity_id,
                "submission_id": submission["id"],
                "message": "Already a draft",
            }
        if (
            submission.get("can_retract") is False
            or (activity.get("data") or {}).get("allow_retract") is False
        ):
            return {
                "ok": False,
                "activity_id": activity_id,
                "submission_id": submission["id"],
                "message": "Assignment cannot be retracted",
            }
        try:
            _, result = HomeworkAdapter(session).retract(submission["id"])
        except (RemoteError, SessionExpired) as exc:
            raise RemoteError(
                "Retraction was not confirmed; "
                "check the assignment state"
            ) from exc
        return {
            "ok": True,
            "activity_id": activity_id,
            "submission_id": submission["id"],
            "message": result.get("message") or "Retracted to draft",
        }
