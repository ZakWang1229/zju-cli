"""Shared Courses HTTP session and low-level protocol helpers."""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import os
from pathlib import Path
import re
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit

from zju_cli.shared.errors import (
    AuthenticationError,
    BusyError,
    InputError,
    LocalFileError,
    RemoteError,
    SessionExpired,
)

logger = logging.getLogger(__name__)
COURSES = "https://courses.zju.edu.cn"
SHANGHAI = timezone(timedelta(hours=8))
TODO_TYPES = {
    "homework": "作业",
    "exam": "考试",
    "quiz": "测验",
    "survey": "问卷",
}


def _login_courses_session(session):
    try:
        _, _, final_url = session.request(COURSES + "/login")
    except HTTPError as exc:
        if exc.code == 401:
            raise SessionExpired(
                "Courses login did not complete") from exc
        raise RemoteError(
            f"Courses login failed (HTTP {exc.code})") from exc
    except (URLError, HTTPException) as exc:
        raise RemoteError(
            "Courses login failed due to a network error") from exc
    if _is_login_redirect(final_url):
        raise SessionExpired("Courses login did not complete")
    if urlsplit(final_url).hostname != urlsplit(COURSES).hostname:
        raise AuthenticationError(
            "Courses login returned an unexpected page")
    return session


def identifier(value) -> str:
    if value is None or value == "":
        raise InputError("Missing ID")
    text = str(value)
    if not re.fullmatch(r"[A-Za-z0-9_-]+", text):
        raise InputError(
            "ID may only contain letters, digits, underscores, and hyphens")
    return text


def required_list(value: dict, key: str) -> list:
    rows = value.get(key)
    if not isinstance(rows, list) or any(
        not isinstance(row, dict) for row in rows
    ):
        raise RemoteError(
            f"Invalid API response: missing valid {key} list")
    return rows


def _is_login_redirect(url: str) -> bool:
    parsed = urlsplit(url)
    return (
        parsed.hostname == "zjuam.zju.edu.cn"
        and parsed.path == "/cas/login"
    )


def _raise_http_error(exc: HTTPError, message: str):
    if exc.code == 401 or _is_login_redirect(exc.geturl()):
        raise SessionExpired("Session expired") from exc
    raise RemoteError(f"{message} (HTTP {exc.code})") from exc


def _json_request(session, url, **kwargs):
    try:
        status, value, final_url = session.json(url, **kwargs)
    except HTTPError as exc:
        _raise_http_error(exc, "Request failed")
    except (URLError, HTTPException) as exc:
        raise RemoteError(
            "Network request failed or timed out") from exc
    if _is_login_redirect(final_url):
        raise SessionExpired("Session expired")
    return status, value


def _download_file(session, url, stream, *, check=None):
    try:
        count, final_url = session.download(url, stream, check=check)
    except HTTPError as exc:
        _raise_http_error(exc, "Attachment download failed")
    except (URLError, HTTPException) as exc:
        raise RemoteError("Attachment download failed") from exc
    except OSError as exc:
        raise LocalFileError(
            "Attachment cannot be written to the local file") from exc
    if _is_login_redirect(final_url):
        raise SessionExpired("Session expired")
    return count


def shanghai_date(value) -> str | None:
    if value is None or value == "":
        return None
    try:
        if isinstance(value, str) and not value.isdigit():
            instant = datetime.fromisoformat(
                value.replace("Z", "+00:00"))
            if instant.tzinfo is None:
                instant = instant.replace(tzinfo=timezone.utc)
        else:
            instant = datetime.fromtimestamp(
                float(value), timezone.utc)
        return instant.astimezone(SHANGHAI).date().isoformat()
    except (TypeError, ValueError, OverflowError):
        return None


def safe_name(name):
    name = re.sub(
        r'[<>:"/\\|?*\x00-\x1f]', "_", str(name)).strip(" .")
    return name[:160].rstrip(" .") or "file"


def digest(path):
    value = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            value.update(chunk)
    return value.hexdigest()


@contextmanager
def course_lock(directory):
    directory.mkdir(parents=True, exist_ok=True)
    lock = (directory / ".materials.lock").open("a+b")
    try:
        if os.name == "nt":
            import msvcrt
            if os.fstat(lock.fileno()).st_size == 0:
                lock.write(b"0")
                lock.flush()
            lock.seek(0)
            try:
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise BusyError(
                    "This course directory is already being "
                    "downloaded or synced"
                ) from exc
        else:
            import fcntl
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise BusyError(
                    "This course directory is already being "
                    "downloaded or synced"
                ) from exc
        yield
    finally:
        lock.close()


class CoursesHttpClient:
    """Shared Courses request and pagination primitives."""

    def __init__(self, session):
        self.session = session

    def json(self, path, *, method="GET", body=None):
        return _json_request(
            self.session,
            COURSES + path,
            method=method,
            body=body,
            headers={"X-Requested-With": "XMLHttpRequest"},
        )

    def paged(self, path, key):
        result = []
        for page in range(1, 1001):
            separator = "&" if "?" in path else "?"
            _, data = self.json(
                f"{path}{separator}page={page}&page_size=50")
            rows = required_list(data, key)
            result.extend(rows)
            try:
                pages = int(data.get("pages") or 1)
            except (TypeError, ValueError) as exc:
                raise RemoteError(
                    "Invalid pagination metadata in list response"
                ) from exc
            if not rows or page >= pages:
                return result
        raise RemoteError(
            "Pagination exceeded 1000 pages; stopped reading")


class CoursesAdapter:
    def __init__(self, session):
        self.http = CoursesHttpClient(session)

    def todos(self):
        _, data = self.http.json("/api/todos?no-intercept=true")
        key = "todo_list" if "todo_list" in data else "todoList"
        todos = [
            {
                "id": row.get("id"),
                "course_name": row.get("course_name") or "",
                "course_code": row.get("course_code") or "",
                "title": row.get("title") or "",
                "type": TODO_TYPES.get(
                    row.get("type"), row.get("type") or "待办"),
                "deadline": shanghai_date(row.get("end_time")),
                "end_time_utc": row.get("end_time"),
            }
            for row in required_list(data, key)
        ]
        todos.sort(
            key=lambda row: row["deadline"] or "9999-12-31")
        return {"count": len(todos), "todos": todos}

    def courses(self, keyword="", statuses=None):
        statuses = statuses or ["ongoing", "notStarted", "ended"]
        if not set(statuses) <= {"ongoing", "notStarted", "ended"}:
            raise InputError("Invalid course status")
        condition = json.dumps(
            {"status": statuses, "keyword": keyword or ""},
            ensure_ascii=False,
            separators=(",", ":"),
        )
        rows = self.http.paged(
            "/api/my-courses?conditions=" + quote(condition, safe=""),
            "courses",
        )
        courses = [
            {
                "id": row.get("id"),
                "name": row.get("name") or "",
                "course_code": row.get("course_code") or "",
                "academic_year": (
                    row.get("academic_year") or {}
                ).get("name", ""),
                "semester": (
                    row.get("semester") or {}
                ).get("name", ""),
                "department": (
                    row.get("department") or {}
                ).get("name", ""),
                "teachers": "、".join(
                    teacher.get("name") or ""
                    for teacher in row.get("instructors") or []
                ),
                "class": (
                    row.get("course_attributes") or {}
                ).get("teaching_class_name") or "",
                "study_completeness": row.get("study_completeness"),
            }
            for row in rows
        ]
        return {"count": len(courses), "courses": courses}
