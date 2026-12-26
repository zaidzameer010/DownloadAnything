"""Network identity, SSRF-safe HTTP fetching, header/cookie scoping, and thumbnails.

`curl_cffi` provides Chrome TLS fingerprinting across extraction, thumbnails,
and `.torrent` fetches. Cookie jars live on `CookieJarStore` (owned by
`AppRuntime`, never a module global).
"""

from __future__ import annotations

import copy
import functools
import http.cookiejar
import ipaddress
import os
import socket
import threading
import urllib.parse
import urllib.request
from collections.abc import Iterable
from typing import Any
from urllib.parse import urlsplit

import structlog
from cachebox import TTLCache
from yt_dlp import YoutubeDL

from .log import YDL_LOGGER
from .schema.taxonomy import DEFAULT_ACCEPT_LANG, DEFAULT_UA, IMPERSONATE, MAX_THUMB_BYTES
from .schema.wire import ExtractOptions, RequestContext

log = structlog.get_logger(__name__)

_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "0.0.0.0", "::1"})  # noqa: S104
_NAT64_NETWORK = ipaddress.ip_network("64:ff9b::/96")
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_MAX_REDIRECTS = 6

_local = threading.local()


@functools.cache
def impersonate_target() -> Any:
    """curl_cffi ImpersonateTarget, or None if curl_cffi is unavailable."""
    try:
        import curl_cffi  # noqa: F401
    except ImportError:
        return None
    from yt_dlp.networking.impersonate import ImpersonateTarget

    return ImpersonateTarget.from_str(IMPERSONATE)


def session() -> Any:
    """Per-thread curl_cffi session reusing TLS connections per host."""
    sess = getattr(_local, "session", None)
    if sess is None:
        from curl_cffi import requests as creq

        sess = creq.Session(impersonate=IMPERSONATE)
        _local.session = sess
    return sess


def host_of(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def host_matches(host: str, domain: str) -> bool:
    return host == domain or host.endswith("." + domain)


def _is_public_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip in _NAT64_NETWORK:
        ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    return not (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
    )


def public_url_issue(url: str) -> str | None:
    """Return None if `url` is a public http(s) URL, else `'invalid'`, `'dns'`, or `'blocked'`."""
    try:
        parsed = urlsplit(url)
    except ValueError:
        return "invalid"
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return "invalid"
    host = parsed.hostname.lower()
    if host in _LOCAL_HOSTS or host.endswith((".localhost", ".local")):
        return "blocked"
    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except OSError:
        return "dns"
    if not infos:
        return "dns"
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0])
        except ValueError:
            return "blocked"
        if not _is_public_ip(ip):
            return "blocked"
    return None


def is_public_http_url(url: str) -> bool:
    """True when `url` is http(s) and every resolved IP is publicly routable."""
    return public_url_issue(url) is None


