from http.cookiejar import Cookie
import unittest
from unittest.mock import patch
from urllib.error import URLError

from zju_cli.backend.modules.zjuam import AuthManager, ZJUAM, is_cas_cookie
from zju_cli.backend.modules.cas_http import CasHttpSession
from zju_cli.shared.config import Settings
from zju_cli.shared.errors import AuthenticationError, RemoteError


def cookie(domain, path="/", name="CASTGC"):
    return Cookie(0, name, "secret", None, False, domain, True, domain.startswith("."),
                  path, True, True, None, True, None, None, {})


class AuthManagerTests(unittest.TestCase):
    def test_login_network_error_becomes_authentication_failure(self):
        session = CasHttpSession()
        session.request = lambda *args, **kwargs: (_ for _ in ()).throw(URLError("offline"))
        manager = AuthManager(Settings("student", "password"))
        with patch("zju_cli.backend.modules.zjuam.CasHttpSession", return_value=session):
            with self.assertRaises(AuthenticationError):
                manager.new_session()
        self.assertEqual(manager.status()["last_result"], "authentication_failed")
        self.assertGreater(manager.status()["cooldown_seconds"], 0)

    def test_failed_login_discards_partial_cas_cookies(self):
        class FakeHttp(CasHttpSession):
            def request(self, *args, **kwargs):
                self.cookies.set_cookie(cookie(".zju.edu.cn"))
                raise URLError("offline")

        session = FakeHttp(30)
        manager = AuthManager(
            Settings("student", "password"),
            session_factory=lambda timeout: session,
        )
        with self.assertRaises(AuthenticationError):
            manager.new_session()
        self.assertEqual(list(session.cookies), [])

    def test_new_sessions_receive_independent_cas_cookies(self):
        sessions = []
        posts = []
        class FakeHttp(CasHttpSession):
            def __init__(self, timeout):
                super().__init__(timeout)
                self.landing = None
                sessions.append(self)
            def request(self, url, *, method="GET", **kwargs):
                if method == "POST":
                    posts.append(1)
                    self.cookies.set_cookie(cookie(".zju.edu.cn"))
                    return 200, b"", ZJUAM + "/"
                self.landing = url
                if not any(c.name == "CASTGC" for c in self.cookies):
                    return 200, b'<form><input name="execution" value="one"></form>', "https://zjuam.zju.edu.cn/cas/login"
                return 200, b"", ZJUAM + "/"
            def json(self, url, **kwargs):
                return 200, {"modulus": "ca1", "exponent": "11"}, url
        manager = AuthManager(Settings("student", "password"), session_factory=FakeHttp)
        first = manager.new_session()
        second = manager.new_session()
        first.cookies.set_cookie(cookie("courses.zju.edu.cn", name="site"))
        self.assertEqual(len(posts), 2)
        self.assertEqual(len({id(s.cookies) for s in (first, second)}), 2)
        self.assertEqual([c.name for c in first.cookies], ["CASTGC", "site"])
        self.assertEqual([c.name for c in second.cookies], ["CASTGC"])
        self.assertNotIn("site", [c.name for c in second.cookies])

    def test_domain_and_path_matching(self):
        self.assertTrue(is_cas_cookie(cookie(".zju.edu.cn")))
        self.assertTrue(is_cas_cookie(cookie("zjuam.zju.edu.cn", "/cas")))
        self.assertFalse(is_cas_cookie(cookie("courses.zju.edu.cn")))
        self.assertFalse(is_cas_cookie(cookie("evilzju.edu.cn")))
        self.assertFalse(is_cas_cookie(cookie("zjuam.zju.edu.cn", "/castle")))

    def test_cas_login_cookie_snapshot_excludes_site_cookies(self):
        manager = AuthManager(Settings("student", "password"))
        jars = []
        class FakeAuth:
            def __init__(self, settings, session):
                self._session = session
            def login(self):
                jars.append(self._session.cookies)
                self._session.cookies.set_cookie(cookie(".zju.edu.cn"))
                self._session.cookies.set_cookie(cookie("courses.zju.edu.cn", name="site"))
                return self._session
        with patch("zju_cli.backend.modules.zjuam.CasAuth", FakeAuth):
            first = manager.new_session()
            second = manager.new_session()
        self.assertIsNot(first.cookies, second.cookies)
        self.assertEqual(len(jars), 2)
        self.assertEqual(
            [[c.name for c in jar] for jar in jars],
            [["CASTGC", "site"], ["CASTGC", "site"]],
        )

    def test_only_authentication_failure_has_cooldown(self):
        now = [0]
        class FakeHttp(CasHttpSession):
            def __init__(self, timeout):
                super().__init__(timeout)
                self.cookies.set_cookie(cookie(".zju.edu.cn"))

        manager = AuthManager(
            Settings("student", "password"),
            clock=lambda: now[0],
            session_factory=FakeHttp,
        )
        with patch("zju_cli.backend.modules.zjuam.CasAuth.login", side_effect=[
                RemoteError("network"),
                AuthenticationError("credentials"),
                None,
            ]) as authenticate:
            with self.assertRaises(RemoteError):
                manager.new_session()
            with self.assertRaises(AuthenticationError):
                manager.new_session()
            with self.assertRaises(AuthenticationError):
                manager.new_session()
            self.assertEqual(authenticate.call_count, 2)
            now[0] = 31
            manager.new_session()
            self.assertEqual(authenticate.call_count, 3)
