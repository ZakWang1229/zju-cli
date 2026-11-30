"""CC98 daily sign-in workflow and persistent schedule."""
from datetime import datetime, time, timedelta
import math
import time as time_module
from zoneinfo import ZoneInfo

from zju_cli.backend.modules.tasks import Interrupted, current_task
from zju_cli.shared.errors import (
    AuthenticationError,
    CancelledError,
    InputError,
    RemoteError,
)
from zju_cli.shared.records import RecordStore

from .adapter import Cc98HttpClient


SHANGHAI = ZoneInfo("Asia/Shanghai")
DEFAULT_INTERVAL = 3600.0
SCHEDULE_ID = "cc98_signin"
SIGNIN_PATH = "/me/signin"


def _local_now():
    return datetime.now(SHANGHAI)


def _status_document(value):
    if not isinstance(value, dict):
        raise RemoteError("CC98 sign-in status returned invalid data")
    signed = value.get("hasSignedInToday")
    if type(signed) is not bool:
        raise RemoteError(
            "CC98 sign-in status is missing hasSignedInToday"
        )
    count = value.get("lastSignInCount")
    if count is not None and type(count) is not int:
        raise RemoteError("CC98 sign-in count is invalid")
    last_time = value.get("lastSignInTime")
    if last_time is not None and not isinstance(last_time, str):
        raise RemoteError("CC98 last sign-in time is invalid")
    return {
        "has_signed_in_today": signed,
        "last_sign_in_time": last_time,
        "streak": count,
    }


def _reward(value):
    if type(value) in (int, float) and math.isfinite(value):
        return value
    if isinstance(value, str):
        text = value.strip()
        if text.isdigit():
            return int(text)
        return text[:100] or None
    if isinstance(value, dict):
        for key in ("reward", "amount", "coin", "coins"):
            if key in value:
                return _reward(value[key])
    return None


def _next_day_delay(now=None):
    current = now or _local_now()
    tomorrow = current.date() + timedelta(days=1)
    target = datetime.combine(
        tomorrow, time(0, 5), tzinfo=SHANGHAI
    )
    return max(60.0, (target - current).total_seconds())


class Cc98AutosignAdapter:
    """CC98 daily sign-in status and write endpoints."""

    def __init__(self, session):
        self.http = (
            session
            if isinstance(session, Cc98HttpClient)
            else Cc98HttpClient(session)
        )

    def status(self):
        return _status_document(
            self.http.json("GET", SIGNIN_PATH)
        )

    def sign(self):
        return _reward(self.http.json("POST", SIGNIN_PATH))


