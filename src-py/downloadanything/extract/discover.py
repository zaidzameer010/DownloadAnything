"""Custom page discovery, candidate probing, sibling verification, and sniffed fallback."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import html
import re
from collections.abc import Iterable
from typing import Any
from urllib.parse import parse_qsl, quote, urlsplit

import msgspec
import orjson
import structlog

from ..log import clean_text
from ..media.classify import (
    container_from_mime,
    container_of,
    dedup_key,
    height_from_url,
    is_media_url,
    is_stream_format,
    junk_kind,
    kind_from_mime,
    media_kind_of,
    media_role,
    path_key,
    plausible_media,
    site_asset,
    stream_protocol_of,
)
from ..media.rank import (
    MAX_CANDIDATES,
    finalize_links,
    has_media,
    merge_probe_metadata,
    order_candidates,
    order_stream_candidates,
    pick_page_title,
    public_format_rows,
)
from ..net import CookieJarStore, page_fetch_headers
from ..schema.taxonomy import (
    ALL_AUDIO_EXTS,
    ALL_VIDEO_EXTS,
    CODE_FAIL,
    CODE_NO_MEDIA,
    LOW_TITLE_SOURCES,
    MAX_PROBE_WORKERS,
    MEDIA_EXTS,
    VIDEO_EXTS,
)
from ..schema.wire import ExtractOptions
from . import html as html_mod
from .meta import MediaProber, filename_title
from .ytdlp import YtdlpExtractor

log = structlog.get_logger(__name__)

MAX_PAGE_CANDIDATES = 200
MAX_SUBTITLES = 64
MAX_IFRAMES = 4
MAX_API_WORKERS = 6
_MAX_ATTR_BYTES = 256 * 1024

_ITEM_META_KEYS = (
    "title",
    "durationSecs",
    "thumbnail",
    "description",
    "uploader",
    "publishedAt",
    "width",
    "height",
)
_AD_IFRAME_HOSTS = (
    "doubleclick.net",
    "googlesyndication.com",
    "googleadservices.com",
    "imasdk.googleapis.com",
    "amazon-adsystem.com",
    "adsystem.com",
    "taboola.com",
    "outbrain.com",
    "criteo.com",
    "pubmatic.com",
    "rubiconproject.com",
    "scorecardresearch.com",
    "quantserve.com",
    "recaptcha.net",
    "hcaptcha.com",
    "challenges.cloudflare.com",
    "stripe.com",
    "paypal.com",
    "intercom.io",
    "zendesk.com",
)
_AD_IFRAME_PARTS = (
    "facebook.com/plugins",
    "facebook.com/tr",
    "platform.twitter.com",
    "disqus.com",
    "google.com/recaptcha",
    "maps.google.",
    "youtube.com/subscribe_embed",
)
_MEDIA_EXT_ALT = "|".join(sorted(MEDIA_EXTS, key=lambda ext: (-len(ext), ext)))
_MEDIA_URL_RE = re.compile(
    r"""(?<![\w:])(?:https?:)?//[^\s"'<>\\]+?\.(?:"""
    + _MEDIA_EXT_ALT
    + r""")(?=$|[^\w.])(?:/)?(?:\?[^\s"'<>\\]*)?""",
    re.I,
)
_SUBTITLE_URL_RE = re.compile(
    r"""(?<![\w:])(?:https?:)?//[^\s"'<>\\]+?\.(?:vtt|srt|ass|ssa|ttml)(?=$|[^\w.])(?:/)?(?:\?[^\s"'<>\\]*)?""",
    re.I,
)
_PCFG_JSON = re.compile(r"""<script[^>]+id=['"]pcfg['"][^>]*>(.*?)</script>""", re.I | re.S)
_HEIGHT_TOKEN = re.compile(r"(?:^|[^0-9])(\d{3,4})p(?:[^0-9]|$)")
_RENDITION_HEIGHTS = (2160, 1440, 1080, 720, 480, 360)
_PLAYER_MEDIA_ATTRS = (
    "src",
    "data-src",
    "data-file",
    "data-url",
    "data-video",
    "data-hls",
    "data-dash",
    "data-m3u8",
    "data-mp4",
    "data-stream",
    "data-manifest",
    "data-source",
    "data-playback-url",
)
_ATTR_HINTS = {
    "data-hls": "hls",
    "data-m3u8": "hls",
    "data-dash": "dash",
}
_HARD_JUNK = frozenset({"preview", "thumb", "trailer", "ad", "sprite", "sample"})
_VIDEO_SET = frozenset(VIDEO_EXTS)


def _candidate(
    url: str,
    referer: str,
    hint: str | None = None,
    *,
    allow_extensionless: bool = True,
    label: str | None = None,
) -> dict[str, Any] | None:
    role = media_role(url, hint)
    if role is None:
        return None
    kind = media_kind_of(url, hint)
    if kind not in ("stream", "audio"):
        if role != "progressive":
            return None
        kind = "progressive"
    if not allow_extensionless and kind == "progressive" and container_of(url) is None:
        return None
    cand: dict[str, Any] = {"url": url, "kind": kind, "headers": {"referer": referer}}
    if proto := stream_protocol_of(url, hint):
        cand["protocol"] = proto
    if role in ("master", "variant"):
        cand["streamRole"] = role
    if container := container_of(url):
        cand["container"] = container
    if height := height_from_url(url):
        cand["quality"] = {"height": height, "label": f"{height}p"}
    if label:
        q = cand.setdefault("quality", {})
        q["label"] = label
        if q.get("height") is None and (h := height_from_url(label)):
            q["height"] = h
    return cand


def _ad_iframe(url: str) -> bool:
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if any(host == t or host.endswith("." + t) for t in _AD_IFRAME_HOSTS):
        return True
    if any(part in url for part in _AD_IFRAME_PARTS):
        return True
    qkeys = {k.lower() for k, _ in parse_qsl(parts.query, keep_blank_values=True)}
    if "placement" in qkeys or {"campaign", "track"} <= qkeys:
        return True
    return junk_kind(url) in ("ad", "preview", "thumb", "sprite")


def _source_quality(element: Any, source: Any) -> dict[str, Any]:
    q: dict[str, Any] = {}
    if h := height_from_url(source.get("src") or ""):
        q["height"] = h
    for raw in (source.get("res"), element.get("res")):
        if raw and str(raw).isdigit() and (val := int(raw)) > 0:
            q["height"] = q.get("height") or val
    if label := source.get("label") or element.get("label"):
        q["label"] = str(label)
        if q.get("height") is None and (h := height_from_url(str(label))):
            q["height"] = h
    return q


