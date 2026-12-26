"""AppSettings -> aria2-next global/task/http/media/torrent option mapping."""

from __future__ import annotations

import ipaddress
import re
from typing import Any
from urllib.parse import urlsplit

import orjson
import structlog

from ..net import host_of
from ..schema.taxonomy import (
    DEFAULT_UA,
    MAX_GLOBAL_DOWNLOADS,
    MAX_PIECE_BYTES,
    MIN_PIECE_BYTES,
)
from ..schema.wire import AppSettings, TorrentRequest

log = structlog.get_logger(__name__)

GLOBAL_ONLY = frozenset(
    {
        "max-concurrent-downloads",
        "max-overall-download-limit",
        "listen-port",
        "state-save-interval",
        "bt-max-connections",
        "bt-max-uploads",
        "bt-max-uploads-per-torrent",
        "bt-port-mapping",
        "bt-encryption",
        "bt-transport",
        "bt-seed-unverified",
        "bt-super-seeding",
        "detach-share-only",
        "bt-rate-limit-overhead",
        "bt-external-ip",
        "bt-external-port",
        "max-overall-upload-limit",
        "max-upload-limit",
    }
)

_MIN_MEDIA_RETRY_WAIT = 10
_MAX_CONTEXTS = 8
_MAX_HEADERS_PER_CONTEXT = 32
_MAX_CONTEXT_BYTES = 16_384
_MAX_HEADER_NAME = 128
_MAX_HEADER_VALUE = 8_192
_HEADER_NAME_RE = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$")
_BLOCKED_HEADERS = frozenset(
    {
        "host",
        "connection",
        "content-length",
        "transfer-encoding",
        "range",
        "accept-encoding",
        "keep-alive",
        "if-range",
        "if-match",
        "if-none-match",
        "if-modified-since",
        "if-unmodified-since",
        "proxy-authorization",
        "proxy-connection",
        "upgrade",
        "te",
        "trailer",
    }
)


def format_rpc_options(options: dict[str, Any] | None) -> dict[str, Any]:
    if not options:
        return {}
    out: dict[str, Any] = {}
    for k, v in options.items():
        if v is None:
            continue
        if isinstance(v, bool):
            out[k] = "true" if v else "false"
        elif isinstance(v, (int, float)):
            out[k] = str(v)
        elif isinstance(v, str):
            out[k] = v
        elif isinstance(v, (list, tuple)):
            items = [str(x) for x in v if x is not None and str(x) != ""]
            if items:
                out[k] = items
    return out


def global_options(s: AppSettings) -> dict[str, str]:
    opts = {
        "max-concurrent-downloads": str(MAX_GLOBAL_DOWNLOADS),
        "split": str(max(1, min(256, s.aria2_split or 16))),
        "max-connection-per-server": str(max(1, min(256, s.aria2_max_connection_per_server or 16))),
        "min-split-size": s.aria2_min_split_size or "1M",
        "file-allocation": str(s.aria2_file_allocation),
        "timeout": str(max(1, min(600, s.timeout_secs or 30))),
        "connect-timeout": str(max(1, min(15, s.timeout_secs or 30))),
        "max-tries": str(max(1, s.retries if s.retries is not None else 3)),
        "retry-wait": str(max(0, min(600, s.aria2_retry_wait or 0))),
        "lowest-speed-limit": s.aria2_lowest_speed_limit or "0",
        "max-overall-download-limit": s.aria2_max_overall_download_limit or "0",
        "max-download-limit": s.aria2_max_download_limit or "0",
        "max-overall-upload-limit": s.aria2_max_overall_upload_limit or "0",
        "max-upload-limit": s.aria2_max_upload_limit or "0",
        "check-certificate": "true" if s.check_certificate else "false",
        "min-tls-version": str(s.aria2_min_tls_version),
        "user-agent": DEFAULT_UA,
        "state-save-interval": str(max(1, min(600, s.aria2_state_save_interval or 10))),
        "listen-port": str(max(1, min(65535, s.bt_listen_port or 6881))),
        "bt-max-connections": str(max(1, min(10000, s.bt_max_connections or 500))),
        "bt-max-uploads": str(max(1, min(1000, s.bt_max_uploads or 20))),
        "bt-max-uploads-per-torrent": str(max(1, min(1000, s.bt_max_uploads_per_torrent or 4))),
        "bt-port-mapping": "true" if s.bt_port_mapping else "false",
        "bt-encryption": str(s.bt_encryption),
        "bt-transport": str(s.bt_transport),
        "bt-seed-unverified": "true" if s.bt_seed_unverified else "false",
        "bt-super-seeding": "true" if s.bt_super_seeding else "false",
        "detach-share-only": "true" if s.bt_detach_share_only else "false",
        "bt-rate-limit-overhead": "true" if s.bt_rate_limit_overhead else "false",
        "bt-external-port": str(max(0, min(65535, s.bt_external_port or 0))),
    }
    ext_ip = s.bt_external_ip.strip()
    if ext_ip:
        try:
            ipaddress.ip_address(ext_ip)
        except ValueError:
            pass
        else:
            opts["bt-external-ip"] = ext_ip
    return opts


