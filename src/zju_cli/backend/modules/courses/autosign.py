"""Automatic sign-in policy for the Courses site."""
import base64
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import logging
import math
import os
from pathlib import Path
import queue
import re
import subprocess
import threading
import time
import uuid
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen
from xml.sax.saxutils import escape

from .adapter import (
    COURSES,
    CoursesHttpClient,
    _is_login_redirect,
    _raise_http_error,
    identifier,
    required_list,
)
from zju_cli.shared.errors import (
    AuthenticationError,
    ConfigError,
    InputError,
    RemoteError,
    SessionExpired,
)
from zju_cli.shared.records import RecordStore

logger = logging.getLogger(__name__)
ROLLCALL_SUCCESS = {"on_call", "on_call_fine"}


def rollcall_completed(value):
    return any(
        value.get(key) in ROLLCALL_SUCCESS
        for key in ("status", "status_name")
    )


POINTS = [
    [120.089136, 30.302331],
    [120.085042, 30.30173],
    [120.077135, 30.305142],
    [120.122176, 30.261555],
    [120.123853, 30.262544],
    [120.120344, 30.263907],
    [120.126008, 30.192908],
    [120.195939, 30.272068],
    [120.198193, 30.270419],
    [120.124267, 30.19139],
    [120.124001, 30.265735],
    [120.073427, 30.299757],
]
DEFAULT = {
    "interval": 4,
    "desktop": True,
    "notification_timeout": 5,
    "radar": {
        "location": POINTS[0],
        "candidates": POINTS,
        "estimate": True,
        "max_attempts": 14,
    },
    "dingtalk": None,
}


def validate_config(value=None):
    if value is None:
        value = {}
    if not isinstance(value, dict) or set(value) - set(DEFAULT):
        raise ConfigError("Invalid autosign configuration fields")
    config = deepcopy(DEFAULT)
    config.update(value)
    if not isinstance(config["radar"], dict) or set(config["radar"]) - set(DEFAULT["radar"]):
        raise ConfigError("Invalid radar configuration fields")
    config["radar"] = {**deepcopy(DEFAULT["radar"]), **config["radar"]}
    for key in ("interval", "notification_timeout"):
        number = config[key]
        if (
            isinstance(number, bool)
            or not isinstance(number, (int, float))
            or not math.isfinite(number)
            or number <= 0
            or number > 86400
        ):
            raise ConfigError("Polling interval and notification timeout must be finite positive numbers")
    if config["notification_timeout"] > 30 or not isinstance(config["desktop"], bool):
        raise ConfigError("Invalid desktop notification settings; timeout must not exceed 30 seconds")
    radar = config["radar"]
    if (
        not isinstance(radar["estimate"], bool)
        or type(radar["max_attempts"]) is not int
        or not 1 <= radar["max_attempts"] <= 32
    ):
        raise ConfigError("Radar attempts must be between 1 and 32")
    if not isinstance(radar["candidates"], list) or len(radar["candidates"]) > 30:
        raise ConfigError("At most 30 radar candidate locations are allowed")
    points = ([radar["location"]] if radar["location"] is not None else []) + radar["candidates"]
    for point in points:
        if (
            not isinstance(point, (list, tuple))
            or len(point) != 2
            or any(type(number) not in (float, int) or not math.isfinite(number) for number in point)
            or not -180 <= point[0] <= 180
            or not -90 <= point[1] <= 90
        ):
            raise ConfigError("Radar locations must contain valid latitude and longitude")
    dingtalk = config["dingtalk"]
    if dingtalk is not None:
        if not isinstance(dingtalk, dict) or set(dingtalk) - {"webhook", "secret"}:
            raise ConfigError("Invalid DingTalk configuration")
        if not isinstance(dingtalk.get("webhook"), str) or not isinstance(dingtalk.get("secret", ""), str):
            raise ConfigError("DingTalk webhook and secret must be strings")
        url = urlsplit(dingtalk.get("webhook", ""))
        if (
            url.scheme != "https"
            or url.hostname != "oapi.dingtalk.com"
            or url.path != "/robot/send"
            or url.username
            or url.password
        ):
            raise ConfigError("Invalid DingTalk webhook URL")
    return config


