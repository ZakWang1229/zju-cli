import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError

from zju_cli.backend.modules.zjuam import CasFormParser, encrypt_password
from zju_cli.backend.modules.cas_http import CasHttpSession
from zju_cli.shared.config import Settings, default_config_path, read_dotenv
from zju_cli.shared.errors import ConfigError, RemoteError


class HttpAuthConfigTests(unittest.TestCase):
    def test_missing_dotenv_raises_config_error(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(ConfigError):
                read_dotenv(Path(directory) / "missing.env")

    def test_dotenv_parser_handles_export_quotes_bom_and_invalid_lines(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.env"
            path.write_text(
                "\ufeff# comment\n"
                " ZJU_USER = student \n"
                "export ZJU_PASS='secret value'\n"
                'CC98_USERNAME="quoted"\n'
                "EMPTY=\n"
                "IGNORED_LINE\n",
                encoding="utf-8",
            )
            self.assertEqual(
                read_dotenv(path),
                {
                    "ZJU_USER": "student",
                    "ZJU_PASS": "secret value",
                    "CC98_USERNAME": "quoted",
                    "EMPTY": "",
                },
            )

    def test_html_form_parser_selects_fm1_and_decodes_entities(self):
        form = CasFormParser()
        form.feed('<form action="/other"></form><form action="/cas/login?a=1&amp;b=2" id="fm1">'
                  '<input value="token" name="execution"></form>')
        self.assertEqual(form.login_form()["execution"], "token")
        self.assertEqual(form.login_form()["action"], "/cas/login?a=1&b=2")

    def test_rsa_known_vector(self):
        self.assertEqual(encrypt_password("A", "ca1", "11"), "ae6")

    def test_http_error_is_returned_without_auth_interpretation(self):
        session = CasHttpSession()
        session.opener = Mock()
        session.opener.open.side_effect = HTTPError("https://example/api?token=secret", 401, "error", {}, io.BytesIO())
        with self.assertRaises(HTTPError) as raised:
            session.request("https://example/api?token=secret")
        self.assertEqual(raised.exception.code, 401)

    def test_network_error_is_returned_without_auth_interpretation(self):
        session = CasHttpSession()
        session.opener = Mock()
        session.opener.open.side_effect = URLError("https://example/api?token=secret")
        with self.assertRaises(URLError):
            session.request("https://example/api?token=secret")

    def test_json_returns_final_url_without_auth_interpretation(self):
        session = CasHttpSession()
        raw = json.dumps({"ok": True}).encode()
        final = "https://zjuam.zju.edu.cn/cas/login"
        with patch.object(session, "request", return_value=(200, raw, final)):
            self.assertEqual(
                session.json("https://example/api"),
                (200, {"ok": True}, final),
            )

    def test_empty_204_is_successful_mutation(self):
        session = CasHttpSession()
        with patch.object(session, "request", return_value=(204, b"", "https://example/api")):
            self.assertEqual(
                session.json("https://example/api", method="PUT", body={}),
                (204, {}, "https://example/api"),
            )

    def test_json_does_not_interpret_token_messages(self):
        session = CasHttpSession()
        raw = json.dumps({"msg": "未传入token"}).encode()
        with patch.object(session, "request", return_value=(200, raw, "https://example/api")):
            self.assertEqual(
                session.json("https://example/api"),
                (200, {"msg": "未传入token"}, "https://example/api"),
            )

    def test_environment_overrides_dotenv_for_all_settings(self):
        with tempfile.TemporaryDirectory() as directory, patch("zju_cli.shared.config.Path.home", return_value=Path(directory)):
            config = Path(directory) / "config.env"
            config.write_text("ZJU_USER=file\nZJU_PASS=private\nZJU_HTTP_TIMEOUT=15\n", encoding="utf-8")
            with patch.dict(os.environ, {"ZJU_USER": "environment"}, clear=True):
                settings = Settings.load(config)
            self.assertEqual(settings.username, "environment")
            self.assertEqual(settings.timeout_seconds, 15)
            self.assertNotIn("private", repr(settings))

    def test_default_credentials_are_loaded_from_secrets_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            with patch("zju_cli.shared.config.Path.home", return_value=home), \
                 patch.dict(os.environ, {}, clear=True):
                credentials = default_config_path()
            self.assertEqual(
                credentials,
                home / ".secrets" / "zju-cli" / ".env",
            )
            credentials.parent.mkdir(parents=True)
            credentials.write_text("ZJU_USER=student\nZJU_PASS=sample\n", encoding="utf-8")
            with patch("zju_cli.shared.config.Path.home", return_value=home), \
                 patch.dict(os.environ, {}, clear=True):
                settings = Settings.load()
            self.assertEqual(settings.username, "student")
            self.assertEqual(settings.password, "sample")

    def test_nan_timeout_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory, patch("zju_cli.shared.config.Path.home", return_value=Path(directory)):
            config = Path(directory) / "config.env"
            config.write_text("ZJU_USER=u\nZJU_PASS=p\nZJU_HTTP_TIMEOUT=nan\n", encoding="utf-8")
            with patch.dict(os.environ, {}, clear=True), self.assertRaises(ConfigError):
                Settings.load(config)

    def test_working_directory_dotenv_is_not_an_implicit_source(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            working = home / "worker"
            working.mkdir()
            (working / ".env").write_text("ZJU_USER=other\nZJU_PASS=other\n", encoding="utf-8")
            with patch("zju_cli.shared.config.Path.home", return_value=home), \
                 patch("zju_cli.shared.config.Path.cwd", return_value=working), \
                 patch.dict(os.environ, {}, clear=True), \
                 self.assertRaises(ConfigError):
                Settings.load()
