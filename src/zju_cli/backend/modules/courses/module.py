"""Courses site service composition and lifecycle."""
from functools import partial
import threading
import weakref

from zju_cli.shared.errors import AuthenticationError, SessionExpired

from .autosign import AutosignService
from .adapter import CoursesAdapter, _login_courses_session
from .homework import HomeworkService
from .materials import MaterialsService


COURSES_SCHEMAS = {
    "courses.todos": {},
    "courses.list": {
        "keyword": str,
        "statuses": (list, type(None)),
    },
    "courses.homework.list": {
        "course_id": str,
        "include_submission": bool,
    },
    "courses.homework.submit": {
        "activity_id": str,
        "file_path": str,
        "comment": str,
    },
    "courses.homework.retract": {"activity_id": str},
    "courses.materials.list": {"course_id": str},
    "courses.materials.download": {
        "course_id": str,
        "out": str,
        "file_ids": (list, type(None)),
        "overwrite": bool,
    },
    "courses.materials.sync": {
        "course_id": str,
        "out": str,
        "file_ids": (list, type(None)),
        "overwrite": bool,
    },
    "courses.autosign.start": {
        "settings": (dict, type(None)),
        "interval": (int, float, type(None)),
        "config": (dict, type(None)),
    },
    "courses.autosign.stop": {},
    "courses.autosign.status": {},
    "courses.autosign.list": {},
    "courses.autosign.discover": {},
    "courses.autosign.history": {"date": (str, type(None))},
    "courses.autosign.answer": {
        "activity_id": str,
        "code": str,
    },
    "courses.autosign.check": {},
}


def todos(module):
    return module._read(
        lambda session: CoursesAdapter(session).todos())


def list_courses(module, keyword="", statuses=None):
    return module._read(
        lambda session: CoursesAdapter(session).courses(
            keyword, statuses))


def register_commands(module):
    daemon = module.daemon
    registrar = daemon.command_registry.register
    task_registrar = daemon.tasks.register_task_handler
    commands = {
        "courses.todos": partial(todos, module),
        "courses.list": partial(list_courses, module),
        "courses.homework.list": module.homework_service.homework,
        "courses.homework.submit": module.homework_service.submit,
        "courses.homework.retract": module.homework_service.retract,
        "courses.materials.list": module.materials_service.list,
        "courses.autosign.start": module.autosign_service.start,
        "courses.autosign.stop": module.autosign_service.stop,
        "courses.autosign.status": module.autosign_service.status,
        "courses.autosign.list": module.autosign_service.list,
        "courses.autosign.discover": module.autosign_service.discover,
        "courses.autosign.history": module.autosign_service.history,
    }
    for name, handler in commands.items():
        if name in {
            "courses.homework.submit",
            "courses.homework.retract",
            "courses.autosign.start",
        }:
            task_registrar(
                name,
                handler,
                durable=True,
                parameters_schema=COURSES_SCHEMAS[name],
            )
        else:
            registrar(
                name,
                handler,
                parameters_schema=COURSES_SCHEMAS[name],
            )

    daemon.tasks.register_task_handler(
        "courses.materials.download",
        module.materials_service.transfer,
        mode="job",
        durable=True,
        parameters_schema=COURSES_SCHEMAS["courses.materials.download"],
    )
    daemon.tasks.register_task_handler(
        "courses.materials.sync",
        partial(module.materials_service.transfer, sync=True),
        mode="job",
        durable=True,
        parameters_schema=COURSES_SCHEMAS["courses.materials.sync"],
    )
    daemon.tasks.register_task_handler(
        "courses.autosign.answer",
        module.autosign_service.answer,
        durable=True,
        transient_fields=("code",),
        serial_group="courses.autosign.answer",
        parameters_schema=COURSES_SCHEMAS["courses.autosign.answer"],
    )
    daemon.tasks.register_task_handler(
        "courses.autosign.check",
        module.autosign_service.check,
        mode="job",
        durable=True,
        resumable=True,
        serial_group="courses.autosign.check",
        parameters_schema=COURSES_SCHEMAS["courses.autosign.check"],
    )


class CoursesModule:
    def __init__(self, daemon, config):
        self.daemon = daemon
        self.config = config
        self._lock = threading.Lock()
        self._local = threading.local()
        self._sessions = weakref.WeakSet()
        self.homework_service = HomeworkService(
            config,
            read=self._read,
            session=self._courses_session,
        )
        self.materials_service = MaterialsService(
            config,
            self._read,
            check=lambda: daemon.task.check_cancelled(),
        )
        self._session_seed = None
        self.autosign_service = None
        try:
            seed = getattr(daemon, "cas_seed", None)
            if seed is not None:
                initial = seed.clone(config.timeout_seconds)
                try:
                    self._session_seed = _login_courses_session(initial)
                except BaseException:
                    initial.close()
                    raise
            self.autosign_service = AutosignService(
                daemon,
                config,
                courses=self,
                initial_session=(
                    self._session_seed.clone()
                    if self._session_seed is not None else None
                ),
            )
            register_commands(self)
        except BaseException:
            self.close()
            raise

    def _open_session(self, timeout):
        for cas_refresh in (False, True):
            session = self.daemon.zjuam.new_session(timeout)
            try:
                return _login_courses_session(session)
            except SessionExpired as exc:
                session.close()
                if cas_refresh:
                    raise AuthenticationError(
                        "Courses login remained unavailable after CAS refresh"
                    ) from exc
            except Exception:
                session.close()
                raise

    def new_session(self, timeout=None):
        return self._open_session(
            self.config.timeout_seconds if timeout is None else timeout,
        )

    def _courses_session(self, *, refresh=False):
        with self._lock:
            current = getattr(self._local, "session", None)
            source = getattr(self._local, "source", None)
            # Each thread owns its cookie jar. Only a failure from the
            # current seed requires another login.
            if self._session_seed is None or (refresh and source is self._session_seed):
                replacement = self._open_session(self.config.timeout_seconds)
                previous, self._session_seed = self._session_seed, replacement
                if previous is not None:
                    previous.close()
            if current is None or source is not self._session_seed:
                self._local.session = self._session_seed.clone()
                self._local.source = self._session_seed
                self._sessions.add(self._local.session)
                if current is not None:
                    current.close()
            return self._local.session

    def _read(self, operation):
        try:
            return operation(self._courses_session())
        except SessionExpired:
            return operation(self._courses_session(refresh=True))

    def restore(self):
        self.autosign_service.restore()

    def close(self):
        autosign_service, self.autosign_service = (
            self.autosign_service,
            None,
        )
        if autosign_service is not None:
            autosign_service.close()
        with self._lock:
            sessions = list(self._sessions)
            self._sessions.clear()
            seed, self._session_seed = self._session_seed, None
        if seed is not None:
            seed.close()
        for session in sessions:
            session.close()