def distance(point, other):
    lon, lat, x, y = map(math.radians, (*point, *other))
    h = math.sin((lat - y) / 2) ** 2 + math.cos(lat) * math.cos(y) * math.sin((lon - x) / 2) ** 2
    return 6372999.26 * 2 * math.asin(math.sqrt(min(1, max(0, h))))


def estimate_position(samples):
    samples = [
        (tuple(point), float(observed))
        for point, observed in samples
        if type(observed) in (int, float) and math.isfinite(observed) and observed > 0
    ]
    if len({point for point, _ in samples}) < 3:
        return None
    point = [sum(sample[0][index] for sample in samples) / len(samples) for index in (0, 1)]
    for _ in range(30):
        aa = ab = bb = ar = br = 0.0
        for known, observed in samples:
            base = distance(point, known)
            a = (distance([point[0] + 1e-6, point[1]], known) - base) / 1e-6
            b = (distance([point[0], point[1] + 1e-6], known) - base) / 1e-6
            residual = observed - base
            aa += a * a
            ab += a * b
            bb += b * b
            ar += a * residual
            br += b * residual
        determinant = aa * bb - ab * ab
        if determinant <= max(aa * bb, 1) * 1e-12:
            return None
        dx = (bb * ar - ab * br) / determinant
        dy = (aa * br - ab * ar) / determinant
        if not all(math.isfinite(value) and abs(value) < 5 for value in (dx, dy)):
            return None
        point[0] += dx
        point[1] += dy
        if abs(dx) + abs(dy) < 1e-10:
            break
    rms = math.sqrt(sum((distance(point, known) - observed) ** 2 for known, observed in samples) / len(samples))
    if rms > 100 or not -180 <= point[0] <= 180 or not -90 <= point[1] <= 90:
        return None
    return point


@dataclass(frozen=True)
class NextRun:
    delay: float


class AutosignAdapter:
    def __init__(self, session):
        self.http = CoursesHttpClient(session)

    def rollcalls(self):
        _, value = self.http.json("/api/radar/rollcalls")
        return required_list(value, "rollcalls")

    def rollcall_details(self, activity_id):
        _, value = self.http.json(
            f"/api/rollcall/{identifier(activity_id)}/"
            "student_rollcalls",
        )
        return value

    def number_code(self, activity_id):
        value = self.rollcall_details(activity_id)
        code = value.get("number_code")
        if type(code) is int and 1000 <= code <= 9999:
            return str(code)
        return (
            code
            if isinstance(code, str)
            and len(code) == 4
            and all("0" <= char <= "9" for char in code)
            else None
        )

    def rollcall_confirmed(self, activity_id):
        return any(
            str(row.get("rollcall_id")) == str(activity_id)
            and rollcall_completed(row)
            for row in self.rollcalls()
        )

    def _submit_rollcall(self, path, payload):
        try:
            status, raw, final_url = self.http.session.request(
                COURSES + path,
                method="PUT",
                data=json.dumps(payload).encode(),
                headers={"Content-Type": "application/json"},
                allowed_statuses=(400, 401, 403, 409, 422),
            )
        except HTTPError as exc:
            _raise_http_error(exc, "Rollcall request failed")
        except (URLError, HTTPException) as exc:
            raise RemoteError(
                "Rollcall network request failed; "
                "result must be verified"
            ) from exc
        if status == 401 or _is_login_redirect(final_url):
            raise SessionExpired(
                "Rollcall session expired; result must be verified")
        if status == 403:
            raise RemoteError(
                "Rollcall request was rejected; result must be verified")
        try:
            value = json.loads(raw)
        except (ValueError, UnicodeError) as exc:
            raise RemoteError(
                "Rollcall response could not be parsed; "
                "result must be verified"
            ) from exc
        if not isinstance(value, dict):
            raise RemoteError(
                "Invalid rollcall response; result must be verified")
        return {
            "confirmed": (
                status == 200 and rollcall_completed(value)
            ),
            "rejected": bool(value.get("error_code")),
            "wrong_code": (
                value.get("error_code") == "wrong_number_code"
            ),
            "out_of_scope": (
                value.get("error_code") == "radar_out_of_scope"
            ),
            "distance": value.get(
                "distance",
                (value.get("data") or {}).get(
                    "distance",
                    (value.get("result") or {}).get("distance"),
                ),
            ),
        }

    def sign_number(self, activity_id, code):
        return self._submit_rollcall(
            f"/api/rollcall/{identifier(activity_id)}/"
            "answer_number_rollcall",
            {"deviceId": str(uuid.uuid4()), "numberCode": code},
        )

    def sign_radar(self, activity_id, point):
        return self._submit_rollcall(
            f"/api/rollcall/{identifier(activity_id)}/answer"
            "?api_version=1.1.2",
            {
                "deviceId": str(uuid.uuid4()),
                "longitude": point[0],
                "latitude": point[1],
                "speed": None,
                "accuracy": 68,
                "altitude": None,
                "altitudeAccuracy": None,
                "heading": None,
            },
        )


