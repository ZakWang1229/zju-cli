import os
import hashlib
import json
import logging
import math
import queue
import shutil
import subprocess
import tempfile
import time
import threading
import weakref
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import unquote, urlsplit

from zju_cli.shared.errors import (
    AuthenticationError,
    CancelledError,
    LocalFileError,
    RemoteError,
    SessionExpired,
)
from zju_cli.shared.storage import output_path, staged_output

logger = logging.getLogger(__name__)
TGMEDIA = "https://tgmedia.cmc.zju.edu.cn"
SCHEDULE_SCHEMA = {
    "start_date": (str, type(None)),
    "end_date": (str, type(None)),
}
AUDIO_DOWNLOAD_SCHEMA = {
    "sub_id": str,
    "course_id": str,
    "out": str,
    "overwrite": bool,
    "ffmpeg_bin": (str, type(None)),
    "timeout": (int, float, type(None)),
}
AUDIO_EXPORT_SCHEMA = {
    "source_task_id": str,
    "out": str,
    "overwrite": bool,
}


def _is_login_redirect(url):
    parsed = urlsplit(url)
    return (
        parsed.hostname == "zjuam.zju.edu.cn"
        and parsed.path == "/cas/login"
    )


def _login_cmc_session(session):
    try:
        _, _, final_url = session.request(TGMEDIA + "/")
    except HTTPError as exc:
        if exc.code == 401:
            raise SessionExpired("CMC login did not complete") from exc
        raise RemoteError(f"CMC login failed (HTTP {exc.code})") from exc
    except (URLError, HTTPException) as exc:
        raise RemoteError("CMC login failed due to a network error") from exc
    if _is_login_redirect(final_url):
        raise SessionExpired("CMC login did not complete")
    for cookie in session.cookies:
        if cookie.name != "JWTUser":
            continue
        try:
            info = json.loads(unquote(cookie.value))
            user_id = info.get("sub") or info.get("user_id") or info.get("id")
        except (ValueError, TypeError, AttributeError):
            continue
        if user_id:
            session.user_id = str(user_id)
            return session
    raise AuthenticationError("Login did not return JWTUser/user_id")


def _export_audio(source, target, *, overwrite=False, check_stop=None):
    target = output_path(target, overwrite)
    with staged_output(target, overwrite) as temporary:
        shutil.copyfile(source, temporary)
        if check_stop:
            check_stop()
    return target


