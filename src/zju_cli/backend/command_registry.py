"""Command registration, metadata, validation, and dispatch."""
from contextvars import ContextVar
from dataclasses import dataclass

from zju_cli.shared.errors import InputError

dispatch_artifact_root = ContextVar(
    "zju_dispatch_artifact_root", default=None)


@dataclass(frozen=True)
class Command:
    name: str
    handler: object
    mode: str = "request"
    durable: bool = False
    resumable: bool = False
    version: int = 1
    serial_group: str | None = None
    transient_fields: tuple[str, ...] = ()
    parameters_schema: tuple[tuple[str, tuple[type, ...]], ...] = ()


class CommandRegistry:
    def __init__(self):
        self._commands = {}
        self._registration_closed = False

    def register(self, name, handler, *, mode="request", durable=False,
                 resumable=False, version=1, serial_group=None,
                 transient_fields=(), parameters_schema=None):
        if self._registration_closed:
            raise RuntimeError("Command registration is closed")
        schema = tuple(
            (
                parameter,
                expected if isinstance(expected, tuple) else (expected,),
            )
            for parameter, expected in (parameters_schema or {}).items()
        )
        self._commands[name] = Command(
            name,
            handler,
            mode,
            durable,
            resumable,
            version,
            serial_group,
            tuple(transient_fields),
            schema,
        )

    def close_registration(self):
        self._registration_closed = True

    def command_list(self):
        commands = list(self._commands.values())
        return {
            "commands": sorted(command.name for command in commands),
            "metadata": {
                command.name: {
                    "mode": command.mode,
                    "durable": command.durable,
                    "resumable": command.resumable,
                    "version": command.version,
                    "serial_group": command.serial_group,
                    "transient_fields": list(command.transient_fields),
                    "parameters_schema": {
                        name: [kind.__name__ for kind in expected]
                        for name, expected in command.parameters_schema
                    },
                }
                for command in commands
            },
        }

    def command(self, name):
        return self._commands.get(name)

    def dispatch(
        self,
        name,
        parameters,
        *,
        artifact_root=None,
    ):
        if (not isinstance(name, str) or not isinstance(parameters, dict)
                or any(not isinstance(key, str) for key in parameters)):
            raise InputError("Invalid command or parameters")
        command = self._commands.get(name)
        if command is None:
            raise InputError("Unknown command")
        validate_parameters(command, parameters)
        token = dispatch_artifact_root.set(artifact_root)
        try:
            return command.handler(**parameters)
        finally:
            dispatch_artifact_root.reset(token)


def validate_parameters(command, parameters):
    schema = dict(command.parameters_schema)
    if not schema:
        return
    unknown = set(parameters) - set(schema)
    if unknown:
        raise InputError(
            "Unknown parameter: " + ", ".join(sorted(unknown))
        )
    for name, expected in schema.items():
        if name not in parameters:
            continue
        if type(parameters[name]) not in expected:
            names = " or ".join(kind.__name__ for kind in expected)
            raise InputError(
                f"Invalid parameter '{name}'; expected {names}"
            )