class AutosignClient:
    def __init__(self, session_factory, timeout, *, initial_session=None):
        self.session_factory = session_factory
        self.timeout = timeout
        self._session = initial_session

    def _adapter(self):
        if self._session is None:
            self._session = self.session_factory(self.timeout)
        return AutosignAdapter(self._session)

    def discard_session(self):
        session, self._session = self._session, None
        if session is not None:
            session.close()

    def close(self):
        self.discard_session()

    def _read(self, operation, *args):
        try:
            return getattr(self._adapter(), operation)(*args)
        except SessionExpired:
            self.discard_session()
            raise

    def _write(self, operation, *args):
        try:
            return getattr(self._adapter(), operation)(*args)
        except SessionExpired:
            self.discard_session()
            raise

    def activities(self):
        return self._read("rollcalls")

    def details(self, activity_id):
        return self._read("rollcall_details", activity_id)

    def code(self, activity_id):
        return self._read("number_code", activity_id)

    def confirmed(self, activity_id):
        return self._read("rollcall_confirmed", activity_id)

    def number(self, activity_id, code):
        return self._write("sign_number", activity_id, code)

    def radar(self, activity_id, point):
        return self._write("sign_radar", activity_id, point)


class AutosignService:
    def __init__(
        self,
        daemon,
        config,
        *,
        courses=None,
        initial_session=None,
    ):
        self.daemon, self.config = daemon, config
        self.courses = courses or daemon.courses
        self.client = AutosignClient(
            self.courses.new_session,
            config.timeout_seconds,
            initial_session=initial_session,
        )
        self.coordinator = AutosignCoordinator(
            daemon, config.username, self.client)
        self.notifications = AutosignNotifications(
            self.coordinator.records,
            self.coordinator.namespace,
            daemon.state_dir,
            lambda: self.coordinator.config,
        )
        self.coordinator.notifications = self.notifications

    def restore(self):
        self.coordinator.restore()
        self.notifications.publish()

    def start(self, settings=None, interval=None, config=None):
        values = settings if settings is not None else config
        if interval is not None:
            values = {**(values or {}), "interval": interval}
        return self.coordinator.start(values)

    def stop(self):
        result = self.coordinator.stop()
        row = self.daemon.schedules.get("autosign")
        if row["current_task_id"]:
            self.daemon.tasks.cancel(row["current_task_id"])
        return result

    def status(self):
        return self.coordinator.status()

    def list(self):
        return self.coordinator.activities()

    def discover(self):
        self.coordinator.check(read_only=True)
        status = self.coordinator.status()
        return {
            **self.coordinator.activities(),
            **status,
            "ok": status["error"] is None,
        }

    def answer(self, activity_id, code):
        return self.coordinator.answer(activity_id, code)

    def history(self, date=None):
        return self.coordinator.history(date)

    def check(self):
        delay = self.coordinator.check().delay
        self.daemon.schedules.set_next_delay("autosign", delay)
        return self.coordinator.status()

    def close(self):
        self.coordinator.shutdown()
        with self.coordinator.lock:
            self.client.close()
        self.notifications.close()
SHANGHAI = timezone(timedelta(hours=8))


def now_text():
    return datetime.now(SHANGHAI).isoformat(timespec="seconds")