def task_options(s: AppSettings, *, size: int = 0, continuedl: bool = True) -> dict[str, Any]:
    opts: dict[str, Any] = {k: v for k, v in global_options(s).items() if k not in GLOBAL_ONLY}
    retries = s.retries if s.retries is not None else 3
    opts["max-tries"] = str(max(5, retries) if retries else 1)
    opts["allow-overwrite"] = "true"
    opts["auto-file-renaming"] = "false"
    opts["force-save"] = "false"
    opts["continue"] = "true" if continuedl else "false"
    opts["remove-control-file"] = "false" if continuedl else "true"
    opts["incomplete-suffix"] = ".inc"
    split = int(opts.get("split") or 1)
    if size and split > 1:
        piece = min(MAX_PIECE_BYTES, max(MIN_PIECE_BYTES, size // split))
        opts["min-split-size"] = f"{piece // (1024 * 1024) or 1}M"
    return opts


def http_options(
    s: AppSettings,
    *,
    headers: dict[str, str] | None = None,
    cookie: str = "",
    proxy: str = "",
    size: int = 0,
    continuedl: bool = True,
) -> dict[str, Any]:
    opts = task_options(s, size=size, continuedl=continuedl)
    hmap: dict[str, str] = {}
    ua = ""
    ref = ""
    for k, v in (headers or {}).items():
        if v is None:
            continue
        ks, vs = str(k), str(v)
        low = ks.lower()
        if low == "user-agent":
            ua = vs
        elif low == "referer":
            ref = vs
        else:
            hmap[ks] = vs
    if ua:
        opts["user-agent"] = ua
    if ref:
        opts["referer"] = ref
    if cookie and not any(k.lower() == "cookie" for k in hmap):
        hmap["Cookie"] = cookie
    lines = [f"{k}: {v}" for k, v in hmap.items() if v]
    if lines:
        opts["header"] = lines
    if proxy:
        opts["all-proxy"] = str(proxy)
    return opts


def _rule_matches(pattern: str, host: str) -> bool:
    pat = pattern.strip().lower().rstrip(".")
    if not pat or not host:
        return False
    if "*" in pat:
        return re.match("^" + re.escape(pat).replace(r"\*", ".*") + "$", host) is not None
    return host == pat or host.endswith("." + pat)


def site_connection_cap(s: AppSettings, urls: list[str]) -> int | None:
    hosts = {h for u in urls if (h := host_of(u))}
    if not hosts:
        return None
    caps = [
        rule.max_connection_per_server
        for rule in s.site_rules
        if rule.enabled
        and rule.max_connection_per_server > 0
        and any(_rule_matches(rule.host_pattern, h) for h in hosts)
    ]
    return min(caps) if caps else None


def apply_site_connection_cap(opts: dict[str, Any], s: AppSettings, urls: list[str]) -> None:
    cap = site_connection_cap(s, urls)
    if cap is None:
        return
    try:
        current = int(str(opts.get("max-connection-per-server") or 0))
    except ValueError:
        current = 0
    opts["max-connection-per-server"] = str(min(current, cap) if current > 0 else cap)


def torrent_switch_options(s: AppSettings) -> dict[str, Any]:
    return format_rpc_options(
        {
            "force-sequential": s.bt_sequential,
            "bt-first-last-piece-first": s.bt_sequential,
        }
    )


def torrent_task_options(s: AppSettings, req: TorrentRequest, *, dir_path: str) -> dict[str, Any]:
    opts: dict[str, Any] = {
        "dir": dir_path,
        "bt-max-peers": max(0, int(s.bt_max_peers)),
        "seed-ratio": s.bt_seed_ratio,
        "enable-dht": s.bt_enable_dht,
        "enable-peer-exchange": s.bt_enable_pex,
        "bt-enable-lpd": s.bt_enable_lpd,
        **torrent_switch_options(s),
    }
    if s.bt_seed_time > 0:
        opts["seed-time"] = s.bt_seed_time
    if s.bt_trackers.strip():
        opts["bt-tracker"] = s.bt_trackers.strip()
    if sel := (req.select_files or "").strip():
        opts["select-file"] = sel
    else:
        opts["pause-metadata"] = True
    return opts


# ---- native HLS/DASH media leg options & track matching ----------------------


class MediaSelectionError(ValueError):
    """Chosen tracks have no aria2-next counterpart in the live manifest."""


def _context_origin(url: str) -> str:
    if len(url) > 16_384:
        return ""
    try:
        parts = urlsplit(url)
    except ValueError:
        return ""
    if (
        parts.scheme not in ("http", "https")
        or not parts.hostname
        or parts.username
        or parts.password
    ):
        return ""
    try:
        port = parts.port
    except ValueError:
        return ""
    default = 443 if parts.scheme == "https" else 80
    netloc = (
        parts.hostname.lower() if port in (None, default) else f"{parts.hostname.lower()}:{port}"
    )
    return f"{parts.scheme}://{netloc}"


def _clean_header(name: str, value: str) -> tuple[str, str] | None:
    name = name.strip()
    low = name.lower()
    if (
        not name
        or len(name) > _MAX_HEADER_NAME
        or name.startswith(":")
        or low in _BLOCKED_HEADERS
        or low.startswith(("if-", "proxy-"))
        or not _HEADER_NAME_RE.match(name)
    ):
        return None
    if len(value) > _MAX_HEADER_VALUE or any(
        (ord(ch) < 0x20 and ch != "\t") or ord(ch) == 0x7F for ch in value
    ):
        return None
    return name, value


def request_contexts_json(
    manifest_url: str,
    headers: dict[str, str],
    cookies: list[tuple[str, str]],
    captured: list[dict[str, Any]] | None = None,
) -> str:
    """Build validated `media-request-contexts` JSON envelope (max 8 origins)."""
    origins: dict[str, dict[str, str]] = {}
    order: list[str] = []

    def add(url: str, pairs: list[tuple[str, str]], *, override: bool) -> None:
        origin = _context_origin(url)
        if not origin:
            return
        if origin not in origins:
            if len(order) >= _MAX_CONTEXTS:
                log.warning("media context dropped: origin budget exhausted", url=url)
                return
            order.append(origin)
            origins[origin] = {}
        bucket = origins[origin]
        for raw_name, raw_val in pairs:
            cleaned = _clean_header(raw_name, raw_val)
            if cleaned is None:
                continue
            name, val = cleaned
            key = name.lower()
            if not override and key in bucket:
                continue
            if key not in bucket and len(bucket) >= _MAX_HEADERS_PER_CONTEXT:
                continue
            if (
                key not in bucket
                and sum(len(n) + len(v) for n, v in bucket.items()) + len(name) + len(val)
                > _MAX_CONTEXT_BYTES
            ):
                continue
            bucket[key] = val

    merged = list(headers.items())
    host = host_of(manifest_url)
    cookie_parts: list[str] = []
    seen_cookies: set[str] = set()
    for chost, cval in cookies:
        dom = chost.lstrip(".").lower()
        if dom and host and (host == dom or host.endswith("." + dom)):
            for part in cval.split(";"):
                name = part.strip().partition("=")[0]
                if name and name not in seen_cookies:
                    seen_cookies.add(name)
                    cookie_parts.append(part.strip())
    if cookie_parts:
        merged.append(("Cookie", "; ".join(cookie_parts)))
    add(manifest_url, merged, override=True)
    for ctx in captured or ():
        if isinstance(ctx, dict) and ctx.get("url"):
            pairs = [
                (str(h.get("name") or ""), str(h.get("value") or ""))
                for h in ctx.get("headers") or ()
                if isinstance(h, dict)
            ]
            add(str(ctx["url"]), pairs, override=True)
    entries = [
        {
            "url": origin,
            "headers": [{"name": name, "value": val} for name, val in origins[origin].items()],
        }
        for origin in order
        if origins[origin]
    ]
    return orjson.dumps(entries).decode()


def media_options(
    s: AppSettings,
    *,
    manifest_url: str,
    headers: dict[str, str],
    cookies: list[tuple[str, str]],
    captured: list[dict[str, Any]] | None,
    out_dir: str,
    out_name: str,
    proxy: str = "",
    container: str = "mp4",
    check_certificate: bool = True,
) -> dict[str, Any]:
    opts = http_options(s, headers=headers, proxy=proxy, continuedl=True)
    opts["dir"] = out_dir
    opts["out"] = out_name
    opts["media"] = "auto"
    opts["media-pause-after-probe"] = "true"
    opts["media-format"] = container
    opts["check-certificate"] = "true" if check_certificate else "false"
    wait = max(_MIN_MEDIA_RETRY_WAIT, int(s.aria2_retry_wait or 0))
    opts["retry-wait"] = str(wait)
    if ctx_json := request_contexts_json(manifest_url, headers, cookies, captured):
        opts["media-request-contexts"] = ctx_json
    apply_site_connection_cap(opts, s, [manifest_url])
    return opts


def _as_int(value: Any) -> int:
    try:
        return int(float(str(value or 0)))
    except TypeError, ValueError:
        return 0


def match_media_track(tracks: list[dict[str, Any]], expected: dict[str, Any], *, kind: str) -> str:
    """Match our inventory track spec onto an aria2-next `media.tracks` id."""
    allowed = ("video", "muxed") if kind == "video" else (kind,)
    pool = [t for t in tracks if str(t.get("type") or t.get("kind") or "").lower() in allowed]
    if not pool:
        raise MediaSelectionError(f"no {kind} track available in live manifest")
    if len(pool) == 1 and str(pool[0].get("type") or "").lower() == "muxed":
        t_h = _as_int(pool[0].get("height"))
        t_bw = _as_int(pool[0].get("bandwidth") or pool[0].get("averageBandwidth"))
        if not t_h and not t_bw:
            return str(pool[0].get("id") or "")
    bw = _as_int(expected.get("bandwidth"))
    width = _as_int(expected.get("width"))
    height = _as_int(expected.get("height"))
    lang = str(expected.get("language") or "").lower()

    def score(track: dict[str, Any]) -> tuple[int, int, int, int]:
        t_bw = _as_int(track.get("bandwidth") or track.get("averageBandwidth"))
        t_w = _as_int(track.get("width"))
        t_h = _as_int(track.get("height"))
        t_lang = str(track.get("language") or "").lower()
        res_hit = int(bool(height and t_h == height and (not width or not t_w or t_w == width)))
        lang_hit = int(bool(lang and t_lang == lang))
        bw_hit = int(bool(bw and t_bw and abs(t_bw - bw) <= max(50_000, bw // 10)))
        bw_delta = -abs(t_bw - bw) if (bw and t_bw) else 0
        return (bw_hit, res_hit, lang_hit, bw_delta)

    if kind == "video" and (bw or height):
        best = max(pool, key=score)
        s = score(best)
        if not (s[0] or s[1]):
            if len(pool) == 1:
                return str(pool[0].get("id") or "")
            raise MediaSelectionError("selected video track has no match in live manifest")
        return str(best.get("id") or "")
    if kind == "audio" and (lang or bw):
        best = max(pool, key=score)
        s = score(best)
        if not (s[0] or s[2]):
            if len(pool) == 1:
                return str(pool[0].get("id") or "")
            raise MediaSelectionError("selected audio track has no match in live manifest")
        return str(best.get("id") or "")
    if len(pool) == 1:
        return str(pool[0].get("id") or "")
    best = max(pool, key=lambda t: _as_int(t.get("bandwidth") or t.get("averageBandwidth")))
    return str(best.get("id") or "")
