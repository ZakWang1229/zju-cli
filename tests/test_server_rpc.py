import io
import json
import logging
import socket
import threading
import unittest
from http.client import HTTPConnection
from unittest.mock import patch

from zju_cli.backend.logger import configure_logging, shutdown_logging
from zju_cli.backend.server import create_server, serve
from zju_cli.frontend.rpc import DaemonClient
from zju_cli.shared.config import Settings
from zju_cli.shared.errors import (
    AuthenticationError,
    BusyError,
    InputError,
    RemoteError,
)
from zju_cli.shared.rpc import MAX_REQUEST


class App:
    def __init__(self):
        self.closed = 0

    def handle_rpc(self, message):
        action = message.get("command")
        if action == "ok":
            return {"value": 1}
        if action == "input":
            raise InputError("bad input")
        if action == "auth":
            raise AuthenticationError("expired")
        if action == "busy":
            raise BusyError("busy")
        if action == "remote":
            raise RemoteError("platform failed")
        if action == "internal":
            raise RuntimeError("private detail")
        raise InputError("unknown")

    def begin_stop(self):
        pass

    def close(self):
        self.closed += 1


class RpcBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.app = App()
        self.server = create_server(self.app, port=0)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.settings = Settings("test", "secret", timeout_seconds=1)
        self.client = DaemonClient(self.settings)
        self.client.host = "127.0.0.1"
        self.client.port = self.server.server_port
        self.log_output = io.StringIO()
        self.logger_patcher = patch("sys.stderr", self.log_output)
        self.logger_patcher.start()
        self.root_logger = configure_logging()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        shutdown_logging(self.root_logger)
        self.logger_patcher.stop()

    def request(self, method="POST", path="/rpc", body=b"", headers=None):
        connection = HTTPConnection("127.0.0.1", self.server.server_port, timeout=3)
        try:
            connection.request(method, path, body, headers or {})
            response = connection.getresponse()
            payload = json.loads(response.read())
            return response.status, payload
        finally:
            connection.close()

    def test_success_uses_200_and_result_envelope(self):
        status, payload = self.request(
            body=b'{"command":"ok"}',
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual((status, payload), (200, {"result": {"value": 1}}))

    def test_malformed_requests_and_routes_have_explicit_statuses(self):
        cases = (
            ("POST", "/rpc", b"{", 400),
            ("POST", "/rpc", b"[]", 400),
            ("POST", "/rpc", b"", 400),
            ("POST", "/wrong", b"{}", 404),
            ("GET", "/rpc", b"", 405),
            ("PUT", "/rpc", b"{}", 405),
        )
        for method, path, body, expected in cases:
            with self.subTest(method=method, path=path, body=body):
                status, payload = self.request(method, path, body)
                self.assertEqual(status, expected)
                self.assertIn("error", payload)
                self.assertIn("message", payload)

    def test_oversized_body_is_413(self):
        connection = HTTPConnection("127.0.0.1", self.server.server_port, timeout=3)
        try:
            connection.putrequest("POST", "/rpc")
            connection.putheader("Content-Length", str(MAX_REQUEST + 1))
            connection.endheaders()
            response = connection.getresponse()
            self.assertEqual(response.status, 413)
            self.assertEqual(json.loads(response.read())["error"], "InputError")
        finally:
            connection.close()

    def test_error_classes_map_to_http_statuses(self):
        cases = {
            "input": 400,
            "auth": 401,
            "busy": 409,
            "remote": 502,
            "internal": 500,
        }
        for action, expected in cases.items():
            with self.subTest(action=action):
                status, payload = self.request(
                    body=json.dumps({"command": action}).encode(),
                )
                self.assertEqual(status, expected)
                self.assertIn("error", payload)

    def test_client_restores_error_from_non_200_body(self):
        with self.assertRaisesRegex(AuthenticationError, "expired"):
            self.client.call({"command": "auth"})
        with self.assertRaisesRegex(BusyError, "busy"):
            self.client.call({"command": "busy"})
        with self.assertRaisesRegex(RemoteError, "platform failed"):
            self.client.call({"command": "remote"})
        with self.assertRaisesRegex(RemoteError, "Unknown error"):
            self.client.call({"command": "internal"})

    def test_unexpected_exception_is_logged_once(self):
        logs = io.StringIO()
        handler = logging.StreamHandler(logs)
        self.root_logger.addHandler(handler)
        try:
            status, payload = self.request(body=b'{"command":"internal"}')
        finally:
            self.root_logger.removeHandler(handler)
            handler.close()
        self.assertEqual(status, 500)
        self.assertEqual(payload["message"], "Unknown error")
        text = logs.getvalue()
        self.assertEqual(text.count("rpc request failed status=500"), 1)
        self.assertIn("Traceback", text)
        self.assertIn("private detail", text)


class ServeLifecycleTests(unittest.TestCase):
    def test_occupied_port_fails_before_daemon_initialization(self):
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        try:
            with patch("zju_cli.backend.daemon.Daemon") as factory:
                with self.assertRaisesRegex(RemoteError, "already in use"):
                    serve(
                        Settings("test", "secret"),
                        port=port,
                    )
            factory.assert_not_called()
        finally:
            listener.close()


if __name__ == "__main__":
    unittest.main()
