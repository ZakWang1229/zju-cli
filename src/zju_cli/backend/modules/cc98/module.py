"""CC98 site composition, session lifecycle, and command registration."""
from functools import partial
import threading
import time

import httpx

from zju_cli.shared.errors import (
    ConfigError,
    InputError,
    LocalFileError,
    RemoteError,
    SessionExpired,
)

from .adapter import Cc98HttpClient
from .autosign import Cc98AutosignService
from .download import Cc98DownloadService
from .forum import Cc98ForumService


CC98_SCHEMAS = {
    "cc98.search": {
        "keyword": str,
        "offset": int,
        "size": int,
        "webvpn_mode": (str, type(None)),
    },
    "cc98.posts": {
        "id": str,
        "offset": int,
        "size": int,
        "webvpn_mode": (str, type(None)),
    },
    "cc98.hot": {
        "range": str,
        "offset": int,
        "size": int,
        "webvpn_mode": (str, type(None)),
    },
    "cc98.new": {
        "offset": int,
        "size": int,
        "webvpn_mode": (str, type(None)),
    },
    "cc98.boards": {"webvpn_mode": (str, type(None))},
    "cc98.board": {
        "id": str,
        "best": bool,
        "offset": int,
        "size": int,
        "webvpn_mode": (str, type(None)),
    },
    "cc98.user": {
        "id": (str, type(None)),
        "name": (str, type(None)),
        "offset": int,
        "size": int,
        "webvpn_mode": (str, type(None)),
    },
    "cc98.status": {"webvpn_mode": (str, type(None))},
    "cc98.autosign.start": {
        "interval": (int, float, type(None)),
    },
    "cc98.autosign.stop": {},
    "cc98.autosign.status": {},
    "cc98.autosign.history": {"date": (str, type(None))},
    "cc98.image": {
        "url": str,
        "directory": (str, type(None)),
        "filename": (str, type(None)),
        "webvpn_mode": (str, type(None)),
    },
    "cc98.download": {
        "url": str,
        "directory": (str, type(None)),
        "filename": (str, type(None)),
        "webvpn_mode": (str, type(None)),
    },
    "cc98.autosign.check": {},
}


def search(module, keyword, offset=0, size=20, webvpn_mode=None):
    return module.forum_service.search(
        keyword, offset, size, webvpn_mode
    )


def posts(module, id, offset=0, size=10, webvpn_mode=None):
    return module.forum_service.posts(
        id, offset, size, webvpn_mode
    )


def hot(
    module,
    range="today",
    offset=0,
    size=20,
    webvpn_mode=None,
):
    return module.forum_service.hot(
        range, offset, size, webvpn_mode
    )


def new(module, offset=0, size=20, webvpn_mode=None):
    return module.forum_service.new(
        offset, size, webvpn_mode
    )


def boards(module, webvpn_mode=None):
    return {
        "areas": module.forum_service.boards(webvpn_mode)
    }


def board(
    module,
    id,
    best=False,
    offset=0,
    size=20,
    webvpn_mode=None,
):
    return module.forum_service.board(
        id, best, offset, size, webvpn_mode
    )


def user(
    module,
    id=None,
    name=None,
    offset=0,
    size=20,
    webvpn_mode=None,
):
    return module.forum_service.user(
        id, name, offset, size, webvpn_mode
    )


def image(
    module,
    url,
    directory=None,
    filename=None,
    webvpn_mode=None,
):
    return module.download_service.image(
        url, directory, filename, webvpn_mode
    )


def download(
    module,
    url,
    directory=None,
    filename=None,
    webvpn_mode=None,
):
    return module.download_service.download(
        url, directory, filename, webvpn_mode
    )


def status(module, webvpn_mode=None):
    return module.status(webvpn_mode)


def register_commands(module):
    daemon = module.daemon
    registrar = daemon.command_registry.register
    task_registrar = daemon.tasks.register_task_handler
    commands = {
        "cc98.search": partial(search, module),
        "cc98.posts": partial(posts, module),
        "cc98.hot": partial(hot, module),
        "cc98.new": partial(new, module),
        "cc98.boards": partial(boards, module),
        "cc98.board": partial(board, module),
        "cc98.user": partial(user, module),
        "cc98.status": partial(status, module),
        "cc98.autosign.start": (
            module.autosign_service.start
        ),
        "cc98.autosign.stop": (
            module.autosign_service.stop
        ),
        "cc98.autosign.status": (
            module.autosign_service.status
        ),
        "cc98.autosign.history": (
            module.autosign_service.history
        ),
    }
    for name, handler in commands.items():
        registrar(
            name,
            handler,
            mode="request",
            serial_group="cc98",
            parameters_schema=CC98_SCHEMAS[name],
        )
    for name, handler in {
        "cc98.image": partial(image, module),
        "cc98.download": partial(download, module),
    }.items():
        task_registrar(
            name,
            handler,
            mode="job",
            durable=True,
            serial_group="cc98",
            parameters_schema=CC98_SCHEMAS[name],
        )
    task_registrar(
        "cc98.autosign.check",
        module.autosign_service.check,
        mode="job",
        durable=True,
        resumable=True,
        serial_group="cc98.autosign.check",
        parameters_schema=CC98_SCHEMAS["cc98.autosign.check"],
    )