def _subtitle(url: str, lang: Any = None, name: Any = None) -> dict[str, Any]:
    entry: dict[str, Any] = {"url": url}
    if lang:
        entry["lang"] = str(lang)
    if name:
        entry["name"] = str(name)
    return entry


def _is_media_cand(cand: dict[str, Any]) -> bool:
    url = str(cand.get("url") or "")
    return media_role(url, cand.get("kind")) is not None and junk_kind(url) not in _HARD_JUNK


def build_rendition_siblings(
    cand: dict[str, Any], cands: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    url = str(cand.get("url") or "")
    parsed = urlsplit(url)
    path = parsed.path.rstrip("/")
    seg = next((s for s in reversed(path.split("/")) if s), "")
    stem, dot, ext = seg.rpartition(".")
    if not dot or ext.lower() not in _VIDEO_SET:
        return []
    match = _HEIGHT_TOKEN.search(stem)
    if not match or (have := int(match.group(1))) not in _RENDITION_HEIGHTS:
        return []
    present = {str(c.get("url") or "") for c in cands}
    heights = sorted(h for h in _RENDITION_HEIGHTS if h > have) + sorted(
        (h for h in _RENDITION_HEIGHTS if h < have), reverse=True
    )
    base = path.rsplit("/", 1)[0]
    trailing = "/" if parsed.path.endswith("/") else ""
    out: list[dict[str, Any]] = []
    for h in heights:
        sib_seg = f"{stem[: match.start(1)]}{h}p{stem[match.end(1) + 1 :]}.{ext}"
        sib = parsed._replace(path=f"{base}/{sib_seg}{trailing}").geturl()
        if sib in present:
            continue
        row: dict[str, Any] = {
            "url": sib,
            "kind": "progressive",
            "container": ext.lower(),
            "quality": {"height": h, "label": f"{h}p"},
            "_synthesized": True,
        }
        if headers := cand.get("headers"):
            row["headers"] = dict(headers)
        out.append(row)
    return out


def discover_page(
    text: str,
    final_url: str,
    *,
    title_hint: str | None = None,
    thumbnail_hint: str | None = None,
    has_dedicated: Any = None,
) -> dict[str, Any]:
    """Parse one HTML page into normalized camelCase page metadata and raw candidates."""
    doc = html_mod.parse_html(text)
    base = final_url
    if base_tag := doc.xpath("//base[@href]"):
        base = html_mod.absolute_url(final_url, base_tag[0].get("href")) or final_url
    scripts = [(el, el.text or "") for el in doc.xpath("//script")]
    facts = html_mod.analyze_page(
        doc,
        text,
        base,
        title_hint=title_hint,
        thumbnail_hint=thumbnail_hint,
        scripts=scripts,
    )
    meta = facts["meta"]
    candidates: list[dict[str, Any]] = []
    by_url: dict[str, dict[str, Any]] = {}
    seen_raw: set[str] = set()
    subtitles: list[dict[str, Any]] = []
    sub_seen: set[str] = set()
    sub_seen_raw: set[str] = set()
    iframes: list[str] = []

    def add(
        url: Any,
        hint: str | None = None,
        *,
        allow_extensionless: bool = True,
        quality: dict[str, Any] | None = None,
        container: str | None = None,
        protocol: str | None = None,
        label: str | None = None,
    ) -> None:
        if not url:
            return
        raw_s = str(url).strip()
        if (
            not raw_s
            or raw_s[0] == "#"
            or raw_s.startswith(("javascript:", "mailto:", "tel:", "data:", "blob:"))
        ):
            return
        if not label and not quality and raw_s in seen_raw:
            return
        seen_raw.add(raw_s)
        absolute = html_mod.absolute_url(base, html.unescape(raw_s) if "&" in raw_s else raw_s)
        if not absolute:
            return
        if existing := by_url.get(absolute):
            if label:
                q = existing.setdefault("quality", {})
                q["label"] = label
                if q.get("height") is None and (h := height_from_url(label)):
                    q["height"] = h
            return
        cand = _candidate(
            absolute, final_url, hint, allow_extensionless=allow_extensionless, label=label
        )
        if cand is None:
            return
        if protocol:
            cand["protocol"] = protocol
            if cand.get("kind") == "stream" and (r := media_role(absolute, protocol)) in (
                "master",
                "variant",
            ):
                cand["streamRole"] = r
        if container and not cand.get("container"):
            cand["container"] = container
        if quality:
            merged = cand.setdefault("quality", {})
            for k, v in quality.items():
                if merged.get(k) is None:
                    merged[k] = v
        by_url[absolute] = cand
        if len(candidates) < MAX_PAGE_CANDIDATES:
            candidates.append(cand)

    def add_sub(url: Any, lang: Any = None, name: Any = None) -> None:
        if not url:
            return
        raw_s = str(url).strip()
        if not raw_s or raw_s in sub_seen_raw:
            return
        sub_seen_raw.add(raw_s)
        absolute = html_mod.absolute_url(base, html.unescape(raw_s) if "&" in raw_s else raw_s)
        if not absolute or absolute in sub_seen:
            return
        sub_seen.add(absolute)
        if len(subtitles) < MAX_SUBTITLES:
            subtitles.append(_subtitle(absolute, lang, name))

    for el in doc.iter("video", "audio", "amp-video", "amp-audio"):
        hint = "audio" if el.tag in ("audio", "amp-audio") else None
        for attr in _PLAYER_MEDIA_ATTRS:
            val = el.get(attr)
            if val and (attr == "src" or plausible_media(val, _ATTR_HINTS.get(attr) or hint)):
                add(val, _ATTR_HINTS.get(attr) or hint)
        for src in el.iter("source"):
            mime = str(src.get("type") or "")
            add(
                src.get("src"),
                kind_from_mime(mime) or hint,
                quality=_source_quality(el, src),
                container=container_from_mime(mime),
                protocol=stream_protocol_of("", mime=mime),
            )
        for tr in el.iter("track"):
            if str(tr.get("kind") or "subtitles").lower() in ("subtitles", "captions"):
                add_sub(tr.get("src"), tr.get("srclang"), tr.get("label"))

    for el in doc.iter("div", "section", "figure"):
        for attr, val in el.attrib.items():
            if (
                (
                    attr in _ATTR_HINTS
                    or attr
                    in (
                        "data-stream",
                        "data-manifest",
                        "data-mp4",
                        "data-playback-url",
                    )
                )
                and val
                and plausible_media(val, _ATTR_HINTS.get(attr))
            ):
                add(val, _ATTR_HINTS.get(attr))

    for name in (
        "og:video",
        "og:video:url",
        "og:video:secure_url",
        "og:audio",
        "og:audio:url",
        "og:audio:secure_url",
        "twitter:player:stream",
    ):
        mime = str(
            meta.get("og:audio:type" if name.startswith("og:audio") else "og:video:type") or ""
        )
        add(
            meta.get(name),
            kind_from_mime(mime),
            container=container_from_mime(mime),
            protocol=stream_protocol_of("", mime=mime),
        )

    for el in doc.xpath("//link[@rel='alternate']"):
        mime = str(el.get("type") or "").lower()
        href = el.get("href")
        if "oembed" in mime or not href:
            continue
        if (
            mime.startswith(("video/", "audio/"))
            or "mpegurl" in mime
            or "dash" in mime
            or plausible_media(href, None)
        ):
            add(href, kind_from_mime(mime), protocol=stream_protocol_of("", mime=mime))

    for el in doc.xpath("//link[@href][@as]"):
        as_kind = str(el.get("as") or "").lower()
        if as_kind in ("video", "audio"):
            add(el.get("href"), "audio" if as_kind == "audio" else None)

    def add_iframe(raw_url: Any) -> None:
        absolute = html_mod.absolute_url(base, raw_url)
        if (
            absolute
            and absolute != final_url
            and absolute not in iframes
            and not _ad_iframe(absolute)
        ):
            iframes.append(absolute)

    for el in doc.iter("iframe", "embed"):
        for attr in ("src", "data", "data-src", "data-lazy-src", "data-embed"):
            if el.get(attr):
                add_iframe(el.get(attr))
                break
    for el in doc.xpath("//meta[@http-equiv][@content]"):
        if str(el.get("http-equiv") or "").lower() == "refresh" and (
            m := re.search(r"url\s*=\s*([^;]+)", str(el.get("content") or ""), re.I)
        ):
            add_iframe(m.group(1).strip("'\" "))
    for el in doc.xpath("//object[@data]"):
        add_iframe(el.get("data"))
    for el in doc.xpath("//a[@href]"):
        add(el.get("href"), allow_extensionless=el.get("download") is not None)

    if "data-" in text and ("{" in text or "[" in text):
        for el in doc.xpath("//*[@*[starts-with(local-name(), 'data-')]]"):
            for attr, val in el.attrib.items():
                if not attr.startswith("data-") or len(val) > _MAX_ATTR_BYTES:
                    continue
                if "{" not in val and "[" not in val:
                    continue
                stripped = (html.unescape(val) if "&" in val else val).strip()
                if stripped[:1] not in ("{", "["):
                    continue
                cfg = html_mod._loads_lenient(stripped)
                if cfg is None:
                    continue
                cfg_facts = html_mod.json_facts([cfg])
                for entry in cfg_facts["media"]:
                    if (u := str(entry.get("url") or "")) and plausible_media(u, entry.get("hint")):
                        add(u, entry.get("hint"), label=entry.get("label"))
                for sub in cfg_facts["subtitles"]:
                    add_sub(sub.get("url"), sub.get("lang"), sub.get("name"))

    script_bodies = [body for _el, body in scripts if body]
    script_text = "\n".join(script_bodies)
    decoded_input = script_text
    if "%3a%2f%2f" in text.lower() and "%3a%2f%2f" not in script_text.lower():
        decoded_input = f"{script_text}\n{text}"
    unescaped_text = html.unescape(text) if "&" in text else text
    if "\\/" in unescaped_text:
        unescaped_text = unescaped_text.replace("\\\\/", "/").replace("\\/", "/")
    scan_parts = [unescaped_text]
    for val in html_mod.decoded_strings(decoded_input) if decoded_input else ():
        if "\\/" in val:
            val = val.replace("\\\\/", "/").replace("\\/", "/")
        scan_parts.append(val)
        if html_mod.urlish(val) and plausible_media(val, None):
            add(val)
            continue
        if val[:1] not in ("{", "["):
            continue
        decoded = html_mod._loads_lenient(val)
        if decoded is None:
            continue
        dfacts = html_mod.json_facts([decoded])
        for entry in dfacts["media"]:
            if (u := str(entry.get("url") or "")) and plausible_media(u, entry.get("hint")):
                add(u, entry.get("hint"), label=entry.get("label"))
        for sub in dfacts["subtitles"]:
            add_sub(sub.get("url"), sub.get("lang"), sub.get("name"))
    scan_text = "\n".join(scan_parts) if len(scan_parts) > 1 else scan_parts[0]
    if "//" in scan_text:
        for m in _MEDIA_URL_RE.finditer(scan_text):
            raw_u = m.group(0)
            add(html.unescape(raw_u) if "&" in raw_u else raw_u)
        for m in _SUBTITLE_URL_RE.finditer(scan_text):
            raw_s = m.group(0)
            add_sub(html.unescape(raw_s) if "&" in raw_s else raw_s)
    if script_text or len(scan_parts) > 1:
        js_scan = (
            "\n".join((script_text, *scan_parts[1:])) if script_text else "\n".join(scan_parts[1:])
        )
        for assembled in html_mod.js_assemblies(js_scan):
            add(assembled)
        if "(" in js_scan:
            for m in html_mod.JS_SRC_CALL.finditer(js_scan):
                if (arg := html_mod.js_unescape(m.group(1))) and html_mod.urlish(arg):
                    add(arg)

    for entry in facts["media"]:
        if (u := str(entry.get("url") or "")) and plausible_media(u, entry.get("hint")):
            add(u, entry.get("hint"), label=entry.get("label"))
    for sub in facts["subtitles"]:
        add_sub(sub.get("url"), sub.get("lang"), sub.get("name"))

    if has_dedicated is not None:
        iframes.sort(key=lambda u: not has_dedicated(u))
    raw_item: dict[str, Any] = {"id": final_url, "pageUrl": final_url, "formats": candidates}
    for key in _ITEM_META_KEYS:
        if val := facts.get(key):
            raw_item[key] = val
    if subtitles:
        raw_item["subtitles"] = subtitles

    return {
        "input": final_url,
        "finalUrl": final_url,
        "extractor": "custom",
        "items": [raw_item] if candidates else [],
        "title": facts["title"] or None,
        "thumbnail": facts["thumbnail"],
        "durationSecs": facts["durationSecs"],
        "description": facts["description"],
        "uploader": facts["uploader"],
        "publishedAt": facts["publishedAt"],
        "width": facts["width"],
        "height": facts["height"],
        "title_source": facts["title_source"],
        "oembed": facts["oembed"],
        "_iframes": iframes[:MAX_IFRAMES],
    }


def _merge_oembed(page: dict[str, Any], item: dict[str, Any] | None, data: dict[str, Any]) -> None:
    title = str(data.get("title") or "").strip()
    thumb = str(data.get("thumbnail_url") or "").strip()
    uploader = str(data.get("author_name") or "").strip()
    try:
        dur = float(str(data.get("duration") or "").strip() or 0) or None
    except ValueError:
        dur = None
    for target in (page, item):
        if target is None:
            continue
        if title and not target.get("title"):
            target["title"] = title
            target["title_source"] = "oembed"
        if thumb and not target.get("thumbnail") and not site_asset(thumb):
            target["thumbnail"] = thumb
        if uploader and not target.get("uploader"):
            target["uploader"] = uploader
        if dur and not target.get("durationSecs"):
            target["durationSecs"] = dur


def _item_rank(item: dict[str, Any]) -> tuple[int, int, int]:
    formats = item.get("formats") or []
    real = sum(1 for f in formats if f.get("container") or f.get("reprId"))
    height = max(((f.get("quality") or {}).get("height") or 0 for f in formats), default=0)
    return (int(real > 0), height, real)


def _merge_subtitles(dst: dict[str, Any], src: dict[str, Any]) -> None:
    have = {str(s.get("url") or "") for s in dst.get("subtitles") or []}
    for sub in src.get("subtitles") or []:
        url = str(sub.get("url") or "")
        if url and url not in have:
            dst.setdefault("subtitles", []).append(sub)
            have.add(url)


def _dedupe_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    groups: dict[str, list[dict[str, Any]]] = {}
    order: list[str] = []
    for item in items:
        page = item.pop("_page", None) or item.get("pageUrl") or ""
        if page not in groups:
            groups[page] = []
            order.append(page)
        groups[page].append(item)
    out: list[dict[str, Any]] = []
    for page in order:
        group = groups[page]
        page_items = [
            it
            for it in group
            if not (
                urls := {str(f.get("url") or "") for f in it.get("formats") or [] if f.get("url")}
            )
            or urls == {page}
        ]
        media = [it for it in group if it not in page_items]
        best: dict[tuple[str, ...], dict[str, Any]] = {}
        media_order: list[tuple[str, ...]] = []
        for it in media:
            key = tuple(
                sorted(str(f.get("url") or "") for f in it.get("formats") or [] if f.get("url"))
            )
            cur = best.get(key)
            if cur is None:
                best[key] = it
                media_order.append(key)
            elif _item_rank(it) > _item_rank(cur):
                _merge_subtitles(it, cur)
                best[key] = it
            else:
                _merge_subtitles(cur, it)
        chosen = [best[k] for k in media_order]
        if chosen:
            richest = max(chosen, key=_item_rank)
            for it in page_items:
                _merge_subtitles(richest, it)
            out.extend(chosen)
            continue
        pbest: dict[tuple[Any, ...], dict[str, Any]] = {}
        porder: list[tuple[Any, ...]] = []
        for it in page_items:
            key = ((it.get("title") or "").strip().lower(), it.get("durationSecs"), it.get("id"))
            cur = pbest.get(key)
            if cur is None:
                pbest[key] = it
                porder.append(key)
            elif _item_rank(it) > _item_rank(cur):
                _merge_subtitles(it, cur)
                pbest[key] = it
            else:
                _merge_subtitles(cur, it)
        out.extend(pbest[k] for k in porder)
    return out


class PageDiscoverer:
    """Custom HTML/API/iframe discovery plus extension-sniffed fallback."""

    def __init__(
        self,
        cookies: CookieJarStore,
        prober: MediaProber,
        ytdlp: YtdlpExtractor,
        enrich_streams: Any = None,
        merge_streams: Any = None,
    ) -> None:
        self._cookies = cookies
        self._prober = prober
        self._ytdlp = ytdlp
        self._enrich_streams = enrich_streams
        self._merge_streams = merge_streams

    def set_stream_hooks(self, enrich_streams: Any, merge_streams: Any) -> None:
        self._enrich_streams = enrich_streams
        self._merge_streams = merge_streams

    def _api_probe(
        self, opts: ExtractOptions, page_url: str, endpoint: tuple[str, dict[str, Any] | None]
    ) -> dict[str, Any] | None:
        url, post = endpoint
        try:
            payload = html_mod.decrypt_playback(
                html_mod.fetch_api_json(opts, url, self._cookies, post)
            )
            if not isinstance(payload, dict):
                return None
            facts = html_mod.json_facts([payload])
            formats = [
                cand
                for entry in facts["media"]
                if (abs_u := html_mod.absolute_url(page_url, entry.get("url")))
                and (
                    cand := _candidate(abs_u, page_url, entry.get("hint"), label=entry.get("label"))
                )
            ]
        except Exception as exc:
            log.debug("api probe failed", url=url, error=clean_text(str(exc)))
            return None
        if not formats:
            return None
        subtitles = [
            _subtitle(abs_u, sub.get("lang"), sub.get("name"))
            for sub in facts.get("subtitles") or ()
            if (abs_u := html_mod.absolute_url(page_url, sub.get("url")))
        ]
        return {
            "formats": formats,
            "subtitles": subtitles,
            "meta": {
                "title": facts.get("title"),
                "thumbnail": facts.get("thumbnail"),
                "durationSecs": facts.get("duration"),
            },
        }

    def _pcfg_media(self, opts: ExtractOptions, page_url: str, text: str) -> dict[str, Any] | None:
        match = _PCFG_JSON.search(text)
        if not match:
            return None
        try:
            cfg = orjson.loads(match.group(1))
        except ValueError:
            return None
        if not isinstance(cfg, dict):
            return None
        src = str(cfg.get("src") or "")
        vid = str(cfg.get("id") or "")
        if not src and vid and cfg.get("pk"):
            plan_text = "undefined" if "plan" not in cfg else orjson.dumps(cfg["plan"]).decode()
            pd = hashlib.sha256(plan_text.encode()).hexdigest()
            parts = urlsplit(page_url)
            payload = html_mod.fetch_api_json(
                opts,
                f"{parts.scheme}://{parts.netloc}/x/k/{quote(vid)}",
                self._cookies,
                {"bc": "", "pd": pd, "pk": cfg["pk"], "pe": cfg.get("pe") or 0},
            )
            if isinstance(payload, dict) and payload.get("ok"):
                src = str(payload.get("src") or "")
        abs_u = html_mod.absolute_url(page_url, src)
        if not abs_u or not (cand := _candidate(abs_u, page_url)):
            return None
        return {
            "formats": [cand],
            "meta": {"title": cfg.get("title"), "thumbnail": cfg.get("poster")},
        }

    async def _discover_api_item(
        self, opts: ExtractOptions, page_url: str, text: str
    ) -> dict[str, Any] | None:
        found = (
            await asyncio.to_thread(self._pcfg_media, opts, page_url, text)
            if _PCFG_JSON.search(text)
            else None
        )
        if found is None and (endpoints := html_mod.api_endpoints(page_url, text)):
            sem = asyncio.Semaphore(min(len(endpoints), MAX_API_WORKERS))

            async def one(ep: tuple[str, dict[str, Any] | None]) -> dict[str, Any] | None:
                async with sem:
                    return await asyncio.to_thread(self._api_probe, opts, page_url, ep)

            tasks = [asyncio.create_task(one(ep)) for ep in endpoints]
            try:
                for finished in asyncio.as_completed(tasks):
                    result = await finished
                    if result:
                        found = result
                        break
            finally:
                pending = [t for t in tasks if not t.done()]
                for t in pending:
                    t.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)
        if not found:
            return None
        item: dict[str, Any] = {
            "id": page_url,
            "pageUrl": page_url,
            "formats": found["formats"],
            **{k: v for k, v in found["meta"].items() if v},
        }
        if subs := found.get("subtitles"):
            item["subtitles"] = subs
        return item

    async def _resolve_child(
        self, opts: ExtractOptions, kind: str, url: str
    ) -> tuple[Any, list[dict[str, Any]], list[dict[str, Any]]]:
        try:
            if kind == "oembed":
                return (
                    await asyncio.to_thread(html_mod.fetch_oembed, opts, url, self._cookies),
                    [],
                    [],
                )
            fetched = await asyncio.to_thread(html_mod.fetch_page, opts, url, self._cookies)
            if fetched is None:
                return None, [], []
            child_final, child_text = fetched
            child = await asyncio.to_thread(
                discover_page, child_text, child_final, has_dedicated=self._ytdlp.has_dedicated
            )
            child_items = child.get("items") or []
            if (not child_items or _PCFG_JSON.search(child_text)) and (
                api_item := await self._discover_api_item(opts, child_final, child_text)
            ):
                child_items = [api_item]
            if child_items:
                return None, child_items, []
            if await asyncio.to_thread(self._ytdlp.has_dedicated, child_final):
                delegated = await self._ytdlp.extract(
                    opts, child_final, enrich_streams=self._enrich_streams
                )
                return None, [], delegated.get("items") or []
        except Exception as exc:
            log.debug("custom child resolution failed", url=url, error=type(exc).__name__)
        return None, [], []

    async def probe_items(
        self,
        opts: ExtractOptions,
        raw_items: list[dict[str, Any]],
        page_ref: str,
        page_meta: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        stats: dict[str, int] | None = None,
    ) -> list[dict[str, Any]]:
        sub_opts = msgspec.structs.replace(opts, referer=page_ref)
        meta = dict(page_meta or {})
        if opts.thumbnail:
            meta["thumbnail"] = opts.thumbnail
        if len(raw_items) > 1:
            for k in ("thumbnail", "width", "height"):
                meta.pop(k, None)
        ctx_title = pick_page_title(meta, opts, page_ref)
        if str(meta.get("title_source") or "").strip().lower() in LOW_TITLE_SOURCES and ctx_title:
            for item in raw_items:
                item["title"] = ctx_title

        sem = asyncio.Semaphore(MAX_PROBE_WORKERS)
        shared_probes: dict[tuple[Any, ...], asyncio.Task[dict[str, Any]]] = {}

        async def probe_one_item(raw_item: dict[str, Any]) -> dict[str, Any] | None:
            raw_cands = [
                {
                    **cand,
                    "headers": {
                        **(cand.get("headers") or {}),
                        "referer": (cand.get("headers") or {}).get("referer") or page_ref,
                    },
                }
                for cand in (raw_item.get("formats") or [])
                if not is_stream_format(cand)
            ]
            if stats is not None:
                stats["directRaw"] = stats.get("directRaw", 0) + len(raw_cands)
            cands = order_candidates(raw_cands)
            kept = {dedup_key(str(c.get("url") or "")) for c in cands}
            cands += [
                c
                for c in raw_cands
                if _is_media_cand(c) and dedup_key(str(c.get("url") or "")) not in kept
            ][:MAX_CANDIDATES]
            if stats is not None:
                stats["ordered"] = stats.get("ordered", 0) + len(cands)
            if not cands:
                return None
            quality_by_path = {
                path_key(str(c.get("url") or "")): c["quality"] for c in cands if c.get("quality")
            }
            merged: list[dict[str, Any]] = []
            probed_meta: dict[str, Any] = {}
            probed_dur: float | None = None
            sub_map: dict[str, dict[str, Any]] = {}

            def add_subs(tracks: Iterable[dict[str, Any]] | None) -> None:
                for tr in tracks or ():
                    if (u := str(tr.get("url") or "")) and u not in sub_map:
                        sub_map[u] = _subtitle(u, tr.get("lang"), tr.get("name"))

            add_subs(raw_item.get("subtitles"))

            async def probe_cand(cand: dict[str, Any]) -> dict[str, Any]:
                if is_media_url(str(cand.get("url") or "")):
                    return {"items": []}
                ref = cand["headers"]["referer"]
                popts = (
                    msgspec.structs.replace(sub_opts, referer=ref)
                    if ref and ref != sub_opts.referer
                    else sub_opts
                )
                key = (
                    dedup_key(str(cand.get("url") or "")),
                    ref,
                    tuple(sorted((str(k), str(v)) for k, v in (headers or {}).items())),
                )
                task = shared_probes.get(key)
                if task is None:

                    async def run() -> dict[str, Any]:
                        async with sem:
                            return await self._ytdlp.extract(
                                popts, str(cand["url"]), probe=True, headers=headers
                            )

                    task = asyncio.create_task(run())
                    shared_probes[key] = task
                return await task

            has_master = any(
                is_stream_format(c)
                and media_role(str(c.get("url") or ""), str(c.get("kind") or "")) == "master"
                for c in raw_item.get("formats") or []
            )
            sib_groups = [] if has_master else [build_rendition_siblings(c, cands) for c in cands]
            sibs: list[dict[str, Any]] = []
            seen_sibs: set[str] = set()
            for depth in range(max((len(g) for g in sib_groups), default=0)):
                for g in sib_groups:
                    if depth < len(g):
                        key = dedup_key(str(g[depth].get("url") or ""))
                        if key not in seen_sibs:
                            seen_sibs.add(key)
                            sibs.append(g[depth])
            sibs = sibs[:MAX_CANDIDATES]

            async def verify_sib(sib: dict[str, Any]) -> bool:
                async with sem:
                    return await asyncio.to_thread(self._prober.verify_and_stat, sib, sub_opts)

            p_tasks = [asyncio.create_task(probe_cand(c)) for c in cands]
            s_tasks = [asyncio.create_task(verify_sib(s)) for s in sibs]
            results = await asyncio.gather(*(p_tasks + s_tasks), return_exceptions=True)

            for cand, probed in zip(cands, results[: len(p_tasks)], strict=True):
                if not isinstance(probed, dict):
                    probed = {"items": []}
                cand_ref = cand["headers"]["referer"]
                got = 0
                if has_media(probed):
                    for p_item in probed.get("items") or []:
                        probed_meta = probed_meta or p_item
                        probed_dur = probed_dur or (
                            float(p_item["durationSecs"]) if p_item.get("durationSecs") else None
                        )
                        add_subs(p_item.get("subtitles"))
                        for raw_fmt in p_item.get("formats") or []:
                            if is_stream_format(raw_fmt):
                                continue
                            fmt = copy.deepcopy(raw_fmt)
                            fmt.setdefault("headers", {})["referer"] = cand_ref
                            fmt["pageUrl"] = str(cand.get("url") or "")
                            if q := cand.get("quality") or quality_by_path.get(
                                path_key(str(fmt.get("url") or ""))
                            ):
                                fq = fmt.setdefault("quality", {})
                                for k in (
                                    "height",
                                    "width",
                                    "label",
                                    "bandwidth",
                                    "fps",
                                    "hdr",
                                    "channels",
                                    "sampleRate",
                                ):
                                    if fq.get(k) is None and q.get(k) is not None:
                                        fq[k] = q[k]
                            if not fmt.get("codecs") and (cc := cand.get("codecs")):
                                fmt["codecs"] = cc
                            if (c_cont := container_of(str(cand.get("url") or ""))) and (
                                str(fmt.get("container") or "")
                                not in (ALL_VIDEO_EXTS | ALL_AUDIO_EXTS)
                            ):
                                fmt["container"] = c_cont
                            merged.append(fmt)
                            got += 1
                if got == 0 and (
                    is_media_url(str(cand.get("url") or ""))
                    or cand.get("container")
                    or cand.get("codecs")
                ):
                    cand.setdefault("pageUrl", cand.get("url"))
                    merged.append(cand)

            for sib, ok in zip(sibs, results[len(p_tasks) :], strict=True):
                if ok is True:
                    sib.setdefault("pageUrl", page_ref)
                    merged.append(sib)
            if stats is not None:
                stats["merged"] = stats.get("merged", 0) + len(merged)
            if not merged:
                return None
            dur = (
                raw_item.get("durationSecs")
                or probed_meta.get("durationSecs")
                or probed_dur
                or meta.get("durationSecs")
            )
            item: dict[str, Any] = {
                "id": str(raw_item.get("id") or probed_meta.get("id") or page_ref),
                "pageUrl": str(raw_item.get("pageUrl") or page_ref),
                "formats": merged,
                "_page": str(raw_item.get("pageUrl") or page_ref),
            }
            title = (
                raw_item.get("title")
                or probed_meta.get("title")
                or ctx_title
                or filename_title(str(merged[0].get("url") or ""))
            )
            if title:
                item["title"] = title
            if dur:
                item["durationSecs"] = float(dur)
            for k in ("description", "uploader", "publishedAt"):
                if val := raw_item.get(k) or probed_meta.get(k) or meta.get(k):
                    item[k] = val
            for k in ("width", "height"):
                if val := raw_item.get(k) or probed_meta.get(k) or meta.get(k):
                    item[k] = int(val)
                else:
                    nums = [
                        int(v)
                        for f in merged
                        if isinstance(v := (f.get("quality") or {}).get(k), (int, float)) and v
                    ]
                    if nums:
                        item[k] = max(nums)
            if thumb := next(
                (
                    str(t)
                    for t in (
                        raw_item.get("thumbnail"),
                        probed_meta.get("thumbnail"),
                        meta.get("thumbnail"),
                    )
                    if t and not site_asset(str(t))
                ),
                None,
            ):
                item["thumbnail"] = thumb
            if sub_map:
                item["subtitles"] = list(sub_map.values())
            return item

        raw_results = await asyncio.gather(
            *(probe_one_item(r) for r in raw_items), return_exceptions=True
        )
        items = _dedupe_items([r for r in raw_results if isinstance(r, dict)])
        for item in items:
            item["sourceFormats"] = copy.deepcopy(item.get("formats") or [])
            item["formats"] = finalize_links(item.get("formats") or [], item.get("durationSecs"))
        items = [it for it in items if it.get("formats")]
        if stats is not None:
            stats["postFinalize"] = sum(len(it.get("formats") or ()) for it in items)

        ffprobe_items: list[dict[str, Any]] = []
        ffprobe_seen_items: set[int] = set()
        ffprobe_ids: set[int] = set()
        for item in items:
            fmts = item.get("formats") or []
            if 1 <= len(fmts) <= 4:
                for fmt in fmts:
                    if fmt.get("kind") in ("progressive", "audio") and str(
                        fmt.get("url") or ""
                    ).startswith(("http://", "https://")):
                        missing_dim = (
                            fmt.get("kind") != "audio"
                            and (fmt.get("quality") or {}).get("height") is None
                        )
                        if missing_dim or item.get("durationSecs") is None or not item.get("title"):
                            ffprobe_ids.add(id(fmt))
                            if id(item) not in ffprobe_seen_items:
                                ffprobe_seen_items.add(id(item))
                                ffprobe_items.append(item)
        stat_only = [f for it in items for f in it["formats"] if id(f) not in ffprobe_ids]

        async def run_ffprobes() -> None:
            if not ffprobe_items:
                return
            fsem = asyncio.Semaphore(min(len(ffprobe_items), 4))

            async def one(target: dict[str, Any]) -> None:
                async with fsem:
                    await asyncio.to_thread(self._prober.enrich_item, sub_opts, target)

            await asyncio.gather(*(one(it) for it in ffprobe_items))

        await asyncio.gather(run_ffprobes(), self._prober.probe_direct_files(stat_only, sub_opts))
        for item in items:
            merge_probe_metadata(item.get("sourceFormats") or [], item.get("formats") or [])
            item["sourceFormats"] = public_format_rows(item.get("sourceFormats") or [])
            item["formats"] = finalize_links(item.get("formats") or [], item.get("durationSecs"))
            for fmt in item["formats"]:
                fmt.pop("_filename", None)
        final_items = [it for it in items if it.get("formats")]
        if stats is not None:
            stats["final"] = sum(len(it.get("formats") or ()) for it in final_items)
        return final_items

    async def extract_custom(self, opts: ExtractOptions, url: str) -> dict[str, Any] | None:
        if is_media_url(url):
            return None
        fetched, fetch_err = await asyncio.to_thread(
            html_mod.fetch_page_with_error, opts, url, self._cookies
        )
        if fetched is None:
            if not fetch_err:
                return None
            if "challenge" in fetch_err.lower() or "http 403" in fetch_err.lower():
                log.warning("custom page fetch blocked", url=url, error=fetch_err)
            return {
                "input": url,
                "items": [],
                "extractor": "custom",
                "error": fetch_err,
                "errorCode": CODE_FAIL,
            }
        final_url, text = fetched
        try:
            page = await asyncio.to_thread(
                discover_page,
                text,
                final_url,
                title_hint=opts.title,
                thumbnail_hint=opts.thumbnail,
                has_dedicated=self._ytdlp.has_dedicated,
            )
        except Exception as exc:
            log.warning("custom page parse failed", url=url, error=clean_text(str(exc)))
            return None

        iframes = page.pop("_iframes", [])
        oembed_url = page.pop("oembed", None)
        raw_items: list[dict[str, Any]] = [
            it for it in page.get("items") or [] if isinstance(it, dict)
        ]
        parent = raw_items[0] if raw_items else None
        extra_items: list[dict[str, Any]] = []

        api_task = (
            asyncio.create_task(self._discover_api_item(opts, final_url, text))
            if parent is None or _PCFG_JSON.search(text)
            else None
        )
        child_specs = [("iframe", u) for u in iframes]
        if oembed_url and (
            not page.get("title") or not page.get("thumbnail") or not page.get("durationSecs")
        ):
            child_specs.append(("oembed", oembed_url))
        child_tasks = [asyncio.create_task(self._resolve_child(opts, k, u)) for k, u in child_specs]

        api_item = None
        try:
            if api_task is not None:
                api_item = await api_task
        except asyncio.CancelledError, Exception:
            for t in child_tasks:
                t.cancel()
            if child_tasks:
                await asyncio.gather(*child_tasks, return_exceptions=True)
            raise

        if api_item:
            parent = api_item
            raw_items = [api_item]
            page["items"] = raw_items
            if api_item.get("title"):
                if page.get("title_source") in LOW_TITLE_SOURCES:
                    page["title"] = api_item["title"]
                page["title_source"] = "api"
            for k in _ITEM_META_KEYS:
                if not page.get(k) and api_item.get(k):
                    page[k] = api_item[k]

        if child_specs:
            children = await asyncio.gather(*child_tasks)
            for (kind, _u), (payload, c_items, delegated) in zip(
                child_specs, children, strict=True
            ):
                if kind == "oembed":
                    if isinstance(payload, dict):
                        _merge_oembed(page, parent, payload)
                elif c_items:
                    if parent is None:
                        parent = {"id": final_url, "pageUrl": final_url, "formats": []}
                        raw_items = [parent]
                    for ci in c_items:
                        raw_parent_formats = parent.setdefault("formats", [])
                        if isinstance(raw_parent_formats, list):
                            raw_parent_formats.extend(ci.get("formats") or [])
                        raw_parent_subs = parent.setdefault("subtitles", [])
                        if isinstance(raw_parent_subs, list):
                            raw_parent_subs.extend(ci.get("subtitles") or [])
                        for k in _ITEM_META_KEYS:
                            if not parent.get(k) and ci.get(k):
                                parent[k] = ci[k]
                elif delegated:
                    extra_items.extend(delegated)
                    if not page.get("title"):
                        page["title"] = delegated[0].get("title")
                        page["thumbnail"] = page.get("thumbnail") or delegated[0].get("thumbnail")
                        page["durationSecs"] = page.get("durationSecs") or delegated[0].get(
                            "durationSecs"
                        )

        raw_streams: list[dict[str, Any]] = []
        for idx, item in enumerate(raw_items):
            group = str(item.get("id") or item.get("pageUrl") or idx)
            for fmt in item.get("formats") or []:
                if isinstance(fmt, dict) and is_stream_format(fmt):
                    sfmt = dict(fmt)
                    sfmt.setdefault("streamGroup", group)
                    raw_streams.append(sfmt)
        raw_streams = order_stream_candidates(raw_streams)[:8]

        if (resolved := pick_page_title(page, opts, final_url)) and resolved != page.get("title"):
            page["title"] = resolved
            page["title_source"] = "hint"

        probe_stats: dict[str, int] = {}

        async def probe_direct() -> list[dict[str, Any]]:
            if not raw_items:
                return []
            return await self.probe_items(
                opts,
                raw_items,
                final_url,
                page,
                page_fetch_headers(opts, final_url),
                stats=probe_stats,
            )

        async def probe_streams() -> tuple[list[dict[str, Any]], str | None]:
            if not raw_streams or self._enrich_streams is None:
                return [], None
            info = {
                "webpage_url": final_url,
                "title": pick_page_title(page, opts, final_url),
                "thumbnail": page.get("thumbnail"),
                "duration": page.get("durationSecs"),
                "description": page.get("description"),
                "uploader": page.get("uploader"),
                "timestamp": page.get("publishedAt"),
                "width": page.get("width"),
                "height": page.get("height"),
                "formats": raw_streams,
            }
            return await self._enrich_streams(
                msgspec.structs.replace(opts, referer=final_url), info, []
            )

        probed_items, (stream_items, stream_error) = await asyncio.gather(
            probe_direct(), probe_streams()
        )
        if stream_items and self._merge_streams is not None:
            page["items"] = self._merge_streams(probed_items, stream_items)
        else:
            page["items"] = probed_items
        if extra_items:
            page["items"] = list(page.get("items") or []) + extra_items
        if raw_items and not page["items"]:
            page["error"] = stream_error or "no media found on page"
            page["errorCode"] = CODE_NO_MEDIA
            sample = [
                f"{c.get('kind')}:{c.get('container') or '-'}"
                f":{junk_kind(str(c.get('url') or '')) or '-'}"
                f":{(c.get('quality') or {}).get('height') or '-'}"
                f":{urlsplit(str(c.get('url') or '')).netloc}"
                f"{urlsplit(str(c.get('url') or '')).path[:60]}"
                for it in raw_items
                for c in (it.get("formats") or ())[:12]
            ][:12]
            log.info(
                "custom extract dropped all candidates",
                url=url,
                durationSecs=page.get("durationSecs"),
                directRaw=probe_stats.get("directRaw", 0),
                ordered=probe_stats.get("ordered", 0),
                merged=probe_stats.get("merged", 0),
                postFinalize=probe_stats.get("postFinalize", 0),
                final=probe_stats.get("final", 0),
                streams=len(raw_streams),
                streamError=stream_error,
                sample=sample,
            )
        page.pop("title_source", None)
        log.info(
            "custom extract complete",
            url=url,
            items=len(page.get("items") or []),
            candidates=len(raw_items[0].get("formats") or []) if raw_items else 0,
        )
        return page

    async def extract_sniffed(
        self, opts: ExtractOptions, source_url: str, page_meta: dict[str, Any] | None = None
    ) -> dict[str, Any] | None:
        links: list[dict[str, Any]] = []
        subtitles: list[dict[str, Any]] = []
        sub_seen: set[str] = set()
        seen = {source_url}
        for ctx in opts.contexts:
            if not ctx.url or ctx.url in seen:
                continue
            seen.add(ctx.url)
            if _SUBTITLE_URL_RE.fullmatch(ctx.url):
                if ctx.url not in sub_seen and len(subtitles) < MAX_SUBTITLES:
                    sub_seen.add(ctx.url)
                    subtitles.append(_subtitle(ctx.url, None, ctx.label))
                continue
            kind = (ctx.kind or "").lower()
            proto = stream_protocol_of(ctx.url, kind, mime=ctx.mime, protocol=ctx.protocol)
            role = (ctx.stream_role or "").lower() or None
            if kind == "hls-master":
                role = role or "master"
            if proto or kind in ("stream", "hls", "hls-master", "dash"):
                hint = proto or ("dash" if kind == "dash" else "hls")
                if role not in ("master", "variant"):
                    r = media_role(ctx.url, hint)
                    role = r if r in ("master", "variant") else None
                kind = "stream"
            else:
                kind = kind_from_mime(ctx.mime or "") or media_kind_of(ctx.url)
                if kind == "stream" and role not in ("master", "variant"):
                    r = media_role(ctx.url, proto)
                    role = r if r in ("master", "variant") else None
                if kind == "progressive" and container_of(ctx.url) is None:
                    continue
            link: dict[str, Any] = {"url": ctx.url, "kind": kind}
            if proto:
                link["protocol"] = proto
            if role in ("master", "variant"):
                link["streamRole"] = role
            if container := container_of(ctx.url) or container_from_mime(ctx.mime or ""):
                link["container"] = container
            quality: dict[str, Any] = {}
            if ctx.height:
                quality["height"] = int(ctx.height)
            elif h := height_from_url(ctx.url):
                quality["height"] = h
            if ctx.width:
                quality["width"] = int(ctx.width)
            if ctx.label:
                quality["label"] = ctx.label
            if quality:
                link["quality"] = quality
            if ctx.codecs:
                link["codecs"] = ctx.codecs
            if (
                ref := next((h.value for h in ctx.headers if h.name.lower() == "referer"), None)
                or opts.referer
            ):
                link["headers"] = {"referer": ref}
            links.append(link)

        ordered = order_candidates(links, limit=MAX_CANDIDATES)
        if not ordered:
            return None
        meta = page_meta or {}
        page_ref = meta.get("finalUrl") or opts.referer or source_url
        item: dict[str, Any] = {"id": source_url, "pageUrl": page_ref, "formats": ordered}
        if subtitles:
            item["subtitles"] = subtitles
        if title := pick_page_title(page_meta, opts, source_url):
            item["title"] = title
        if thumb := opts.thumbnail or meta.get("thumbnail"):
            item["thumbnail"] = thumb
        if dur := meta.get("durationSecs"):
            item["durationSecs"] = float(dur)
        for k in ("description", "uploader", "publishedAt", "width", "height"):
            if val := meta.get(k):
                item[k] = val

        stream_fmts = [f for f in ordered if is_stream_format(f)]
        direct_fmts = [f for f in ordered if not is_stream_format(f)]

        async def do_direct() -> list[dict[str, Any]]:
            if not direct_fmts:
                return []
            item["formats"] = direct_fmts
            return await self.probe_items(opts, [item], page_ref, page_meta)

        async def do_streams() -> list[dict[str, Any]]:
            if not stream_fmts or self._enrich_streams is None:
                return []
            info = dict(page_meta or {})
            info["formats"] = stream_fmts
            info.setdefault("webpage_url", page_ref)
            if info.get("duration") is None and info.get("durationSecs") is not None:
                info["duration"] = info["durationSecs"]
            try:
                enriched, _ = await self._enrich_streams(opts, info, [])
            except Exception:
                log.debug("sniffed stream enrichment failed", url=source_url, exc_info=True)
                return []
            else:
                return enriched

        direct_items, stream_items = await asyncio.gather(do_direct(), do_streams())
        items = (
            self._merge_streams(direct_items, stream_items)
            if stream_items and self._merge_streams is not None
            else direct_items
        )
        if subtitles:
            for out_item in items:
                _merge_subtitles(out_item, {"subtitles": subtitles})
        return (
            {"input": source_url, "finalUrl": page_ref, "extractor": "extension", "items": items}
            if items
            else None
        )