# One serialized autosign round. All writes are preceded by durable intent.
class AutosignCoordinator:
    TASK_ID = "autosign"

    def __init__(self, daemon, username, client, *, notifications=None,
                 clock=now_text):
        self.daemon, self.username = daemon, username
        self.records = RecordStore(daemon.state_dir / "scheduler.sqlite3")
        self.namespace = "autosign:" + username
        self.records.put("autosign", "owner", {"username": username})
        self.client, self.notifications, self.clock = client, notifications, clock
        self.lock = threading.Lock()
        self.submission_gate = threading.Lock()
        self.stopping = threading.Event()
        self.closing = threading.Event()
        self.notices = []
        self.query_count = 0
        self.control = self.records.get(self.namespace, "control", {"failures": 0})
        self.control.pop("enabled", None)
        self.config = validate_config(self.control.get("config"))

    def restore(self):
        """Called after App has explicitly registered the task function."""
        schedule_ids = {
            row["id"] for row in self.daemon.schedules.list()
        }
        if self.TASK_ID not in schedule_ids:
            self.daemon.schedules.create_internal(
                "courses.autosign.check",
                {},
                self.config["interval"],
                schedule_id=self.TASK_ID,
                resume_on_restart=True,
            )
        else:
            schedule = self.daemon.schedules.get(self.TASK_ID)
            if schedule["command"] != "courses.autosign.check":
                self.daemon.schedules.update_command(
                    self.TASK_ID,
                    "courses.autosign.check",
                    {},
                )
            self.daemon.schedules.set_resume_on_restart(
                self.TASK_ID, True)

    def _schedule_status(self):
        row = self.daemon.schedules.get(self.TASK_ID)
        task_id = row["current_task_id"]
        running = bool(
            task_id and self.daemon.tasks.get(task_id)["state"]
            in {"queued", "running"}
        )
        return {
            "version": row["version"],
            "enabled": row["enabled"],
            "running": running,
            "next_run": time.monotonic()
            + max(0, row["next_run_at"] - time.time()),
        }

    def _save_control(self):
        self.control.pop("enabled", None)
        self.control["config"] = self.config
        self.records.put(self.namespace, "control", self.control)

    def start(self, config=None):
        with self.lock, self.submission_gate:
            if self.closing.is_set():
                raise InputError("Daemon is stopping; autosign cannot be enabled")
            if self._schedule_status()["version"] != 1:
                raise ConfigError("Unknown autosign task version")
            if config is not None:
                if not isinstance(config, dict):
                    raise ConfigError("Autosign configuration must be a JSON object")
                value = {**self.config, **config}
                if isinstance(config.get("radar"), dict):
                    value["radar"] = {**self.config["radar"], **config["radar"]}
                self.config = validate_config(value)
            self.stopping.clear()
            self.daemon.schedules.set_interval(
                self.TASK_ID, self.config["interval"])
            self._save_control()
            self.daemon.schedules.enable(self.TASK_ID)
        return self.status()

    def stop(self):
        # Set before acquiring the gate: a following radar/code write must not start.
        self.stopping.set()
        with self.submission_gate:
            self._save_control()
            self.daemon.schedules.disable(self.TASK_ID)
        if not self.closing.is_set():
            self.stopping.clear()
        return self.status()

    def shutdown(self):
        self.closing.set()
        self.stopping.set()  # Preserve enabled intent across a daemon restart.

    def status(self):
        status = self._schedule_status()
        delay = max(0, status["next_run"] - time.monotonic())
        return {"enabled": status["enabled"], "running": status["running"] or self.lock.locked(),
            "last_successful_check": self.control.get("last_successful_check"),
            "next_check": (datetime.fromisoformat(self.clock()) + timedelta(seconds=delay)).isoformat()
                if status["enabled"] and not self.closing.is_set() else None,
            "error": self.control.get("error"), "failures": self.control.get("failures",0),
            "interval": self.config["interval"]}

    def activities(self):
        return {"activities": [value for key,value in self.records.items(self.namespace) if key != "control"]}

    def history(self, date=None):
        return {"query_count": self.query_count, "events": [e for e in self.records.events(self.namespace)
            if date is None or e["confirmed_at"].startswith(date)]}

    def _notice(self, key, message):
        notice = {"event_id": str(uuid.uuid5(uuid.NAMESPACE_URL,self.namespace+":"+key)), "message": message}
        self.records.put(self.namespace+":notices",notice["event_id"],notice)
        self.notices.append(notice)

    def _publish(self):
        if self.notifications:
            try:
                self.notifications.publish(self.notices)
            except Exception:
                # Delivery is best effort and can never change sign-in outcome.
                pass
        self.notices = []

    def _transition(self, record, state, *, source=None, reason=None):
        record = {**record, "state": state, "updated_at": self.clock()}
        if reason:
            record["reason"] = reason
        else:
            record.pop("reason", None)
        event = None
        if state in {"success", "ended"}:
            record["source"] = source
            record["confirmed_at"] = self.clock()
            event = {key: record.get(key) for key in ("confirmed_at", "course", "title", "activity_id", "type", "source")}
            event.update(event_id=str(uuid.uuid5(uuid.NAMESPACE_URL,
                self.namespace+":"+record["activity_id"]+":"+state)), final_status=state)
        self.records.put(self.namespace, record["activity_id"], record, event=event)
        if state in {"waiting_input", "success"} or reason == "unknown_type":
            label = {"waiting_input": "需要输入签到码", "success": "签到完成"}.get(state, "未知签到类型")
            self._notice(record["activity_id"]+":"+state,
                f"{label}：{record['course']} / {record['title']}（活动 {record['activity_id']}）")
        return record

    def _discover(self):
        adapter = self.client
        try:
            rows = adapter.activities()
        except SessionExpired:
            rows = adapter.activities()
        return adapter, rows

    def check(self, *, read_only=False):
        with self.lock:
            if not read_only:
                if self.closing.is_set() or self.stopping.is_set():
                    return NextRun(self.config["interval"])
                if not self._schedule_status()["enabled"]:
                    return NextRun(self.config["interval"])
            self.query_count += 1
            try:
                adapter, rows = self._discover()
                for row in rows:
                    self._process(adapter, row, read_only=read_only)
                if self.control.get("failures",0) >= 3:
                    self._notice(
                        "recovered:" + str(self.control.get("fault_started")),
                        "Autosign checks recovered",
                    )
                self.control.update(last_successful_check=self.clock(), failures=0, error=None)
                self._save_control()
                return NextRun(self.config["interval"])
            except Exception as exc:
                failures = self.control.get("failures",0)+1
                if failures == 1:
                    self.control["fault_started"] = self.clock()
                error = "authentication_failed" if isinstance(exc,AuthenticationError) else (
                    "configuration_error" if isinstance(exc,ConfigError) else "query_failed")
                self.control.update(failures=failures, error=error)
                self._save_control()
                if failures >= 3:
                    self._notice(
                        "fault:" + self.control["fault_started"],
                        "Autosign checks keep failing: " + error,
                    )
                return NextRun(min(60,4*2**min(failures-1,4)))
            finally:
                self._publish()


    def _process(self, adapter, row, *, read_only):
        activity_id = str(row.get("rollcall_id", ""))
        if not re.fullmatch(r"[0-9]+",activity_id):
            raise InputError("Sign-in list contains an invalid activity ID")
        existing = self.records.get(self.namespace, activity_id)
        if existing and existing["state"] in {"success", "ended"}:
            return
        record = existing or {"activity_id": activity_id, "course": str(row.get("course_title") or "")[:200],
            "title": str(row.get("title") or "")[:200],
            "type": "radar" if row.get("is_radar") else "number" if row.get("is_number") else "unknown",
            "discovered_at": self.clock(), "state": "discovered"}
        if rollcall_completed(row):
            source = "tool" if record["state"] in {"processing", "pending_verification"} else "platform_existing"
            self._transition(record,"success",source=source)
            return
        if row.get("is_expired") or row.get("rollcall_status") not in {"in_progress", None}:
            self._transition(record,"ended",reason="platform_ended")
            return
        # A lost response / crash must never turn into an implicit second write.
        if record["state"] in {"processing","pending_verification"}:
            self._verify(adapter,record)
            return
        if record["type"] == "unknown":
            if not existing:
                self._transition(record,"discovered",reason="unknown_type")
            return
        if not existing:
            record = self._transition(record,"discovered")
        if read_only or self.stopping.is_set():
            return
        if record["state"] == "waiting_input":
            return
        if record["type"] == "number":
            code = adapter.code(activity_id)
            if code is None:
                self._transition(record,"waiting_input",reason="code_unavailable")
            else:
                outcome, record = self._submit(adapter,record,lambda: adapter.number(activity_id,code))
                if outcome and outcome.get("rejected"):
                    self._transition(record,"waiting_input",reason="code_rejected")
        else:
            self._radar(adapter,record)

    def _verify(self, adapter, record):
        try:
            if adapter.confirmed(record["activity_id"]):
                return self._transition(record,"success",source="tool")
        except Exception:
            self._transition(record,"pending_verification",reason="result_unconfirmed")
            # A failed status read participates in query backoff; the write is never retried.
            raise
        return self._transition(record,"pending_verification",reason="result_unconfirmed")

    def _submit(self, adapter, record, write):
        with self.submission_gate:
            if (self.closing.is_set() or self.stopping.is_set()
                    or not self._schedule_status()["enabled"]):
                return None,record
            previous = record
            record = self._transition(record,"processing")
            if self.closing.is_set() or self.stopping.is_set():
                self.records.put(self.namespace,previous["activity_id"],previous)
                return None,previous
            # The gate orders stop against sending a write. Once sent, always verify it.
            try:
                outcome = write()
            except Exception:
                return None,self._verify(adapter,record)
        if outcome.get("confirmed"):
            return outcome,self._transition(record,"success",source="tool")
        if not outcome.get("rejected"):
            return None,self._verify(adapter,record)
        return outcome,record

    def _radar(self, adapter, record):
        radar = self.config["radar"]
        points=[]
        for point in ([radar["location"]] if radar["location"] else []) + radar["candidates"]:
            if point not in points:
                points.append(point)
        samples=[]
        count=0
        for point in points:
            if count >= radar["max_attempts"] or self.stopping.is_set():
                break
            outcome,record = self._submit(adapter,record,lambda: adapter.radar(record["activity_id"],point))
            count+=1
            if outcome is None or record["state"] == "success":
                return
            if not outcome.get("out_of_scope"):
                self._transition(record,"ended",reason="radar_rejected")
                return
            d=outcome.get("distance")
            if isinstance(d,str):
                try: d=float(d)
                except ValueError: d=None
            samples.append((point,d))
        estimate = estimate_position(samples) if radar["estimate"] and not self.stopping.is_set() else None
        if estimate and count < radar["max_attempts"]:
            outcome,record=self._submit(adapter,record,lambda: adapter.radar(record["activity_id"],estimate))
            if outcome is None or record["state"] == "success":
                return
        if not self.stopping.is_set():
            self._transition(record,"ended",reason="radar_attempts_exhausted")

    def answer(self, activity_id, code):
        if not isinstance(code,str) or not re.fullmatch(r"[0-9]{4}",code):
            raise InputError("Sign-in code must contain four digits")
        with self.lock:
            if (not self._schedule_status()["enabled"]
                    or self.stopping.is_set()):
                raise InputError("Enable autosign explicitly first")
            record=self.records.get(self.namespace,str(activity_id))
            if not record or record["type"] != "number" or record["state"] != "waiting_input":
                raise InputError(
                    "Activity is not waiting for a numeric sign-in code")
            try:
                adapter,rows=self._discover()
                row=next((r for r in rows if str(r.get("rollcall_id")) == str(activity_id)),None)
                if row is None:
                    return self._transition(record,"ended",reason="platform_not_active")
                self._process(adapter,row,read_only=True)
                record=self.records.get(self.namespace,str(activity_id))
                if record["state"] != "waiting_input":
                    return record
                outcome,record=self._submit(adapter,record,lambda: adapter.number(activity_id,code))
                if outcome and outcome.get("rejected"):
                    record=self._transition(record,"waiting_input",reason="code_rejected")
                return record
            finally:
                self._publish()
