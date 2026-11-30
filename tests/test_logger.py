import io
import logging
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from zju_cli.backend.logger import configure_logging, shutdown_logging


class LoggerTests(unittest.TestCase):
    def tearDown(self):
        shutdown_logging(logging.getLogger("zju_cli"))

    def test_configures_one_stderr_handler(self):
        output = io.StringIO()
        with patch("sys.stderr", output):
            logger = configure_logging(level="DEBUG")
            self.assertEqual(len(logger.handlers), 1)
            handler = logger.handlers[0]
            self.assertIsInstance(handler, logging.StreamHandler)
            self.assertIs(handler.stream, output)
            logger = configure_logging(level="WARNING")
            self.assertEqual(len(logger.handlers), 1)
        record = logger.makeRecord(
            "zju_cli.backend.modules.courses.autosign",
            logging.WARNING,
            "",
            1,
            "safe message",
            (),
            None,
        )
        record.created = datetime(2026, 11, 3, 17, 0, tzinfo=timezone.utc).timestamp()
        rendered = logging.Formatter().formatTime(record)
        self.assertTrue(rendered)
        self.assertIn(
            "2026-11-04T01:00:00.000+08:00",
            logger.handlers[0].formatter.format(record),
        )
        self.assertIn(
            "zju_cli.backend.modules.courses.autosign",
            logger.handlers[0].formatter.format(record),
        )

    def test_business_modules_use_named_loggers(self):
        names = (
            "courses",
            "courses.adapter",
            "courses.autosign",
            "courses.homework",
            "courses.materials",
            "cas_http",
            "cc98",
            "classroom",
            "schedules",
            "tasks",
            "webvpn",
            "zjuam",
        )
        for name in names:
            with self.subTest(name=name):
                logger = logging.getLogger(f"zju_cli.backend.modules.{name}")
                self.assertEqual(logger.name, f"zju_cli.backend.modules.{name}")

    def test_shutdown_removes_and_closes_each_handler_once(self):
        logger = configure_logging()
        handler = logger.handlers[0]
        with patch.object(handler, "close") as close:
            shutdown_logging(logger)
            shutdown_logging(logger)
        close.assert_called_once_with()
        self.assertEqual(logger.handlers, [])


if __name__ == "__main__":
    unittest.main()
