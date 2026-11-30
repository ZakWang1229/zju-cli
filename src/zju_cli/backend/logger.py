"""Foreground daemon logging."""
from __future__ import annotations

from datetime import datetime
import logging
import sys
from zoneinfo import ZoneInfo


class ZonedFormatter(logging.Formatter):
    def __init__(self, timezone):
        super().__init__("%(asctime)s %(levelname)s %(name)s: %(message)s")
        self.zone = ZoneInfo(timezone)

    def formatTime(self, record, datefmt=None):
        return datetime.fromtimestamp(
            record.created,
            self.zone,
        ).isoformat(timespec="milliseconds")


def configure_logging(
    *,
    level: str = "INFO",
    timezone: str = "Asia/Shanghai",
) -> logging.Logger:
    logger = logging.getLogger("zju_cli")
    logger.setLevel(getattr(logging, level.upper()))
    logger.propagate = False
    shutdown_logging(logger)
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(ZonedFormatter(timezone))
    logger.addHandler(handler)
    return logger


def shutdown_logging(logger: logging.Logger) -> None:
    """Remove and close each handler owned by the daemon logger once."""
    for handler in logger.handlers[:]:
        logger.removeHandler(handler)
        handler.close()
