from __future__ import annotations

import math
import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import dotenv_values

from zju_cli.shared.errors import ConfigError


def read_dotenv(path: Path) -> dict[str, str]:
    try:
        with path.open("r", encoding="utf-8-sig") as stream:
            values = dotenv_values(stream=stream)
    except FileNotFoundError as exc:
        raise ConfigError(f"Configuration file does not exist: {path}") from exc
    except (OSError, UnicodeError) as exc:
        raise ConfigError(f"Configuration file cannot be read: {path}") from exc
    return {key: value for key, value in values.items() if value is not None}


def _read_optional_dotenv(path: Path) -> dict[str, str]:
    return read_dotenv(path) if path.is_file() else {}


def default_config_path() -> Path:
    return Path.home() / ".secrets" / "zju-cli" / ".env"


@dataclass(frozen=True)
class Settings:
    username: str
    password: str = field(repr=False)
    timeout_seconds: float = 30
    ffmpeg_bin: str = "ffmpeg"
    log_level: str = "INFO"
    cc98_username: str = ""
    cc98_password: str = field(default="", repr=False)
    cc98_webvpn_mode: str = "auto"
    log_timezone: str = "Asia/Shanghai"

    @classmethod
    def load(cls, config_path: Path | None = None, timeout: float | None = None) -> Settings:
        if config_path is not None:
            values = read_dotenv(config_path)
        else:
            values = _read_optional_dotenv(default_config_path())

        def value(key: str, default: str = "") -> str:
            return os.environ.get(key, values.get(key, default))

        user, password = value("ZJU_USER"), value("ZJU_PASS")
        if not user or not password:
            raise ConfigError(
                "ZJU_USER and ZJU_PASS are not configured; set environment "
                f"variables or write them to {default_config_path()}"
            )
        try:
            request_timeout = timeout if timeout is not None else float(value("ZJU_HTTP_TIMEOUT", "30"))
            if not math.isfinite(request_timeout) or request_timeout <= 0:
                raise ValueError
        except (ValueError, TypeError) as exc:
            raise ConfigError("HTTP timeout must be a finite positive number") from exc
        level = value("ZJU_LOG_LEVEL", "INFO").upper()
        if level not in {"DEBUG", "INFO", "WARNING", "ERROR"}:
            raise ConfigError("ZJU_LOG_LEVEL is invalid")
        mode = value("CC98_WEBVPN_MODE", "auto")
        if mode not in {"auto", "direct", "vpn"}:
            raise ConfigError("CC98_WEBVPN_MODE must be auto, direct, or vpn")
        zone = value("ZJU_LOG_TIMEZONE", "Asia/Shanghai")
        if zone not in {"Asia/Shanghai", "UTC"}:
            raise ConfigError("ZJU_LOG_TIMEZONE must be Asia/Shanghai or UTC")
        return cls(
            user,
            password,
            timeout_seconds=request_timeout,
            ffmpeg_bin=value("FFMPEG_BIN", "ffmpeg"),
            log_level=level,
            cc98_username=value("CC98_USERNAME"),
            cc98_password=value("CC98_PASSWORD"),
            cc98_webvpn_mode=mode,
            log_timezone=zone,
        )