class Cc98AutosignService:
    """Daily CC98 sign-in, schedule control, and durable history."""

    def __init__(self, module, *, clock=None):
        self.module = module
        self.daemon = module.daemon
        self.username = module.config.username
        self.clock = clock or _local_now
        self.records = RecordStore(
            module.daemon.state_dir / "scheduler.sqlite3"
        )
        self.namespace = "cc98-autosign:" + self.username
        self.control = self.records.get(
            self.namespace,
            "control",
            {"interval": DEFAULT_INTERVAL, "failures": 0},
        )
        self.control["interval"] = self._interval(
            self.control.get("interval", DEFAULT_INTERVAL)
        )

    @staticmethod
    def _interval(value):
        if (
            type(value) not in (int, float)
            or not math.isfinite(value)
            or value <= 0
        ):
            raise InputError(
                "CC98 autosign interval must be positive"
            )
        return float(value)

    def _task(self):
        return current_task.get()

    def _now_text(self):
        return self.clock().isoformat(timespec="seconds")

    def _date_text(self):
        return self.clock().date().isoformat()

    def _record_key(self, date=None):
        return "day:" + (date or self._date_text())

    def _save_control(self):
        self.records.put(
            self.namespace, "control", self.control
        )

    def _save(self, document, *, event=False):
        event_document = None
        if event:
            final = document["state"]
            event_document = {
                "event_id": (
                    document["date"] + ":" + final
                ),
                "date": document["date"],
                "state": final,
                "confirmed_at": document["updated_at"],
                "streak": document.get("streak"),
                "reward": document.get("reward"),
                "last_sign_in_time": document.get(
                    "last_sign_in_time"
                ),
            }
        self.records.put(
            self.namespace,
            self._record_key(document["date"]),
            document,
            event=event_document,
        )
        return document

    def _result(self, document):
        return {
            "ok": document["state"]
            in {"success", "already_signed"},
            **document,
        }

    def _next_delay(self, result):
        if result["state"] in {
            "success",
            "already_signed",
        }:
            return _next_day_delay(self.clock())
        return self.control["interval"]

    def _schedule(self, result):
        delay = self._next_delay(result)
        try:
            self.daemon.schedules.set_next_delay(
                SCHEDULE_ID, delay
            )
        except InputError:
            pass
        return result

    def _read_status(self):
        return self.module._read(
            lambda session: Cc98AutosignAdapter(
                session
            ).status()
        )

    def _safe_status(self):
        try:
            return self._read_status()
        except (CancelledError, Interrupted):
            raise
        except Exception:
            return None

    def check(self):
        task = self._task()
        if task is not None:
            task.report(stage="checking_signin_status")
        date = self._date_text()
        now = self._now_text()
        existing = self.records.get(
            self.namespace, self._record_key(date)
        )
        try:
            status = self._read_status()
        except (CancelledError, Interrupted):
            raise
        except Exception as exc:
            self.control["failures"] = (
                self.control.get("failures", 0) + 1
            )
            self.control["error"] = type(exc).__name__
            self.control["last_checked_at"] = now
            self._save_control()
            document = self._save({
                **(existing or {}),
                "date": date,
                "state": "failed",
                "updated_at": now,
                "reason": "status_unavailable",
            })
            return self._schedule(self._result(document))

        if status["has_signed_in_today"]:
            state = (
                "success"
                if existing
                and existing.get("state")
                in {
                    "submitting",
                    "pending_verification",
                    "success",
                }
                else "already_signed"
            )
            document = self._save({
                "date": date,
                "state": state,
                "updated_at": now,
                "last_sign_in_time": status[
                    "last_sign_in_time"
                ],
                "streak": status["streak"],
                "reward": (existing or {}).get("reward"),
            }, event=True)
            self.control.update(
                failures=0,
                error=None,
                last_checked_at=now,
                last_result=state,
            )
            self._save_control()
            return self._schedule(self._result(document))

        document = self._save({
            "date": date,
            "state": "submitting",
            "updated_at": now,
            "last_sign_in_time": status[
                "last_sign_in_time"
            ],
            "streak": status["streak"],
        })
        if task is not None:
            task.report(stage="signing_in")
        try:
            reward = self.module._write(
                lambda session: Cc98AutosignAdapter(
                    session
                ).sign()
            )
        except (AuthenticationError, RemoteError) as exc:
            readback = self._safe_status()
            if readback and readback[
                "has_signed_in_today"
            ]:
                document = self._save({
                    **document,
                    "state": "success",
                    "updated_at": self._now_text(),
                    "last_sign_in_time": readback[
                        "last_sign_in_time"
                    ],
                    "streak": readback["streak"],
                    "reward": None,
                }, event=True)
                self.control.update(
                    failures=0,
                    error=None,
                    last_checked_at=self._now_text(),
                    last_result="success",
                )
                self._save_control()
                return self._schedule(
                    self._result(document)
                )
            state = (
                "pending_verification"
                if readback is None
                else "failed"
            )
            document = self._save({
                **document,
                "state": state,
                "updated_at": self._now_text(),
                "reason": type(exc).__name__,
            })
            self.control.update(
                failures=self.control.get("failures", 0) + 1,
                error=type(exc).__name__,
                last_checked_at=self._now_text(),
                last_result=state,
            )
            self._save_control()
            return self._schedule(self._result(document))

        if task is not None:
            task.report(stage="verifying_signin")
        readback = self._safe_status()
        if not readback or not readback[
            "has_signed_in_today"
        ]:
            document = self._save({
                **document,
                "state": "pending_verification",
                "updated_at": self._now_text(),
                "reward": reward,
                "reason": "readback_not_confirmed",
            })
            self.control.update(
                failures=self.control.get("failures", 0) + 1,
                error="readback_not_confirmed",
                last_checked_at=self._now_text(),
                last_result="pending_verification",
            )
            self._save_control()
            return self._schedule(self._result(document))

        document = self._save({
            **document,
            "state": "success",
            "updated_at": self._now_text(),
            "last_sign_in_time": readback[
                "last_sign_in_time"
            ],
            "streak": readback["streak"],
            "reward": reward,
        }, event=True)
        self.control.update(
            failures=0,
            error=None,
            last_checked_at=self._now_text(),
            last_result="success",
        )
        self._save_control()
        return self._schedule(self._result(document))

    def restore(self):
        schedule_ids = {
            row["id"] for row in self.daemon.schedules.list()
        }
        if SCHEDULE_ID not in schedule_ids:
            self.daemon.schedules.create_internal(
                "cc98.autosign.check",
                {},
                self.control["interval"],
                schedule_id=SCHEDULE_ID,
                resume_on_restart=True,
            )
            return
        row = self.daemon.schedules.get(SCHEDULE_ID)
        registry = getattr(
            self.daemon, "command_registry", None
        )
        spec = (
            registry.command("cc98.autosign.check")
            if registry is not None
            else None
        )
        if (
            row["command"] != "cc98.autosign.check"
            or (
                spec is not None
                and row["version"] != spec.version
            )
        ):
            self.daemon.schedules.update_command(
                SCHEDULE_ID,
                "cc98.autosign.check",
                {},
            )
        self.daemon.schedules.set_interval(
            SCHEDULE_ID, self.control["interval"]
        )
        self.daemon.schedules.set_resume_on_restart(
            SCHEDULE_ID, True
        )

    def start(self, interval=None):
        if interval is not None:
            self.control["interval"] = self._interval(interval)
        self._save_control()
        self.daemon.schedules.set_interval(
            SCHEDULE_ID, self.control["interval"]
        )
        self.daemon.schedules.enable(SCHEDULE_ID)
        self.daemon.schedules.set_next_delay(SCHEDULE_ID, 1)
        return self.status()

    def stop(self):
        row = self.daemon.schedules.disable(SCHEDULE_ID)
        task_id = row.get("current_task_id")
        if task_id:
            task = self.daemon.tasks.get(task_id)
            if task["state"] in {"queued", "running"}:
                self.daemon.tasks.cancel(task_id)
        return self.status()

    def status(self):
        row = self.daemon.schedules.get(SCHEDULE_ID)
        task_id = row.get("current_task_id")
        running = bool(
            task_id
            and self.daemon.tasks.get(task_id)["state"]
            in {"queued", "running"}
        )
        remaining = max(
            0.0,
            row["next_run_at"] - time_module.time(),
        )
        today = self.records.get(
            self.namespace, self._record_key()
        )
        return {
            "enabled": row["enabled"],
            "running": running,
            "interval": self.control["interval"],
            "next_check": (
                (
                    self.clock()
                    + timedelta(seconds=remaining)
                ).isoformat(timespec="seconds")
                if row["enabled"]
                else None
            ),
            "last_checked_at": self.control.get(
                "last_checked_at"
            ),
            "last_result": self.control.get("last_result"),
            "failures": self.control.get("failures", 0),
            "error": self.control.get("error"),
            "today": today,
        }

    def history(self, date=None):
        if date is not None:
            try:
                datetime.strptime(date, "%Y-%m-%d")
            except (TypeError, ValueError) as exc:
                raise InputError(
                    "History date must be YYYY-MM-DD"
                ) from exc
        events = self.records.events(self.namespace)
        return {
            "events": [
                event
                for event in events
                if date is None or event["date"] == date
            ]
        }

    def close(self):
        return None