class ClassroomModule:
    def __init__(self, daemon, config):
        self.daemon = daemon
        self.config = config
        self._lock = threading.Lock()
        self._session = None
        self._local = threading.local()
        self._sessions = weakref.WeakSet()
        self.initial_session = None
        self.service = ClassroomService(config, read=self._read)
        seed = getattr(daemon, "cas_seed", None)
        if seed is not None:
            initial = seed.clone(config.timeout_seconds)
            try:
                self.initial_session = _login_cmc_session(initial)
            except BaseException:
                initial.close()
                raise
            self._local.session = self.initial_session
            self._sessions.add(self.initial_session)
        daemon.command_registry.register(
            "schedule",
            self.schedule,
            parameters_schema=SCHEDULE_SCHEMA,
        )
        daemon.command_registry.register(
            "classroom.schedule",
            self.schedule,
            parameters_schema=SCHEDULE_SCHEMA,
        )
        daemon.tasks.register_task_handler(
            "classroom.audio.download", self.audio_download,
            mode="job", durable=True, resumable=True, version=1,
            parameters_schema=AUDIO_DOWNLOAD_SCHEMA)
        daemon.tasks.register_task_handler(
            "classroom.audio.export", self.audio_export,
            durable=True,
            parameters_schema=AUDIO_EXPORT_SCHEMA)

    def _open_session(self, timeout):
        for cas_refresh in (False, True):
            session = self.daemon.zjuam.new_session(timeout)
            try:
                return _login_cmc_session(session)
            except SessionExpired as exc:
                session.close()
                if cas_refresh:
                    raise AuthenticationError(
                        "CMC login remained unavailable after CAS refresh"
                    ) from exc
            except Exception:
                session.close()
                raise

    def _cmc_session(self, *, refresh=False):
        current = getattr(self._local, "session", None)
        if current is None or refresh:
            session = self._open_session(self.config.timeout_seconds)
            self._local.session = session
            with self._lock:
                self._sessions.add(session)
        session = self._local.session
        return session, session.user_id

    def _read(self, operation):
        try:
            return operation(self._cmc_session())
        except SessionExpired:
            return operation(self._cmc_session(refresh=True))

    def schedule(self, start_date=None, end_date=None):
        return self.service.schedule(start_date, end_date)

    def playback_url(self, sub_id, course_id, session=None):
        if session is not None:
            cmc = session if isinstance(session, tuple) else (session, getattr(session, "user_id", None))
            return playback_url(cmc, identifier(sub_id), identifier(course_id))
        return self.service.playback_url(sub_id, course_id)

    def audio_download(self, sub_id, course_id, out, *, overwrite=False,
                       ffmpeg_bin=None, timeout=None):
        context = self.daemon.task
        target = Path(out).expanduser().absolute()
        source = context.artifact_path("audio" + target.suffix.lower())
        metadata = (context.recovery or {}).get("audio")
        if metadata and (not isinstance(metadata, dict) or type(metadata.get("bytes")) is not int
                         or metadata["bytes"] <= 0 or not source.is_file() or source.stat().st_size != metadata["bytes"]):
            metadata = None
        if metadata is None:
            target = output_path(out, overwrite)
            context.report(stage="authenticating")
            metadata = self.service.audio(sub_id, course_id, source, overwrite=True,
                ffmpeg_bin=ffmpeg_bin, timeout=timeout,
                on_media_progress=lambda progress: context.report(stage="extracting", progress=progress),
                should_stop=context.should_stop, register_process=context.register_process,
                unregister_process=context.unregister_process)
            metadata["written"] = True
            context.checkpoint({"audio": metadata})
        context.report(stage="writing")
        context.check()
        from zju_cli.shared.errors import LocalFileError
        try:
            exported = _export_audio(source, target, overwrite=overwrite, check_stop=context.check)
            return {**metadata, "out_path": str(exported), "written": True}
        except LocalFileError:
            return {**metadata, "out_path": str(source), "written": True,
                    "requested_output_path": str(target),
                    "output_error": "Export conflicted or failed; the complete audio artifact was preserved",
                }

    def audio_export(self, source_task_id, out, overwrite=False):
        from zju_cli.shared.errors import InputError, LocalFileError
        task = self.daemon.tasks.get(source_task_id)
        if task["state"] != "succeeded" or task["command"] != "classroom.audio.download":
            raise InputError("Source task has no complete audio to export")
        metadata = task["result"]
        suffix = Path(task["parameters"]["out"]).suffix.lower()
        artifact_dir = task.get("artifact_dir") or (
            Path(task.get("artifact_root") or self.daemon.state_dir) / "tasks" / source_task_id)
        source = Path(artifact_dir) / ("audio" + suffix)
        if not source.is_file() or source.stat().st_size != metadata["bytes"]:
            raise LocalFileError("Task artifact is incomplete")
        if Path(out).suffix.lower() != suffix:
            raise InputError("Export must preserve the audio container extension")
        exported = _export_audio(source, out, overwrite=overwrite, check_stop=self.daemon.task.check_cancelled)
        result = {**metadata, "out_path": str(exported), "written": True}
        result.pop("output_error", None)
        result.pop("requested_output_path", None)
        return result

    def close(self):
        with self._lock:
            sessions = list(self._sessions)
            self._sessions.clear()
        for session in sessions:
            session.close()



import json
import re
from datetime import date, datetime, timedelta, timezone
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit

from zju_cli.shared.errors import InputError, RemoteError

YJAPI = "https://yjapi.cmc.zju.edu.cn"
SHANGHAI = timezone(timedelta(hours=8))


def identifier(value) -> str:
    if value is None or value == "":
        raise InputError("Missing ID")
    text = str(value)
    if not re.fullmatch(r"[A-Za-z0-9_-]+", text):
        raise InputError("ID may only contain letters, digits, underscores, and hyphens")
    return text


def required_list(value: dict, key: str) -> list:
    rows = value.get(key)
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise RemoteError(f"Invalid API response: missing valid {key} list")
    return rows


def validate_audio_timeout(timeout):
    if timeout is not None and (not math.isfinite(timeout) or timeout <= 0):
        raise InputError("Audio extraction timeout must be a finite positive number")


def _is_login_redirect(url: str) -> bool:
    parsed = urlsplit(url)
    return parsed.hostname == "zjuam.zju.edu.cn" and parsed.path == "/cas/login"


