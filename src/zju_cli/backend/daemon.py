"""Module container and daemon lifecycle."""
from pathlib import Path
import logging
import threading
import time

from zju_cli.backend.command_registry import CommandRegistry
from zju_cli.backend.modules.classroom import ClassroomModule
from zju_cli.backend.modules.courses import CoursesModule
from zju_cli.backend.modules.schedules import SchedulesModule
from zju_cli.backend.modules.tasks import TasksModule, current_task
from zju_cli.backend.modules.zjuam import ZjuamModule
from zju_cli.backend.modules.webvpn import WebVPNModule
from zju_cli.backend.modules.cc98 import Cc98Module
from zju_cli.shared.plugins import discover_plugins
from zju_cli.shared.storage import default_data_dir

logger = logging.getLogger(__name__)


class Daemon:
    def __init__(self, config, *, auth=None, state_dir=None):
        self.command_registry = CommandRegistry()
        self.config = config
        self.state_dir = Path(state_dir) if state_dir else default_data_dir()
        self.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.lock = threading.RLock()
        self.accepting = False
        self._closed = False
        self._modules = []
        self.plugins = discover_plugins()
        self.cas_seed = None
        try:
            self._attach("tasks", TasksModule)
            self._attach("schedules", SchedulesModule)
            self._attach("zjuam", lambda daemon, config: ZjuamModule(daemon, config, auth=auth))
            self.cas_seed = self.zjuam.new_session(
                self.config.timeout_seconds)
            self._attach("webvpn", WebVPNModule)
            self._attach("courses", CoursesModule)
            self._attach("classroom", ClassroomModule)
            for plugin in self.plugins:
                self._attach(plugin.name, plugin.create_module)
            self._attach("cc98", Cc98Module)
            seed, self.cas_seed = self.cas_seed, None
            seed.close()
            self.command_registry.register(
                "daemon.status",
                self.status,
                parameters_schema={},
            )
            self.command_registry.register(
                "command.list",
                self.command_registry.command_list,
                parameters_schema={},
            )
            self.courses.restore()
            self.cc98.restore()
            self.schedules.restore()
            self.command_registry.close_registration()
            self.accepting = True
            self.schedules.start()
            logger.info("daemon modules started")
        except BaseException:
            self.close()
            raise

    def _attach(self, name, constructor):
        module = constructor(self, self.config)
        setattr(self, name, module)
        self._modules.append(module)

    @property
    def task(self):
        context = current_task.get()
        if context is None:
            raise RuntimeError("No task is currently running")
        return context

    def handle_rpc(self, message):
        """Route one local RPC message."""
        command = message.get("command")
        parameters = message.get("parameters", {})
        return self.command_registry.dispatch(
            command,
            parameters,
            artifact_root=message.get("artifact_root"),
        )

    def status(self):
        return {"running": True, "accepting": self.accepting}

    def begin_stop(self):
        with self.lock:
            self.accepting = False
        schedules = getattr(self, "schedules", None)
        if schedules:
            schedules.stopping.set()
        tasks = getattr(self, "tasks", None)
        if tasks:
            tasks.begin_stop()

    def close(self):
        if self._closed:
            return
        self._closed = True
        self.begin_stop()
        seed, self.cas_seed = self.cas_seed, None
        if seed is not None:
            seed.close()
        tasks = getattr(self, "tasks", None)
        if tasks:
            tasks.close()
        for module in reversed(self._modules):
            try:
                module.close()
            except Exception as exc:
                logger.error("module close failed reason=%s", type(exc).__name__)
