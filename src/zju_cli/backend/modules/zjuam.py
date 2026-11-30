"""Serialized CAS handshakes with operation-local application cookie jars."""
from copy import copy
from dataclasses import replace
from http.client import HTTPException
from html.parser import HTMLParser
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urljoin, urlsplit

from zju_cli.shared.config import Settings
from zju_cli.shared.errors import AuthenticationError, RemoteError
from zju_cli.backend.modules.cas_http import CasHttpSession

ZJUAM = "https://zjuam.zju.edu.cn"


class CasFormParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.forms: list[dict] = []
        self.current: dict | None = None

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag == "form":
            self.current = {
                "id": attributes.get("id"),
                "action": attributes.get("action"),
                "execution": None,
            }
            self.forms.append(self.current)
        elif tag == "input" and self.current is not None and attributes.get("name") == "execution":
            self.current["execution"] = attributes.get("value")

    def handle_endtag(self, tag):
        if tag == "form":
            self.current = None

    def login_form(self):
        candidates = [form for form in self.forms if form["execution"]]
        if not candidates:
            raise AuthenticationError("CAS login form is missing its execution token")
        return next((form for form in candidates if form["id"] == "fm1"), candidates[0])


def encrypt_password(password: str, modulus: str, exponent: str) -> str:
    # CAS uses raw RSA, matching security.js without PKCS#1 padding.
    message = int.from_bytes(password.encode("utf-8"), "big")
    return format(pow(message, int(exponent, 16), int(modulus, 16)), "x")


class CasAuth:
    def __init__(self, settings: Settings, session=None):
        self.settings = settings
        self._session = session

    def login(self) -> CasHttpSession:
        try:
            return self._login()
        except AuthenticationError:
            raise
        except (HTTPError, URLError, HTTPException, RemoteError) as exc:
            raise AuthenticationError("CAS login failed due to a network or service error") from exc

    def _login(self) -> CasHttpSession:
        if self._session is None:
            self._session = CasHttpSession(self.settings.timeout_seconds)
        session = self._session
        landing_url = ZJUAM + "/cas/login"
        _, raw, landing_url = session.request(landing_url)
        landing = urlsplit(landing_url)
        if (
            landing.hostname != "zjuam.zju.edu.cn"
            or landing.path != "/cas/login"
        ):
            # A central CAS cookie can issue a new service ticket without
            # presenting the password form again.
            return session
        parser = CasFormParser()
        parser.feed(raw.decode("utf-8", errors="replace"))
        form = parser.login_form()
        post_url = urljoin(landing_url, form["action"] or landing_url)
        parsed = urlsplit(post_url)
        if parsed.hostname != "zjuam.zju.edu.cn" or parsed.scheme != "https":
            raise AuthenticationError("CAS form has an invalid target URL")
        _, public, _ = session.json(ZJUAM + "/cas/v2/getPubKey")
        try:
            encrypted = encrypt_password(
                self.settings.password, public["modulus"], public["exponent"])
        except (KeyError, TypeError, ValueError) as exc:
            raise AuthenticationError("Invalid CAS public key") from exc
        body = urlencode({
            "username": self.settings.username,
            "password": encrypted,
            "authcode": "",
            "execution": form["execution"],
            "_eventId": "submit",
        }).encode("utf-8")
        _, _, final_url = session.request(
            post_url,
            method="POST",
            data=body,
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Referer": landing_url,
                "Origin": ZJUAM,
            },
        )
        if "/cas/login" in urlsplit(final_url).path:
            raise AuthenticationError("CAS login failed: invalid credentials or captcha required")
        return session


def is_cas_cookie(cookie):
    domain = cookie.domain.lstrip(".").lower()
    host = "zjuam.zju.edu.cn"
    domain_matches = host == domain or (
        cookie.domain_specified and host.endswith("." + domain))
    path = cookie.path or "/"
    path_matches = path == "/" or "/cas" == path or "/cas/".startswith(path.rstrip("/") + "/")
    return domain_matches and path_matches


class AuthManager:
    def __init__(self, settings, *, clock=time.monotonic, session_factory=CasHttpSession):
        self.settings = settings
        self.clock = clock
        self.session_factory = session_factory
        self.lock = threading.Lock()
        self.failed_until = 0
        self.last_result = None
        self.closed = False

    def new_session(self, timeout=None):
        with self.lock:
            if self.closed:
                raise AuthenticationError("Authentication module is closed")
            if self.clock() < self.failed_until:
                raise AuthenticationError("CAS login is cooling down; retry later")
            settings = replace(self.settings, timeout_seconds=(
                self.settings.timeout_seconds if timeout is None else timeout))
            session = self.session_factory(settings.timeout_seconds)
            auth = CasAuth(settings, session)
            try:
                auth.login()
                if not any(is_cas_cookie(c) for c in session.cookies):
                    raise AuthenticationError(
                        "CAS login did not return a reusable CAS cookie")
                self.last_result = "success"
            except AuthenticationError:
                session.close()
                self.failed_until = self.clock() + 30
                self.last_result = "authentication_failed"
                raise
            return session

    def close(self):
        with self.lock:
            self.closed = True
            self.failed_until = 0

    def status(self):
        with self.lock:
            return {
                "authenticated": self.last_result == "success",
                "last_result": self.last_result,
                "cooldown_seconds": max(
                    0, self.failed_until - self.clock()),
            }


class ZjuamModule:
    def __init__(self, daemon, config, *, auth=None):
        self.daemon = daemon
        self.config = config
        self.manager = auth or AuthManager(config)
        daemon.command_registry.register(
            "zjuam.status",
            self.status,
            parameters_schema={},
        )

    def new_session(self, timeout=None):
        return self.manager.new_session(timeout)

    def status(self):
        return self.manager.status()

    def close(self):
        close = getattr(self.manager, "close", None)
        if close is not None:
            close()