def _json_request(session, url, **kwargs):
    try:
        status, value, final_url = session.json(url, **kwargs)
    except HTTPError as exc:
        if exc.code == 401 or _is_login_redirect(exc.geturl()):
            raise SessionExpired("Session expired") from exc
        raise RemoteError(f"Request failed (HTTP {exc.code})") from exc
    except (URLError, HTTPException) as exc:
        raise RemoteError("Network request failed or timed out") from exc
    if _is_login_redirect(final_url):
        raise SessionExpired("Session expired")
    return status, value


def shanghai_time(value) -> str | None:
    if value is None or value == "":
        return None
    try:
        return datetime.fromtimestamp(float(value), SHANGHAI).strftime("%Y-%m-%d %H:%M")
    except (ValueError, TypeError, OverflowError):
        return None


class ClassroomService:
    def __init__(self, settings, *, read, on_progress=None):
        self.settings = settings
        self._read = read
        self.on_progress = on_progress or (lambda message: None)

    def schedule(self, start_date=None, end_date=None):
        try:
            for value in (start_date, end_date):
                if value is not None and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
                    raise ValueError
            start = date.fromisoformat(start_date) if start_date else datetime.now(SHANGHAI).date()
            end = date.fromisoformat(end_date) if end_date else start
        except ValueError as exc:
            raise InputError("Date must use valid YYYY-MM-DD format") from exc
        if not 0 <= (end - start).days <= 6:
            raise InputError("end_date must not precede date; a query covers at most 7 days")
        return self._read(lambda cmc: schedule(cmc, start, end))

    def playback_url(self, sub_id, course_id):
        sub_id, course_id = identifier(sub_id), identifier(course_id)
        return self._read(lambda cmc: playback_url(cmc, sub_id, course_id))

    def audio(self, sub_id, course_id, out_path, *, overwrite=False, ffmpeg_bin=None, timeout=None,
              on_media_progress=None, should_stop=None, register_process=None,
              unregister_process=None):
        sub_id, course_id = identifier(sub_id), identifier(course_id)
        validate_audio_timeout(timeout)
        target = output_path(out_path, overwrite)
        if target.suffix.lower() not in AUDIO_FORMATS:
            raise InputError("Audio output requires a valid extension; .m4a is recommended")
        video_url = self.playback_url(sub_id, course_id)
        self.on_progress("提取回放音频 …")
        with staged_output(target, overwrite) as temporary:
            extract_audio(video_url, temporary, binary=ffmpeg_bin or self.settings.ffmpeg_bin,
                          timeout=timeout, on_progress=self.on_progress,
                          on_media_progress=on_media_progress, should_stop=should_stop,
                          register_process=register_process, unregister_process=unregister_process)
            size = temporary.stat().st_size
        return {"ok": True, "sub_id": sub_id, "course_id": course_id, "out_path": str(target), "bytes": size}


def schedule(cmc, start, end):
    session, user_id = cmc
    query = urlencode({
        "user_id": user_id,
        "tenant_id": "112",
        "start_at": start.isoformat(),
        "end_at": end.isoformat(),
    })
    _, data = _json_request(
        session,
        YJAPI + "/courseapi/v2/schedule/get-week-schedules?" + query,
    )
    result = data.get("result")
    if not isinstance(result, dict):
        raise RemoteError("Schedule API did not return a valid result")
    courses = []
    for day in required_list(result, "list"):
        for row in required_list(day, "course"):
            courses.append({
                "sub_id": row.get("id"),
                "course_id": row.get("course_id"),
                "course_title": row.get("course_title") or "",
                "teacher_name": row.get("teacher_name") or "",
                "room_name": row.get("room_name") or "",
                "status_label": row.get("status_label") or "",
                "start_at": shanghai_time(row.get("start_at")),
                "end_at": shanghai_time(row.get("end_at")),
            })
    return {
        "range": str(start) if start == end else f"{start}~{end}",
        "count": len(courses),
        "courses": courses,
    }


