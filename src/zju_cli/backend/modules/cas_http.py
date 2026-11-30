"""CAS-backed HTTP cookie session."""
from __future__ import annotations

from copy import copy
import json
import logging
from http.cookiejar import CookieJar
from urllib.error import HTTPError
from urllib.request import HTTPCookieProcessor, Request, build_opener

from zju_cli.shared.errors import RemoteError

logger = logging.getLogger(__name__)

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124 Safari/537.36"


class CasHttpSession:
    def __init__(self, timeout: float = 30):
        self.timeout = timeout
        self.cookies = CookieJar()
        self.opener = build_opener(HTTPCookieProcessor(self.cookies))

    def close(self):
        self.cookies.clear()

    def clone(self, timeout=None):
        session = type(self)(
            self.timeout if timeout is None else timeout)
        for cookie in self.cookies:
            session.cookies.set_cookie(copy(cookie))
        return session

    def download(self, url, stream, *, check=None):
        request = Request(url, headers={"User-Agent": UA})
        try:
            with self.opener.open(request, timeout=self.timeout) as response:
                count = 0
                while True:
                    if check:
                        check()
                    chunk = response.read(1024 * 1024)
                    if not chunk:
                        break
                    stream.write(chunk)
                    count += len(chunk)
                return count, response.geturl()
        except HTTPError as exc:
            exc.close()
            raise

    def request(self, url: str, *, method="GET", data=None, headers=None, allowed_statuses=()):
        request_headers = {"User-Agent": UA, "Accept": "text/html,application/json,*/*"}
        request_headers.update(headers or {})
        request = Request(url, data=data, headers=request_headers, method=method)
        try:
            with self.opener.open(request, timeout=self.timeout) as response:
                return response.status, response.read(), response.geturl()
        except HTTPError as exc:
            if exc.code in allowed_statuses:
                try:
                    return exc.code, exc.read(4 * 1024 * 1024), exc.geturl()
                finally:
                    exc.close()
            exc.close()
            raise

    def json(self, url: str, *, method="GET", body=None, headers=None):
        request_headers = {"Accept": "application/json", **(headers or {})}
        data = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            request_headers["Content-Type"] = "application/json"
        status, raw, final_url = self.request(
            url, method=method, data=data, headers=request_headers)
        if status in (204, 205) and not raw.strip():
            return status, {}, final_url
        try:
            value = json.loads(raw)
        except (ValueError, UnicodeError) as exc:
            raise RemoteError("API response is not valid JSON") from exc
        if not isinstance(value, dict):
            raise RemoteError("API response must be a JSON object")
        return status, value, final_url