class Cc98Module:
    def __init__(self, daemon, config):
        self.daemon = daemon
        self.config = config
        self.clients = {}
        self.lock = threading.RLock()
        self.forum_service = Cc98ForumService(
            self._read,
            sleep=time.sleep,
            clock=time.monotonic,
        )
        self.download_service = Cc98DownloadService(
            self._read,
            check=self._check_cancelled,
        )
        self.autosign_service = Cc98AutosignService(self)
        try:
            register_commands(self)
        except BaseException:
            self.close()
            raise

    def _check_cancelled(self):
        try:
            task = self.daemon.task
        except (AttributeError, RuntimeError):
            return None
        if task is not None:
            task.check_cancelled()
        return None

    def _open_session(self, mode):
        return Cc98HttpClient(
            self.config,
            self.daemon.webvpn.open_client(
                mode, self.config.timeout_seconds
            ),
        )

    def _session(self, mode, *, refresh=False):
        mode = mode or self.config.cc98_webvpn_mode
        if mode not in {"auto", "direct", "vpn"}:
            raise InputError("Invalid network mode")
        if refresh:
            client = self.clients.pop(mode, None)
            if client is not None:
                client.close()
        client = self.clients.get(mode)
        if client is None:
            client = self._open_session(mode)
            self.clients[mode] = client
        timeout = httpx.Timeout(
            self.config.timeout_seconds
        )
        client.route_client.direct.timeout = timeout
        client.vpn.client.timeout = timeout
        return client

    def _read(self, operation, *, webvpn_mode=None):
        if (
            not self.config.cc98_username
            or not self.config.cc98_password
        ):
            raise ConfigError(
                "Configure CC98_USERNAME and CC98_PASSWORD"
            )
        with self.lock:
            client = None
            try:
                self._check_cancelled()
                client = self._session(webvpn_mode)
                try:
                    return operation(client)
                except SessionExpired:
                    client = self._session(
                        webvpn_mode, refresh=True
                    )
                    return operation(client)
            except httpx.HTTPError as exc:
                raise RemoteError(
                    "CC98 network request failed: "
                    + type(exc).__name__
                ) from exc
            except OSError as exc:
                raise LocalFileError(
                    "Unable to save CC98 attachment"
                ) from exc
            except (ValueError, KeyError, TypeError) as exc:
                raise RemoteError(
                    "Invalid CC98 response format"
                ) from exc

    def _write(self, operation, *, webvpn_mode=None):
        if (
            not self.config.cc98_username
            or not self.config.cc98_password
        ):
            raise ConfigError(
                "Configure CC98_USERNAME and CC98_PASSWORD"
            )
        with self.lock:
            self._check_cancelled()
            client = self._session(webvpn_mode)
            try:
                return operation(client)
            except httpx.HTTPError as exc:
                raise RemoteError(
                    "CC98 network request failed: "
                    + type(exc).__name__
                ) from exc
            except (ValueError, KeyError, TypeError) as exc:
                raise RemoteError(
                    "Invalid CC98 response format"
                ) from exc

    def status(self, webvpn_mode=None):
        with self.lock:
            mode = webvpn_mode or self.config.cc98_webvpn_mode
            client = self.clients.get(mode)
            return {
                "configured": bool(
                    self.config.cc98_username
                    and self.config.cc98_password
                ),
                "authenticated": bool(client and client.tokens),
                "route": (
                    client.route_client.route if client else None
                ),
            }

    def search(
        self, keyword, offset=0, size=20, webvpn_mode=None
    ):
        return search(
            self, keyword, offset, size, webvpn_mode
        )

    def posts(
        self, id, offset=0, size=10, webvpn_mode=None
    ):
        return posts(self, id, offset, size, webvpn_mode)

    def hot(
        self,
        range="today",
        offset=0,
        size=20,
        webvpn_mode=None,
    ):
        return hot(
            self, range, offset, size, webvpn_mode
        )

    def new(self, offset=0, size=20, webvpn_mode=None):
        return new(self, offset, size, webvpn_mode)

    def boards(self, webvpn_mode=None):
        return boards(self, webvpn_mode)

    def board(
        self,
        id,
        best=False,
        offset=0,
        size=20,
        webvpn_mode=None,
    ):
        return board(
            self, id, best, offset, size, webvpn_mode
        )

    def user(
        self,
        id=None,
        name=None,
        offset=0,
        size=20,
        webvpn_mode=None,
    ):
        return user(
            self, id, name, offset, size, webvpn_mode
        )

    def image(
        self,
        url,
        directory=None,
        filename=None,
        webvpn_mode=None,
    ):
        return image(
            self, url, directory, filename, webvpn_mode
        )

    def download(
        self,
        url,
        directory=None,
        filename=None,
        webvpn_mode=None,
    ):
        return download(
            self, url, directory, filename, webvpn_mode
        )

    def restore(self):
        self.autosign_service.restore()

    def close(self):
        autosign_service = getattr(
            self, "autosign_service", None
        )
        if autosign_service is not None:
            autosign_service.close()
        with self.lock:
            clients, self.clients = self.clients, {}
        for client in clients.values():
            client.close()