def playback_url(cmc, sub_id, course_id):
    session, user_id = cmc
    # The catalogue contains storage URLs, not the CDN-authorized player URLs.
    _, data = _json_request(
        session,
        YJAPI + "/courseapi/v3/portal-home-setting/get-sub-info?"
        + urlencode({"course_id": course_id, "sub_id": sub_id}),
    )
    detail = data.get("data")
    if data.get("code") != 0 or not isinstance(detail, dict):
        raise RemoteError("Replay details are unavailable or access was denied")
    content = detail.get("content")
    if isinstance(content, str):
        try:
            content = json.loads(content)
        except ValueError as exc:
            raise RemoteError("Invalid replay content format") from exc
    if not isinstance(content, dict):
        raise RemoteError("No replay content is available for this lesson")
    url = (
        (content.get("save_playback") or {}).get("contents")
        or (content.get("playback") or {}).get("url")
    )
    if not isinstance(url, str) or urlsplit(url).scheme not in {"http", "https"}:
        raise RemoteError("No valid replay URL is available for this lesson")
    # Match the web player's OPEN_PLAY_AUTH parameter. CDN auth_key alone is
    # insufficient. Keep the returned CDN signature intact; never log this URL.
    tenant_id = detail.get("tenant_code")
    if user_id is None or tenant_id is None:
        raise RemoteError("Replay authorization is missing user or tenant identity")
    timestamp = str(int(time.time()))
    signature = hashlib.md5(
        (urlsplit(url).path + str(user_id) + str(tenant_id) + timestamp).encode("utf-8")
    ).hexdigest()
    separator = "&" if "?" in url else "?"
    return url + separator + "t=" + str(user_id) + "-" + timestamp + "-" + signature


AUDIO_FORMATS = {".m4a", ".aac", ".mp4", ".mka", ".ogg", ".mp3", ".wav"}


def extract_audio(
        url: str, target: Path, *, binary="ffmpeg", timeout=None,
        on_progress=None, on_media_progress=None, should_stop=None,
        register_process=None, unregister_process=None):
    validate_audio_timeout(timeout)
    notify = on_progress or (lambda message: None)
    arguments = [
        binary,
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "warning",
        "-y",
        "-i",
        url,
        "-map",
        "0:a:0",
        "-vn",
        "-c:a",
        "copy",
        "-progress",
        "pipe:1",
        "-nostats",
        str(target),
    ]
    with tempfile.TemporaryFile() as error_log:
        try:
            process_options = (
                {"creationflags": subprocess.CREATE_NO_WINDOW}
                if os.name == "nt" else {"start_new_session": True}
            )
            process = subprocess.Popen(
                arguments,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=error_log,
                text=True,
                encoding="utf-8",
                errors="replace",
                **process_options,
            )
        except OSError as exc:
            raise LocalFileError(
                f"Cannot start ffmpeg: {binary}; check the installation and PATH"
            ) from exc
        events = queue.Queue()

        def read_progress():
            for line in process.stdout:
                key, separator, value = line.strip().partition("=")
                if separator and key == "out_time":
                    events.put(value)

        reader = threading.Thread(target=read_progress, daemon=True)
        reader.start()
        started = last_report = time.monotonic()
        position = "00:00:00"
        try:
            if register_process:
                register_process(process)
            while process.poll() is None:
                if should_stop and should_stop():
                    raise CancelledError("Audio extraction cancelled")
                try:
                    position = events.get(timeout=0.5)
                except queue.Empty:
                    pass
                now = time.monotonic()
                if on_media_progress:
                    on_media_progress({
                        "elapsed_seconds": int(now - started),
                        "media_position": position,
                    })
                if timeout is not None and now - started >= timeout:
                    raise LocalFileError("Audio extraction exceeded --timeout; ffmpeg was stopped")
                if now - last_report >= 5:
                    notify(
                        f"音频提取运行中，已用 {int(now - started)} 秒；"
                        f"媒体位置 {position}"
                    )
                    last_report = now
            if process.returncode != 0:
                error_log.seek(0, 2)
                size = error_log.tell()
                error_log.seek(max(0, size - 1500))
                diagnostic = error_log.read().decode("utf-8", errors="replace")
                diagnostic = re.sub(r"https?://\S+", "[media URL]", diagnostic)
                raise LocalFileError(
                    f"ffmpeg failed (exit code {process.returncode}): "
                    f"{diagnostic.strip()}"
                )
            if not target.exists() or target.stat().st_size == 0:
                raise LocalFileError("ffmpeg did not produce a valid audio file")
            if should_stop and should_stop():
                raise CancelledError("Audio extraction cancelled")
        finally:
            from zju_cli.backend.modules.tasks import stop_process
            stop_process(process)
            reader.join(timeout=5)
            process.stdout.close()
            if unregister_process:
                unregister_process(process)
