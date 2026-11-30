from datetime import datetime
import io
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

import httpx

from zju_cli.backend.command_registry import CommandRegistry
from zju_cli.backend.modules.cc98 import (
    Cc98AutosignAdapter,
    Cc98AutosignService,
    Cc98HttpClient,
)
from zju_cli.backend.modules.schedules import SchedulesModule
from zju_cli.backend.modules.webvpn import WebVPNModule
from zju_cli.frontend.cli import main
from zju_cli.shared.config import Settings
from zju_cli.shared.errors import RemoteError


SHANGHAI = ZoneInfo("Asia/Shanghai")


class AdapterTests(unittest.TestCase):
    def test_status_and_sign_in_use_the_documented_endpoint(self):
        requests = []

        def handler(request):
            requests.append(request)
            if request.url.path == "/connect/token":
                return httpx.Response(200, json={
                    "access_token": "token",
                    "expires_in": 3600,
                })
            if request.url.path == "/me/signin":
                if request.method == "POST":
                    return httpx.Response(200, text="12")
                return httpx.Response(200, json={
                    "lastSignInTime": "2026-11-28T08:00:00",
                    "lastSignInCount": 3,
                    "hasSignedInToday": False,
                })
            return httpx.Response(404)

        class Daemon:
            command_registry = Mock()

        webvpn = WebVPNModule(
            Daemon(), Settings("account", "password")
        )
        route = webvpn.open_client("direct")
        route.direct.close()
        route.direct = httpx.Client(
            transport=httpx.MockTransport(handler)
        )
        client = Cc98HttpClient(
            Settings(
                "account",
                "password",
                cc98_username="forum",
                cc98_password="secret",
            ),
            route,
        )
        try:
            adapter = Cc98AutosignAdapter(client)
            status = adapter.status()
            reward = adapter.sign()
            self.assertFalse(status["has_signed_in_today"])
            self.assertEqual(status["streak"], 3)
            self.assertEqual(reward, 12)
            post = next(
                request for request in requests
                if request.method == "POST"
                and request.url.path == "/me/signin"
            )
            self.assertEqual(
                post.headers["Content-Type"], "application/json"
            )
            self.assertEqual(
                post.headers["Authorization"], "Bearer token"
            )
            self.assertEqual(post.content, b"")
        finally:
            client.close()
            webvpn.close()


class Schedules:
    def __init__(self):
        self.rows = {}
        self.delays = {}

    def create_internal(
        self, command, parameters, interval, *,
        schedule_id, resume_on_restart=False,
    ):
        self.rows[schedule_id] = {
            "id": schedule_id,
            "command": command,
            "parameters": parameters,
            "interval": interval,
            "enabled": False,
            "current_task_id": None,
            "next_run_at": 0,
            "resume_on_restart": resume_on_restart,
            "version": 1,
        }
        return schedule_id

    def list(self):
        return list(self.rows.values())

    def get(self, schedule_id):
        return dict(self.rows[schedule_id])

    def set_interval(self, schedule_id, interval):
        self.rows[schedule_id]["interval"] = interval

    def enable(self, schedule_id):
        self.rows[schedule_id]["enabled"] = True

    def disable(self, schedule_id):
        self.rows[schedule_id]["enabled"] = False
        return self.get(schedule_id)

    def set_next_delay(self, schedule_id, delay):
        self.delays[schedule_id] = delay

    def set_resume_on_restart(self, schedule_id, enabled):
        self.rows[schedule_id]["resume_on_restart"] = enabled

    def update_command(self, schedule_id, command, parameters):
        self.rows[schedule_id].update(
            command=command, parameters=parameters
        )


class Tasks:
    def get(self, task_id):
        return {"state": "succeeded"}

    def cancel(self, task_id):
        return None


class FakeClient(Cc98HttpClient):
    def __init__(self):
        self.statuses = [False, True, True]
        self.sign_count = 0

    def json(self, method, path):
        assert path == "/me/signin"
        if method == "POST":
            self.sign_count += 1
            return 12
        signed = self.statuses.pop(0)
        return {
            "hasSignedInToday": signed,
            "lastSignInCount": 3 if signed else 2,
            "lastSignInTime": (
                "2026-11-28T08:00:00" if signed else
                "2026-11-27T08:00:00"
            ),
        }


