"""CLI client for the local daemon."""
import json
import math
import time
from http.client import HTTPConnection, HTTPException
from zju_cli.shared.errors import (
    AuthenticationError,
    BusyError,
    CancelledError,
    ConfigError,
    InputError,
    LocalFileError,
    RemoteError,
    SessionExpired,
    ZjuError,
)
from zju_cli.shared.rpc import endpoint


ERROR_TYPES = {
    "AuthenticationError": AuthenticationError,
    "SessionExpired": SessionExpired,
    "RemoteError": RemoteError,
    "InputError": InputError,
    "ConfigError": ConfigError,
    "LocalFileError": LocalFileError,
    "BusyError": BusyError,
    "CancelledError": CancelledError,
}


class DaemonClient:
    def __init__(self, settings):
        self.settings = settings
        self.host, self.port = endpoint()

    def _exchange(self, message, *, timeout=None):
        connection = HTTPConnection(self.host, self.port,
                                    timeout=timeout if timeout is not None else
                                    max(10, self.settings.timeout_seconds * 10))
        try:
            raw = json.dumps(message).encode()
            connection.request("POST", "/rpc", raw,
                               {"Content-Type": "application/json"})
            response = connection.getresponse()
            raw = response.read()
            status = response.status
        finally:
            connection.close()
        try:
            value = json.loads(raw)
        except (UnicodeError, ValueError) as exc:
            raise RemoteError(f"Invalid daemon response (HTTP {status})") from exc
        if not isinstance(value, dict):
            raise RemoteError(f"Invalid daemon response (HTTP {status})")
        if "error" in value:
            error = ERROR_TYPES.get(value["error"], RemoteError)
            raise error(value.get("message") or "Daemon request failed")
        if status != 200:
            raise RemoteError(f"Daemon rejected the request (HTTP {status})")
        if "result" not in value:
            raise RemoteError("Daemon response is missing result")
        return value["result"]

    def status(self):
        try:
            return self._exchange({"command": "daemon.status"}, timeout=5)
        except ConnectionRefusedError:
            return {"running": False}
        except (OSError, HTTPException, ValueError) as exc:
            raise RemoteError("Unable to query daemon status") from exc

    def execute(self, command, parameters, *, wait=None, wait_timeout=None):
        if wait_timeout is not None and (type(wait_timeout) not in (int, float) or not math.isfinite(wait_timeout) or wait_timeout <= 0):
            raise InputError("Wait timeout must be a finite positive number")
        if wait is None:
            registry = self.call({"command": "command.list"})
            wait = registry["metadata"].get(command, {}).get("mode", "request") != "job"
        submitted = self.call({
            "command": command,
            "parameters": parameters,
        })
        if not isinstance(submitted, dict) or "task_id" not in submitted:
            return submitted
        task_id = submitted["task_id"]
        if wait is False:
            return submitted
        started = time.monotonic()
        while True:
            row = self.call({
                "command": "task.get",
                "parameters": {"task_id": task_id},
            })
            if row["state"] == "succeeded":
                return row["result"]
            if row["state"] in {"failed", "cancelled", "interrupted"}:
                error = row.get("error") or {}
                from zju_cli.shared import errors
                cls = getattr(errors, error.get("type", "RemoteError"), RemoteError)
                if not isinstance(cls, type) or not issubclass(cls, ZjuError):
                    cls = RemoteError
                raise cls(error.get("message") or "Task cancelled or interrupted")
            if wait_timeout is not None and time.monotonic() - started >= wait_timeout:
                return {"task_id": task_id, "wait_timed_out": True}
            time.sleep(0.1)

    def call(self, message):
        try:
            return self._exchange(message)
        except (OSError, HTTPException, ValueError) as exc:
            raise RemoteError(
                "Daemon is not running or communication failed; "
                "start it with 'zju daemon run'"
            ) from exc
