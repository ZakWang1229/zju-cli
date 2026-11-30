"""Local RPC server and foreground daemon entry point."""
from __future__ import annotations

import json
import logging
import signal
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from zju_cli.backend.logger import configure_logging, shutdown_logging
from zju_cli.shared.config import Settings
from zju_cli.shared.errors import (
    AuthenticationError,
    BusyError,
    CancelledError,
    ConfigError,
    InputError,
    LocalFileError,
    RemoteError,
    ZjuError,
)
from zju_cli.shared.rpc import MAX_REQUEST, RPC_HOST, RPC_PORT

logger = logging.getLogger(__name__)


def _http_status(exc: ZjuError) -> int:
    if isinstance(exc, AuthenticationError):
        return 401
    if isinstance(exc, (BusyError, CancelledError)):
        return 409
    if isinstance(exc, (InputError, ConfigError)):
        return 400
    if isinstance(exc, RemoteError):
        return 502
    if isinstance(exc, LocalFileError):
        return 500
    return 500


class RpcServer(ThreadingHTTPServer):
    daemon_threads = False
    allow_reuse_address = False
    block_on_close = True

    def __init__(self, server_address, app):
        self.app = app
        super().__init__(server_address, RpcRequestHandler)

    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(10)
        return connection, address


class RpcRequestHandler(BaseHTTPRequestHandler):
    server: RpcServer

    def log_message(self, *args):
        logger.debug("http request method=%s path=%s", self.command, self.path)

    def _respond(self, status: int, payload: dict) -> None:
        raw = json.dumps(
            payload,
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError):
            logger.debug("http response connection closed")

    def _error(self, status: int, error: str, message: str) -> None:
        self._respond(status, {"error": error, "message": message})

    def _unsupported_method(self) -> None:
        self._error(405, "InputError", "Unsupported HTTP method")

    do_GET = _unsupported_method
    do_HEAD = _unsupported_method
    do_PUT = _unsupported_method
    do_PATCH = _unsupported_method
    do_DELETE = _unsupported_method
    do_OPTIONS = _unsupported_method

    def do_POST(self):
        if self.path != "/rpc":
            self._error(404, "InputError", "Path not found")
            return
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            self._error(400, "InputError", "Invalid Content-Length")
            return
        if length <= 0:
            self._error(400, "InputError", "Request body must not be empty")
            return
        if length > MAX_REQUEST:
            self._error(413, "InputError", "Request body is too large")
            return
        try:
            body = self.rfile.read(length)
            message = json.loads(body)
            if not isinstance(message, dict):
                raise ValueError
        except (UnicodeError, ValueError):
            self._error(400, "InputError", "Invalid RPC request")
            return
        try:
            result = self.server.app.handle_rpc(message)
        except ZjuError as exc:
            status = _http_status(exc)
            logger.warning(
                "rpc request failed status=%s error=%s",
                status,
                type(exc).__name__,
            )
            self._error(status, type(exc).__name__, str(exc))
            return
        except Exception:
            logger.exception("rpc request failed status=500")
            self._error(500, "RemoteError", "Unknown error")
            return
        self._respond(200, {"result": result})


def create_server(
    app,
    *,
    host: str = RPC_HOST,
    port: int | None = None,
) -> RpcServer:
    if port is None:
        port = RPC_PORT
    return RpcServer((host, port), app)


def serve(
    settings: Settings,
    *,
    handle_signals: bool = False,
    daemon=None,
    port: int | None = None,
):
    """Run the foreground service until normal termination.

    Port conflicts fail before logging or application resources are configured.
    The caller owns process-management policy; no detached process is created.
    """
    from zju_cli.backend.daemon import Daemon

    try:
        server = create_server(None, port=RPC_PORT if port is None else port)
    except OSError as exc:
        raise RemoteError("Daemon port is already in use; foreground startup aborted") from exc
    try:
        app = daemon or Daemon(settings)
        server.app = app
    except BaseException:
        server.server_close()
        if "app" in locals():
            app.close()
        raise

    root_logger = None
    previous_signals = {}
    stop_requested = threading.Event()

    def request_stop(signum, frame):
        if stop_requested.is_set():
            return
        stop_requested.set()
        logger.info("daemon stopping signal=%s", signum)
        app.begin_stop()
        threading.Thread(target=server.shutdown, daemon=True).start()

    try:
        root_logger = configure_logging(
            level=settings.log_level,
            timezone=settings.log_timezone,
        )
        if handle_signals:
            signals = [signal.SIGINT, signal.SIGTERM]
            if hasattr(signal, "SIGBREAK"):
                signals.append(signal.SIGBREAK)
            for signum in signals:
                previous_signals[signum] = signal.getsignal(signum)
                signal.signal(signum, request_stop)
        logger.info("daemon starting")
        with server:
            server.serve_forever(poll_interval=0.2)
    finally:
        for signum, previous in previous_signals.items():
            signal.signal(signum, previous)
        app.close()
        if root_logger is not None:
            shutdown_logging(root_logger)
    return {"running": False}


def main() -> int:
    serve(Settings.load(), handle_signals=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
