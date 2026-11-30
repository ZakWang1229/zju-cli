from http.cookiejar import Cookie, CookieJar
import unittest

from zju_cli.backend.modules.classroom import (
    TGMEDIA,
    _login_cmc_session,
)
from zju_cli.backend.modules.courses.adapter import (
    COURSES,
    _login_courses_session,
)
from zju_cli.shared.errors import AuthenticationError, SessionExpired


def cookie(domain, name, value):
    return Cookie(
        0,
        name,
        value,
        None,
        False,
        domain,
        True,
        domain.startswith("."),
        "/",
        True,
        True,
        None,
        True,
        None,
        None,
        {},
    )


class FakeSession:
    def __init__(self, response):
        self.timeout = 30
        self.cookies = CookieJar()
        self.response = response
        self.requests = []

    def request(self, url, **kwargs):
        self.requests.append(url)
        return 200, b"", self.response


class SiteSessionTests(unittest.TestCase):
    def test_courses_completes_its_own_login(self):
        session = FakeSession(COURSES + "/dashboard")
        self.assertIs(_login_courses_session(session), session)
        self.assertEqual(session.requests, [COURSES + "/login"])

    def test_courses_login_rejects_unfinished_cas_redirect(self):
        session = FakeSession("https://zjuam.zju.edu.cn/cas/login")
        with self.assertRaises(SessionExpired):
            _login_courses_session(session)

    def test_cmc_login_owns_jwt_user_parsing(self):
        session = FakeSession(TGMEDIA + "/")
        session.cookies.set_cookie(
            cookie("tgmedia.cmc.zju.edu.cn", "JWTUser", '{"sub":"user-1"}')
        )
        self.assertIs(_login_cmc_session(session), session)
        self.assertEqual(session.user_id, "user-1")
        self.assertEqual(session.requests, [TGMEDIA + "/"])

    def test_cmc_login_without_user_is_authentication_failure(self):
        session = FakeSession(TGMEDIA + "/")
        with self.assertRaises(AuthenticationError):
            _login_cmc_session(session)


if __name__ == "__main__":
    unittest.main()
