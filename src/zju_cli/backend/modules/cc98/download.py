"""CC98 attachment and image download workflows."""
import mimetypes
from pathlib import Path
import re
from urllib.parse import unquote, urlsplit

import httpx

from zju_cli.shared.errors import SessionExpired

from .adapter import Cc98HttpClient


def safe_name(name):
    name = (
        re.sub(
            r'[\x00-\x1f\x7f/\\:*?"<>|]', "_", name
        )
        .strip(" .")[:200]
        .rstrip(" .")
    )
    if not name or name in (".", ".."):
        name = "cc98-file"
    if re.match(
        r"^(con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\.|$)",
        name,
        re.I,
    ):
        name = "_" + name
    return name


class Cc98DownloadAdapter:
    """Stream CC98 files through the shared authenticated HTTP client."""

    def __init__(self, session):
        self.http = (
            session
            if isinstance(session, Cc98HttpClient)
            else Cc98HttpClient(session)
        )

    def download(
        self,
        url,
        directory=None,
        filename=None,
        *,
        image=False,
        check=None,
    ):
        try:
            return self._download_once(
                url,
                directory,
                filename,
                image,
                check,
            )
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 401:
                raise SessionExpired(
                    "CC98 session expired"
                ) from exc
            route = self.http.route_client
            if (
                route.mode != "auto"
                or route.route == "vpn"
                or exc.response.status_code < 500
            ):
                raise
            route.use_vpn()
            return self._download_once(
                url,
                directory,
                filename,
                image,
                check,
            )
        except httpx.RequestError as exc:
            route = self.http.route_client
            if (
                route.mode != "auto"
                or route.route == "vpn"
            ):
                raise
            route.use_vpn()
            return self._download_once(
                url,
                directory,
                filename,
                image,
                check,
            )

    def _download_once(
        self,
        url,
        directory,
        filename,
        image,
        check,
    ):
        parsed = urlsplit(url)
        if (
            parsed.scheme not in ("http", "https")
            or not parsed.hostname
            or parsed.username
            or parsed.password
        ):
            raise ValueError(
                "Only HTTP/HTTPS URLs without user information "
                "are supported"
            )
        self.http.initialize()
        limit = (
            int(3.75 * 1024 * 1024)
            if image
            else 100 * 1024 * 1024
        )
        with self.http.transport.stream(
            "GET",
            self.http.target(url),
            headers={"Referer": "https://www.cc98.org/"},
        ) as response:
            response.raise_for_status()
            mime = (
                response.headers.get("content-type", "")
                .split(";", 1)[0]
                .strip()
                .lower()
            )
            if image and not mime.startswith("image/"):
                raise ValueError(
                    "URL is not an image "
                    f"(content-type: {mime or 'unknown'})"
                )
            try:
                length = int(
                    response.headers.get("content-length", "0")
                )
            except ValueError:
                length = 0
            if length > limit:
                raise ValueError("File exceeds the size limit")
            output_dir = (
                Path(directory or "~/Downloads/cc98")
                .expanduser()
                .resolve()
            )
            output_dir.mkdir(parents=True, exist_ok=True)
            name = safe_name(
                filename
                if filename is not None
                else unquote(parsed.path.rsplit("/", 1)[-1])
            )
            if not Path(name).suffix:
                name += {
                    "image/jpeg": ".jpg",
                    "image/png": ".png",
                    "image/gif": ".gif",
                    "image/webp": ".webp",
                }.get(
                    mime,
                    mimetypes.guess_extension(mime) or "",
                )
            path = output_dir / name
            index = 0
            while True:
                try:
                    stream = path.open("xb")
                    break
                except FileExistsError:
                    index += 1
                    path = output_dir / (
                        f"{Path(name).stem} ({index})"
                        f"{Path(name).suffix}"
                    )
            try:
                count = 0
                with stream:
                    for chunk in response.iter_bytes():
                        if check:
                            check()
                        count += len(chunk)
                        if count > limit:
                            raise ValueError(
                                "File exceeds the size limit"
                            )
                        stream.write(chunk)
            except BaseException:
                path.unlink(missing_ok=True)
                raise
        return {
            "saved": str(path),
            "bytes": count,
            "mimeType": mime,
        }


def download(
    client,
    url,
    directory=None,
    filename=None,
    image=False,
    check=None,
):
    return Cc98DownloadAdapter(client).download(
        url,
        directory,
        filename,
        image=image,
        check=check,
    )


class Cc98DownloadService:
    """Validated attachment and image transfer service."""

    def __init__(self, read, *, check=None):
        self.read = read
        self.check = check

    def image(
        self,
        url,
        directory=None,
        filename=None,
        webvpn_mode=None,
    ):
        return self._transfer(
            url,
            directory,
            filename,
            image=True,
            webvpn_mode=webvpn_mode,
        )

    def download(
        self,
        url,
        directory=None,
        filename=None,
        webvpn_mode=None,
    ):
        return self._transfer(
            url,
            directory,
            filename,
            image=False,
            webvpn_mode=webvpn_mode,
        )

    def _transfer(
        self,
        url,
        directory,
        filename,
        *,
        image,
        webvpn_mode,
    ):
        if not isinstance(url, str) or not url.strip():
            raise ValueError("Missing download URL")

        def operation(session):
            if self.check:
                self.check()
            return Cc98DownloadAdapter(session).download(
                url,
                directory,
                filename,
                image=image,
                check=self.check,
            )

        return self.read(
            operation, webvpn_mode=webvpn_mode
        )
