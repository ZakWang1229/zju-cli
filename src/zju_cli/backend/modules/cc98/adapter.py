"""Shared CC98 authentication and HTTP request primitives."""
import math
import re
import time

import httpx

from zju_cli.backend.modules.webvpn import convert_url
from zju_cli.shared.errors import (
    AuthenticationError,
    InputError,
    RemoteError,
    SessionExpired,
)


API = "https://api.cc98.org"
TOKEN = "https://openid.cc98.org/connect/token"
CLIENT_ID = "9a1fd200-8687-44b1-4c20-08d50a96e5cd"
CLIENT_SECRET = "8b53f727-08e2-4509-8857-e34bf92b27f2"


def network_error(exc):
    return type(exc).__name__


def identifier(value) -> str:
    if value is None or value == "":
        raise InputError("Missing ID")
    text = str(value)
    if not re.fullmatch(r"[A-Za-z0-9_-]+", text):
        raise InputError(
            "ID may only contain letters, digits, underscores, and hyphens"
        )
    return text


class Cc98HttpClient:
    """OAuth token, route fallback, JSON, and request primitives."""

    def __init__(self, config, route):
        self.config = config
        self.route_client = route
        self.tokens = {}

    @property
    def vpn(self):
        return self.route_client.vpn

    @property
    def transport(self):
        return (
            self.vpn.client
            if self.route_client.route == "vpn"
            else self.route_client.direct
        )

    def initialize(self):
        if self.route_client.mode == "vpn":
            self.route_client.use_vpn()

    def target(self, url):
        return (
            convert_url(url)
            if self.route_client.route == "vpn"
            else url
        )

    def request(self, method, url, **kwargs):
        self.initialize()
        return self.route_client.request(method, url, **kwargs)

    def fetch_token(self, grant, **fields):
        response = self.route_client.request(
            "POST",
            TOKEN,
            data={
                "grant_type": grant,
                "client_id": CLIENT_ID,
                "client_secret": CLIENT_SECRET,
                "scope": "cc98-api openid offline_access",
                **fields,
            },
        )
        if response.status_code >= 500:
            response.raise_for_status()
        try:
            result = response.json()
        except ValueError:
            result = {}
        if (
            not isinstance(result, dict)
            or not response.is_success
            or not isinstance(result.get("access_token"), str)
        ):
            if grant == "refresh_token":
                return None
            raise AuthenticationError(
                f"CC98 login failed (HTTP {response.status_code})"
            )
        try:
            expires = float(result.get("expires_in", 3600))
            if not math.isfinite(expires) or expires <= 0:
                raise ValueError
        except (TypeError, ValueError) as exc:
            raise RemoteError(
                "Invalid CC98 token lifetime"
            ) from exc
        return {
            "access": result["access_token"],
            "refresh": result.get("refresh_token"),
            "expires": (
                time.monotonic()
                + expires
                - min(60, expires / 2)
            ),
        }

    def ensure_token(self):
        route = self.route_client.route
        token = self.tokens.get(route)
        if token and token["expires"] > time.monotonic():
            return token["access"]
        refreshed = (
            self.fetch_token(
                "refresh_token",
                refresh_token=token["refresh"],
            )
            if token and token.get("refresh")
            else None
        )
        if refreshed is None:
            refreshed = self.fetch_token(
                "password",
                username=self.config.cc98_username,
                password=self.config.cc98_password,
            )
        self.tokens[route] = refreshed
        return refreshed["access"]

    def json(self, method, path, *, params=None, search=False):
        method = method.upper()
        if method == "GET":
            return self.get(path, params=params, search=search)
        if method == "POST":
            return self.send(path)
        raise InputError("Unsupported CC98 HTTP method")

    def send(self, path):
        """Send one authenticated JSON write without replaying it."""
        self.initialize()
        token = self.ensure_token()
        response = self.route_client.request(
            "POST",
            API + path,
            content=b"",
            headers={
                "Authorization": "Bearer " + token,
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
        )
        if response.status_code == 401:
            raise SessionExpired("CC98 session expired")
        response.raise_for_status()
        try:
            return response.json()
        except ValueError:
            text = response.text.strip()
            if not text:
                raise RemoteError("CC98 returned an empty response")
            return text

    def paged(self, path, *, offset=0, size=20, params=None):
        values = {"from": offset, "size": size, **(params or {})}
        return self.get(path, params=values)

    def get(self, path, params=None, search=False):
        self.initialize()
        try:
            return self._get(path, params, search)
        except httpx.RequestError as exc:
            if (
                self.route_client.mode != "auto"
                or self.route_client.route == "vpn"
            ):
                raise RemoteError(
                    "CC98 network request failed: "
                    + network_error(exc)
                ) from exc
            self.route_client.use_vpn()
            try:
                return self._get(path, params, search)
            except httpx.HTTPError as fallback:
                raise RemoteError(
                    "CC98 WebVPN fallback failed: "
                    + network_error(fallback)
                ) from fallback
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 401:
                raise SessionExpired("CC98 session expired") from exc
            if (
                self.route_client.mode == "auto"
                and self.route_client.route != "vpn"
                and exc.response.status_code >= 500
            ):
                self.route_client.use_vpn()
                try:
                    return self._get(path, params, search)
                except httpx.HTTPError as fallback:
                    raise RemoteError(
                        "CC98 WebVPN fallback failed: "
                        + network_error(fallback)
                    ) from fallback
            raise RemoteError(
                "CC98 network request failed: "
                + network_error(exc)
            ) from exc

    def _get(self, path, params, search):
        response = None
        for attempt in range(3):
            route = self.route_client.route
            token = self.ensure_token()
            response = self.route_client.request(
                "GET",
                API + path,
                params=params,
                headers={"Authorization": "Bearer " + token},
            )
            if self.route_client.route != route:
                continue
            if response.status_code == 401 and attempt < 2:
                self.tokens.pop(route, None)
                continue
            if (
                response.status_code == 429
                and search
                and attempt == 0
            ):
                try:
                    delay = min(
                        60,
                        max(
                            1,
                            float(
                                response.headers.get(
                                    "retry-after", "5"
                                )
                            ),
                        ),
                    )
                    if not math.isfinite(delay):
                        delay = 5
                except ValueError:
                    delay = 5
                time.sleep(delay)
                continue
            break
        response.raise_for_status()
        try:
            return response.json()
        except ValueError as exc:
            raise RemoteError(
                "CC98 returned non-JSON content"
            ) from exc

    def close(self):
        self.tokens.clear()
        self.route_client.close()


Client = Cc98HttpClient