class ServiceTests(unittest.TestCase):
    def test_daily_check_signs_once_then_stays_successful(self):
        class Daemon:
            pass

        class Module:
            pass

        with TemporaryDirectory() as temporary:
            daemon = Daemon()
            daemon.state_dir = Path(temporary)
            daemon.schedules = Schedules()
            daemon.tasks = Tasks()
            module = Module()
            module.daemon = daemon
            module.config = Settings("student", "secret")
            client = FakeClient()
            module._read = lambda operation: operation(client)
            module._write = lambda operation: operation(client)
            service = Cc98AutosignService(
                module,
                clock=lambda: datetime(
                    2026, 11, 28, 9, 0, tzinfo=SHANGHAI
                ),
            )
            service.restore()
            service.start()
            first = service.check()
            second = service.check()

            self.assertEqual(first["state"], "success")
            self.assertEqual(first["reward"], 12)
            self.assertEqual(second["state"], "success")
            self.assertEqual(client.sign_count, 1)
            self.assertGreater(
                daemon.schedules.delays["cc98_signin"], 60
            )
            self.assertEqual(
                len(service.history()["events"]), 1
            )


class SchedulerTests(unittest.TestCase):
    def test_interval_and_resume_updates_persist_in_memory_rows(self):
        class Daemon:
            pass

        class Tasks:
            @staticmethod
            def handler_for(spec):
                return spec.handler

        with TemporaryDirectory() as temporary:
            daemon = Daemon()
            daemon.state_dir = Path(temporary)
            daemon.command_registry = CommandRegistry()
            daemon.command_registry.register(
                "cc98.autosign.check",
                lambda mode=None: {"ok": True},
            )
            daemon.tasks = Tasks()
            scheduler = SchedulesModule(
                daemon, Settings("student", "secret")
            )
            try:
                schedule_id = scheduler.create_internal(
                    "cc98.autosign.check",
                    {},
                    3600,
                    schedule_id="cc98_signin",
                )
                scheduler.set_interval(schedule_id, 120)
                scheduler.set_resume_on_restart(
                    schedule_id, True
                )
                scheduler.update_command(
                    schedule_id,
                    "cc98.autosign.check",
                    {"mode": "check"},
                )
                row = scheduler.get(schedule_id)
                self.assertEqual(row["interval"], 120)
                self.assertTrue(row["resume_on_restart"])
                self.assertEqual(
                    row["parameters"], {"mode": "check"}
                )
            finally:
                scheduler.close()


class CliTests(unittest.TestCase):
    def test_autosign_start_requires_explicit_yes(self):
        with patch("sys.stdin", io.StringIO()), \
             patch("sys.stderr", io.StringIO()), \
             patch(
                 "zju_cli.frontend.cli.Settings.load"
             ) as load, \
             patch(
                 "zju_cli.frontend.cli.DaemonClient"
             ) as client:
            self.assertEqual(
                main(["cc98", "autosign", "start"]), 2
            )
            load.assert_not_called()
            client.assert_not_called()

    def test_autosign_check_waits_for_daemon_result(self):
        with patch("sys.stdout", io.StringIO()), \
             patch(
                 "zju_cli.frontend.cli.Settings.load",
                 return_value=Settings("student", "secret"),
             ), \
             patch(
                 "zju_cli.frontend.cli.DaemonClient"
             ) as client:
            client.return_value.execute.return_value = {
                "ok": True,
                "state": "success",
            }
            self.assertEqual(
                main([
                    "cc98", "autosign", "check",
                    "--yes", "--json",
                ]),
                0,
            )
            client.return_value.execute.assert_called_once_with(
                "cc98.autosign.check",
                {},
                wait=True,
            )

    def test_task_and_schedule_signin_require_explicit_yes(self):
        parameters = "{}"
        for arguments in (
            [
                "task", "submit", "cc98.autosign.check",
                "--parameters", parameters,
            ],
            [
                "schedules", "create", "cc98.autosign.check",
                "--parameters", parameters,
                "--interval", "60", "--enabled",
            ],
        ):
            with patch("sys.stdin", io.StringIO()), \
                 patch("sys.stderr", io.StringIO()), \
                 patch(
                     "zju_cli.frontend.cli.Settings.load"
                 ) as load, \
                 patch(
                     "zju_cli.frontend.cli.DaemonClient"
                 ) as client:
                self.assertEqual(main(arguments), 2)
                load.assert_not_called()
                client.return_value.call.assert_not_called()


if __name__ == "__main__":
    unittest.main()
