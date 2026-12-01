"""Download source images from public URLs (for callers that hold URLs, not files).

Only public http(s) hosts are fetched: every address a host resolves to, and
every redirect target, must be a global address, so a request can't make the
service read from itself or the local network.
"""
import ipaddress
import socket
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener

from api_functions.images import detect_image_ext
from config.settings import MAX_BYTES

FETCH_TIMEOUT_SECONDS = 20
USER_AGENT = "Mozilla/5.0 (compatible; img_handler/1.0; +media-fetch)"


class RemoteMediaError(ValueError):
    """A URL that can't be used as a source image. The message is safe to return to the caller."""


def check_public_url(url: str) -> str:
    cleaned = (url or "").strip()
    parsed = urlparse(cleaned)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise RemoteMediaError("must be an http or https URL")

    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        infos = socket.getaddrinfo(parsed.hostname, port, proto=socket.IPPROTO_TCP)
    except socket.gaierror as exc:
        raise RemoteMediaError(f"host {parsed.hostname!r} does not resolve") from exc

    for info in infos:
        address = ipaddress.ip_address(info[4][0])
        if not address.is_global:
            raise RemoteMediaError(f"host {parsed.hostname!r} is not a public address")
    return cleaned


class _CheckedRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        check_public_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_OPENER = build_opener(_CheckedRedirects)


def fetch_image(url: str) -> tuple[bytes, str]:
    """Return (bytes, extension) for an image URL, or raise RemoteMediaError."""
    cleaned = check_public_url(url)
    request = Request(cleaned, headers={"User-Agent": USER_AGENT, "Accept": "image/*"})
    try:
        with _OPENER.open(request, timeout=FETCH_TIMEOUT_SECONDS) as response:
            data = response.read(MAX_BYTES + 1)
    except HTTPError as exc:
        raise RemoteMediaError(f"returned HTTP {exc.code}") from exc
    except (URLError, TimeoutError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        raise RemoteMediaError(f"could not be downloaded ({reason})") from exc

    if len(data) > MAX_BYTES:
        raise RemoteMediaError(f"is larger than {MAX_BYTES // (1024 * 1024)} MB")

    ext = detect_image_ext(data)
    if not ext:
        raise RemoteMediaError("is not a JPEG, PNG, WebP or GIF image")
    return data, ext