# Bounded best-effort notification delivery and repairable JSONL export.
class AutosignNotifications:
    def __init__(self, records, namespace, directory, config, *, desktop=None, ding=None):
        self.records, self.namespace = records, namespace
        self.directory, self.config = Path(directory), config
        self.desktop = desktop or self._desktop
        self.ding = ding or self._ding
        self.queue = queue.Queue(maxsize=64)
        self.pending = set()
        self.lock = threading.Lock()
        self.stopping = threading.Event()
        self.thread = threading.Thread(target=self._worker, name="autosign-notifications", daemon=True)
        self.thread.start()

    def publish(self, notices=()):
        saved = [notice for _,notice in self.records.items(self.namespace+":notices")]
        for notice in [None, *saved, *notices]:
            key = notice["event_id"] if notice else "export"
            if notice and self.records.get(self.namespace+":notifications",key) is not None:
                continue
            with self.lock:
                if key in self.pending or self.stopping.is_set():
                    continue
                self.pending.add(key)
                try:
                    self.queue.put_nowait((key, notice))
                except queue.Full:
                    self.pending.discard(key)

    def export(self):
        self.directory.mkdir(parents=True, exist_ok=True)
        known = {}
        for event in self.records.events(self.namespace, pending=True):
            path = self.directory / ("autosign-" + event["confirmed_at"][:10] + ".jsonl")
            if path not in known:
                known[path] = set()
                if path.exists():
                    with path.open(encoding="utf-8") as stream:
                        for line in stream:
                            try:
                                known[path].add(json.loads(line)["event_id"])
                            except (ValueError, KeyError):
                                pass
            if event["event_id"] not in known[path]:
                needs_separator = False
                if path.exists() and path.stat().st_size:
                    with path.open("rb") as stream:
                        stream.seek(-1,os.SEEK_END)
                        needs_separator = stream.read(1) != b"\n"
                with path.open("a", encoding="utf-8") as stream:
                    if os.name != "nt":
                        path.chmod(0o600)
                    if needs_separator:
                        stream.write("\n")
                    stream.write(json.dumps(event, ensure_ascii=False) + "\n")
                    stream.flush()
                    os.fsync(stream.fileno())
                known[path].add(event["event_id"])
            self.records.exported(self.namespace, event["event_id"])

    def _worker(self):
        while not self.stopping.is_set():
            try:
                key, notice = self.queue.get(timeout=0.2)
            except queue.Empty:
                continue
            try:
                if notice is None:
                    self.export()
                    self.records.put(self.namespace+":delivery","error",{"error": None})
                else:
                    marker = self.namespace + ":notifications"
                    if self.records.get(marker, key) is None:
                        errors = []
                        config = self.config()
                        for active, deliver in ((config["desktop"] and os.name == "nt", self.desktop),
                                                (bool(config["dingtalk"]), self.ding)):
                            if active:
                                try:
                                    deliver(notice["message"], config)
                                except Exception as exc:
                                    errors.append(type(exc).__name__)
                        self.records.put(marker, key, {"attempted": True, "errors": errors})
            except Exception as exc:
                # Do not persist the exception text (may contain a webhook token).
                try:
                    self.records.put(self.namespace + ":delivery", "error", {"error": type(exc).__name__})
                except Exception:
                    pass
            finally:
                with self.lock:
                    self.pending.discard(key)
                self.queue.task_done()

    @staticmethod
    def _desktop(message, config):
        import winreg
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER,
                r"Software\Classes\AppUserModelId\zju-cli", 0, winreg.KEY_WRITE) as key:
            winreg.SetValueEx(key,"DisplayName",0,winreg.REG_SZ,"zju-cli")
        xml = '<toast><visual><binding template="ToastGeneric"><text>zju autosign</text><text>' + escape(message) + '</text></binding></visual></toast>'
        encoded = base64.b64encode(xml.encode()).decode()
        script = ("$ErrorActionPreference='Stop'; "
            "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType=WindowsRuntime] > $null; "
            "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType=WindowsRuntime] > $null; "
            "$xml=New-Object Windows.Data.Xml.Dom.XmlDocument; "
            f"$xml.LoadXml([Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{encoded}'))); "
            "$toast=[Windows.UI.Notifications.ToastNotification]::new($xml); "
            "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('zju-cli').Show($toast)")
        subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
            timeout=config["notification_timeout"], check=True, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)

    @staticmethod
    def _ding(message, config):
        ding = config["dingtalk"]
        url = ding["webhook"]
        if ding.get("secret"):
            stamp = str(int(time.time()*1000))
            signature = base64.b64encode(hmac.new(ding["secret"].encode(),
                (stamp + "\n" + ding["secret"]).encode(), hashlib.sha256).digest()).decode()
            url += ("&" if "?" in url else "?") + urlencode({"timestamp": stamp, "sign": signature})
        request = Request(url, data=json.dumps({"msgtype": "text", "text": {"content": message}}).encode(),
            headers={"Content-Type": "application/json"})
        with urlopen(request, timeout=config["notification_timeout"]) as response:
            value = json.loads(response.read(1024*1024))
            if value.get("errcode") != 0:
                raise RuntimeError("DingTalk rejected notification")

    def close(self):
        self.stopping.set()
        self.thread.join(timeout=31)
