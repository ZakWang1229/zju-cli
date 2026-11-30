from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from zju_cli.backend.command_registry import CommandRegistry
from zju_cli.backend.modules.cc98 import Cc98Module
from zju_cli.shared.config import Settings
from zju_cli.shared.errors import SessionExpired


class Tasks:
    def __init__(self, registry):
        self.registry = registry

    def register_task_handler(self, name, handler, **options):
        self.registry.register(name, handler, **options)


class Daemon:
    def __init__(self, state_dir):
        self.command_registry = CommandRegistry()
        self.tasks = Tasks(self.command_registry)
        self.state_dir = Path(state_dir)
        self.cas_seed = None
        self.zjuam = Mock()
        self.zjuam.status.return_value = {"authenticated": False}


class SiteModuleLayoutTests(unittest.TestCase):
    def test_cc98_read_rebuilds_the_route_session_once(self):
        with TemporaryDirectory() as temporary:
            daemon = Daemon(temporary)
            routes = []
            for _ in range(2):
                route = Mock()
                route.mode = "direct"
                route.route = "direct"
                route.direct = Mock()
                route.vpn = Mock()
                route.vpn.client = Mock()
                routes.append(route)
            daemon.webvpn = Mock()
            daemon.webvpn.open_client.side_effect = routes
            module = Cc98Module(
                daemon,
                Settings(
                    "account",
                    "password",
                    cc98_username="forum",
                    cc98_password="secret",
                ),
            )
            calls = []

            def operation(client):
                calls.append(client)
                if len(calls) == 1:
                    raise SessionExpired("expired")
                return {"ok": True}

            try:
                self.assertIn(
                    "cc98.autosign.start",
                    daemon.command_registry.command_list()[
                        "commands"
                    ],
                )
                autosign = daemon.command_registry.command(
                    "cc98.autosign.check"
                )
                self.assertTrue(autosign.durable)
                self.assertTrue(autosign.resumable)
                self.assertEqual(
                    autosign.serial_group,
                    "cc98.autosign.check",
                )
                self.assertEqual(module._read(operation), {"ok": True})
                self.assertEqual(len(calls), 2)
                routes[0].close.assert_called_once()
            finally:
                module.close()

if __name__ == "__main__":
    unittest.main()