def fetch_public_response(
    url: str,
    headers: dict[str, str],
    *,
    max_bytes: int,
    timeout: float = 15.0,
    verify: bool = True,
    proxy: str | None = None,
    json_body: dict[str, Any] | None = None,
    accept: Any = None,
    require_image: bool = False,
    strip_auth_on_cross_host: bool = True,
) -> tuple[bytes, str, str]:
    """Fetch bounded bytes from a public http(s) URL with manual SSRF-checked redirects.

    Returns `(body, content_type, final_url)`.
    """
    origin = host_of(url)
    current_headers = dict(headers)
    method = "POST" if json_body is not None else "GET"
    body = json_body
    proxies = {"http": proxy, "https": proxy} if proxy else None
    for _ in range(_MAX_REDIRECTS):
        issue = public_url_issue(url)
        if issue is not None:
            raise ValueError(f"blocked host ({issue})")
        req_kwargs: dict[str, Any] = {
            "headers": current_headers,
            "timeout": timeout,
            "verify": verify,
            "allow_redirects": False,
            "stream": True,
        }
        if proxies:
            req_kwargs["proxies"] = proxies
        if method == "POST" and body is not None:
            req_kwargs["json"] = body
            resp = session().post(url, **req_kwargs)
        else:
            resp = session().get(url, **req_kwargs)
        if resp.status_code in _REDIRECT_STATUSES:
            location = resp.headers.get("location") or ""
            status = resp.status_code
            resp.close()
            if not location:
                raise ValueError("redirect without location")
            next_url = urllib.parse.urljoin(url, location)
            if strip_auth_on_cross_host and host_of(next_url) != origin:
                current_headers = {
                    k: v
                    for k, v in current_headers.items()
                    if k.lower() not in ("cookie", "referer", "authorization")
                }
                origin = host_of(next_url)
            if status in (301, 302, 303) and method == "POST":
                method = "GET"
                body = None
                current_headers = {
                    k: v for k, v in current_headers.items() if k.lower() != "content-type"
                }
            url = next_url
            continue
        try:
            if resp.status_code >= 400:
                if (resp.headers.get("cf-mitigated") or "").lower() == "challenge":
                    raise ValueError(
                        f"HTTP {resp.status_code}: blocked by Cloudflare challenge — "
                        "open the page in your browser and capture with the extension"
                    )
                raise ValueError(f"http {resp.status_code}")
            content_type = (resp.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
            if require_image and not content_type.startswith("image/"):
                raise ValueError("not an image")
            if accept is not None and not accept(content_type):
                raise ValueError("unexpected content type")
            buf = bytearray()
            for chunk in resp.iter_content():
                buf.extend(chunk)
                if len(buf) > max_bytes:
                    raise ValueError("response too large")
        finally:
            resp.close()
        return bytes(buf), content_type, url
    raise ValueError("too many redirects")


def fetch_public_bytes(
    url: str,
    headers: dict[str, str],
    *,
    max_bytes: int,
    timeout: float = 15.0,
    verify: bool = True,
    require_image: bool = False,
    strip_auth_on_cross_host: bool = True,
) -> tuple[bytes, str]:
    """Fetch bounded bytes from a public http(s) URL with manual SSRF-checked redirects."""
    buf, content_type, _ = fetch_public_response(
        url,
        headers,
        max_bytes=max_bytes,
        timeout=timeout,
        verify=verify,
        require_image=require_image,
        strip_auth_on_cross_host=strip_auth_on_cross_host,
    )
    return buf, content_type


def fetch_thumbnail(url: str, referer: str, *, verify: bool = True) -> tuple[bytes, str]:
    """Fetch cover art as `(bytes, content_type)`."""
    headers = {
        "User-Agent": DEFAULT_UA,
        "Accept": "image/avif,image/webp,image/*,*/*;q=0.8",
    }
    if referer:
        headers["Referer"] = referer
    return fetch_public_bytes(
        url,
        headers,
        max_bytes=MAX_THUMB_BYTES,
        timeout=10.0,
        verify=verify,
        require_image=True,
        strip_auth_on_cross_host=False,
    )


# ---- headers & cookies -------------------------------------------------------


def replay_context_headers(
    headers: dict[str, str],
    contexts: Iterable[RequestContext],
    url: str,
    *,
    collect_cookies: bool = False,
    ua_from_ctx: bool = False,
    custom: bool = False,
) -> list[tuple[str, str]]:
    """Replay host-scoped presentation headers; return captured `(host, cookie)` seeds."""
    host = host_of(url)
    seeds: list[tuple[str, str]] = []
    for ctx in contexts:
        ctx_host = host_of(ctx.url)
        if not ctx_host:
            continue
        for pair in ctx.headers:
            if not (pair.name and pair.value):
                continue
            name = pair.name.lower()
            if name == "cookie":
                if collect_cookies:
                    seeds.append((ctx_host, pair.value))
                continue
            if not (host and host_matches(host, ctx_host)):
                continue
            if name == "referer":
                headers.setdefault("Referer", pair.value)
            elif name == "origin":
                headers.setdefault("Origin", pair.value)
            elif name == "user-agent":
                if ua_from_ctx:
                    headers["User-Agent"] = pair.value
            elif name == "accept-language":
                headers["Accept-Language"] = pair.value
            elif custom and name.startswith("x-"):
                headers[name] = pair.value
    return seeds


def page_fetch_headers(opts: ExtractOptions, page_url: str) -> dict[str, str]:
    headers = {
        "User-Agent": opts.user_agent or DEFAULT_UA,
        "Accept-Language": DEFAULT_ACCEPT_LANG,
    }
    replay_context_headers(
        headers,
        opts.contexts,
        page_url,
        ua_from_ctx=not opts.user_agent,
    )
    return {k: headers[k] for k in ("User-Agent", "Accept-Language")}


def apply_headers(ydl: YoutubeDL, headers: dict[str, str]) -> None:
    """Force headers onto an initialized YoutubeDL instance and its handlers."""
    ydl.params["http_headers"].update(headers)
    for handler in ydl._request_director.handlers.values():
        handler.headers.update(headers)


def header_value(headers: dict[str, str], name: str) -> str:
    low = name.lower()
    return next((v for k, v in headers.items() if k.lower() == low), "")


def seeds_from_contexts(contexts: Iterable[RequestContext]) -> list[tuple[str, str]]:
    seeds: list[tuple[str, str]] = []
    for ctx in contexts:
        host = host_of(ctx.url)
        if not host:
            continue
        seeds.extend(
            (host, pair.value)
            for pair in ctx.headers
            if pair.name.lower() == "cookie" and pair.value
        )
    return seeds


def seed_cookies(ydl: YoutubeDL, seeds: list[tuple[str, str]]) -> None:
    """Seed captured Cookie headers into yt-dlp's jar, scoped to each source host.

    Existing cookies matching the host take precedence so jar cookies loaded
    from a browser/file are never clobbered or duplicated.
    """
    for host, header in seeds:
        domain = f".{host}"
        present = {
            c.name
            for c in ydl.cookiejar
            if c.domain and c.name and host_matches(host, c.domain.lstrip(".").lower())
        }
        for part in header.split(";"):
            name, sep, value = part.strip().partition("=")
            if not sep or not name or name in present:
                continue
            present.add(name)
            ydl.cookiejar.set_cookie(
                http.cookiejar.Cookie(
                    0,
                    name,
                    value,
                    None,
                    False,
                    domain,
                    True,
                    True,
                    "/",
                    True,
                    False,
                    None,
                    False,
                    None,
                    None,
                    {},
                )
            )


class CookieJarStore:
    """Bounded cache of browser/file cookie jars keyed by `(browser, file, mtime)`."""

    def __init__(self, maxsize: int = 8, ttl_secs: int = 1800) -> None:
        self._cache: TTLCache[tuple[str, str, float], http.cookiejar.CookieJar] = TTLCache(
            maxsize, ttl_secs
        )
        self._lock = threading.Lock()

    def load(self, opts: ExtractOptions) -> http.cookiejar.CookieJar | None:
        browser = (
            opts.cookies_browser if opts.cookies_browser and opts.cookies_browser != "off" else ""
        )
        cfile = os.path.expanduser(opts.cookies_file) if opts.cookies_file else ""
        if cfile and not os.path.isfile(cfile):
            log.warning("cookies file not found — ignored", path=opts.cookies_file)
            cfile = ""
        if not browser and not cfile:
            return None
        try:
            stamp = os.path.getmtime(cfile) if cfile else 0.0
        except OSError:
            stamp = 0.0
        key = (browser, cfile, stamp)
        if (cached := self._cache.get(key)) is not None:
            return cached
        with self._lock:
            if (cached := self._cache.get(key)) is not None:
                return cached
            try:
                yopts: dict[str, Any] = {"logger": YDL_LOGGER}
                if browser:
                    yopts["cookiesfrombrowser"] = (browser,)
                if cfile:
                    yopts["cookiefile"] = cfile
                with YoutubeDL(yopts) as ydl:
                    jar = ydl.cookiejar
                    ydl.params["cookiefile"] = None
                self._cache.insert(key, jar)
            except Exception as exc:
                log.warning("cookie load failed", error=exc)
                return None
            else:
                return jar

    def copy_into(self, opts: ExtractOptions, ydl: YoutubeDL) -> None:
        if jar := self.load(opts):
            for cookie in jar:
                ydl.cookiejar.set_cookie(copy.copy(cookie))

    def cookie_header(self, opts: ExtractOptions, url: str) -> str | None:
        if not host_of(url):
            return None
        jar = self.load(opts)
        if jar is None:
            return None
        req = urllib.request.Request(url)  # noqa: S310 — policy lookup only, never opened
        jar.add_cookie_header(req)
        return req.get_header("Cookie") or None

    def probe_headers(
        self, source: dict[str, Any], opts: ExtractOptions, url: str
    ) -> dict[str, str]:
        headers = {
            str(k): v for k, v in (source.get("headers") or {}).items() if isinstance(v, str)
        }
        present = {k.lower() for k in headers}
        if "user-agent" not in present:
            headers["User-Agent"] = opts.user_agent or DEFAULT_UA
        if "accept-language" not in present:
            headers["Accept-Language"] = DEFAULT_ACCEPT_LANG
        if "cookie" not in present and (cookie := self.cookie_header(opts, url)):
            headers["cookie"] = cookie
        return headers
