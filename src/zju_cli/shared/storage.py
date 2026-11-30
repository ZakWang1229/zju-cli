"""Shared storage paths and atomic output helpers."""
from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
import os
import tempfile

from zju_cli.shared.errors import LocalFileError


def default_data_dir() -> Path:
    if os.name == "nt":
        return (
            Path(os.environ.get(
                "LOCALAPPDATA",
                Path.home() / "AppData" / "Local",
            ))
            / "zju-cli"
        )
    value = os.environ.get("XDG_STATE_HOME", "")
    root = (
        Path(value)
        if value and Path(value).is_absolute()
        else Path.home() / ".local" / "state"
    )
    return root / "zju-cli"


def output_path(value: str | Path, overwrite: bool) -> Path:
    target = Path(value).expanduser().absolute()
    if target.is_dir():
        raise LocalFileError(f"Target is a directory: {target}")
    if os.path.lexists(target) and not overwrite:
        raise LocalFileError(
            f"Target file already exists: {target}; use --overwrite to replace it"
        )
    return target


@contextmanager
def staged_output(target: Path, overwrite: bool):
    temporary = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix=f".{target.stem}-", suffix=target.suffix, dir=target.parent)
        os.close(fd)
        temporary = Path(name)
        yield temporary
        if overwrite:
            os.replace(temporary, target)
        else:
            os.link(temporary, target)
    except OSError as exc:
        raise LocalFileError(
            f"Output file cannot be written or already exists: {target}"
        ) from exc
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
