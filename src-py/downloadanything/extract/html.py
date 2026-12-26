"""Bounded page fetch, HTML parsing, embedded-state decoding, and JS URL recovery."""

from __future__ import annotations

import base64
import re
from collections.abc import Callable
from typing import Any, ClassVar
from urllib.parse import unquote, urljoin, urlsplit

import orjson
import structlog
from defusedxml import ElementTree as SafeET
from lxml import html as lxml_html
from yt_dlp.aes import aes_gcm_decrypt_and_verify
from yt_dlp.extractor.common import InfoExtractor
from yt_dlp.utils import js_to_json

from ..log import clean_text
from ..media.classify import is_media_url, plausible_media, site_asset
from ..net import (
    CookieJarStore,
    fetch_public_response,
    host_matches,
    host_of,
    replay_context_headers,
)
from ..schema.taxonomy import DEFAULT_ACCEPT_LANG, DEFAULT_UA, IMAGE_EXTS, MEDIA_EXTS
from ..schema.wire import ExtractOptions
from .values import as_duration, as_int, as_text, as_timestamp

log = structlog.get_logger(__name__)

MAX_PAGE_BYTES = 8 * 1024 * 1024
MAX_OEMBED_BYTES = 256 * 1024
MAX_API_BYTES = 512 * 1024
MAX_SCRIPT_BYTES = 1024 * 1024
MAX_PAIR_BYTES = 2 * 1024 * 1024
MAX_JSON_NODES = 20_000
MAX_JSON_DEPTH = 12
MAX_BLOCKS = 40
MAX_API_PATHS = 4
_MAX_DECODED = 64

_CHARSET_RE = re.compile(r"charset=['\"]?([\w-]+)", re.I)
_IMAGE_SET = frozenset(IMAGE_EXTS)
_CONTAINER_TAIL = re.compile(rf"\.(?:{'|'.join(sorted(MEDIA_EXTS))})$", re.I)
_GENERIC_TITLES = frozenset(
    {
        "",
        "loading",
        "video",
        "videos",
        "watch",
        "player",
        "media",
        "embed",
        "untitled",
        "home",
        "index",
        "page",
        "default",
    }
)
_HEX_ID_RE = re.compile(r"[0-9a-f]{20,}")
_SITE_SEPARATORS = (" - ", " | ", " — ", " – ", " · ", " • ")
_PLAYER_CONTEXT = re.compile(r"player|poster|thumb|cover|video|preview|artwork", re.I)
_TAG_RE = re.compile(r"<[^>]+>")
_DOC_TITLE = re.compile(r"document\.title\s*=\s*", re.S)
_DOC_TITLE_DECODE = re.compile(
    r"""document\.title\s*=\s*decodeURIComponent\(\s*(['"])((?:\\.|(?!\1).)*)\1\s*\)""",
    re.S,
)
_JS_STRING = re.compile(r"""(['"])((?:\\.|(?!\1).)*)\1""", re.S)
_JS_PAIR = re.compile(
    r"""["']?\b(file|src|source|hls|dash|m3u8|mpd|manifest|stream|mp4|webm|audio|mp3|hls_?url|dash_?url|m3u8_?url|mpd_?url|video_?url|audio_?url|content_?url|playback_?url|source_?url|stream_?url|playlist_?url|master_?url|manifest_?url|media_?source|file_?url|mp4_?url|webm_?url|play_?url|image|poster|thumb|thumbnail|cover|duration|length|runtime|videotitle|mediatitle)(?:_?\d+)?\b["']?\s*:\s*("(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|-?[0-9]+(?:\.[0-9]+)?)""",
    re.I,
)
_KEY_SEP = re.compile(r"[^a-z0-9]+")
_MEDIA_KEY = re.compile(r"stream|video|media|playback|manifest|hls|dash|m3u8|mpd|source|file")
_THUMB_BONUS = re.compile(r"maxres|original|master|source|1080|1440|2160|large|cover|poster", re.I)
_URL_KEY_HINTS = {
    "file": None,
    "src": None,
    "source": None,
    "hls": "hls",
    "hlsurl": "hls",
    "m3u8": "hls",
    "m3u8url": "hls",
    "dash": "dash",
    "dashurl": "dash",
    "mpd": "dash",
    "mpdurl": "dash",
    "mp4": None,
    "mp4url": None,
    "webm": None,
    "webmurl": None,
    "audio": "audio",
    "audiourl": "audio",
    "mp3": "audio",
    "contenturl": None,
    "playbackurl": None,
    "videourl": None,
    "stream": None,
    "streamurl": None,
    "manifest": "hls",
    "manifesturl": "hls",
    "masterurl": "hls",
    "mediasource": None,
    "videosource": None,
    "embedurl": None,
}
_GUARDED_URL_KEYS = (
    "url",
    "sourceurl",
    "fileurl",
    "trackurl",
    "playlisturl",
    "downloadurl",
    "playurl",
    "playaddr",
)
_MEDIA_TYPES = frozenset(
    {
        "videoobject",
        "movie",
        "tvepisode",
        "tvseries",
        "tvseason",
        "clip",
        "audioobject",
        "podcastepisode",
        "mediaobject",
        "creativework",
        "musicvideoobject",
        "videogameclip",
    }
)
_MICRODATA_TYPES = (
    "videoobject",
    "movie",
    "clip",
    "audioobject",
    "mediaobject",
    "tvepisode",
    "podcastepisode",
)
_TITLE_KEYS = ("videotitle", "mediatitle", "title", "name")
_THUMB_KEYS = (
    "image",
    "poster",
    "thumb",
    "thumbnail",
    "thumbnailurl",
    "cover",
    "posterurl",
    "imageurl",
)
_DESCRIPTION_KEYS = ("description", "summary", "synopsis")
_UPLOADER_KEYS = ("author", "uploader", "channel", "creator", "artist")
_PUBLISHED_KEYS = ("uploaddate", "datepublished", "publishedat", "releasedate", "date")
_DURATION_KEYS = ("duration", "length", "runtime", "videoduration", "durationseconds")
_WIDTH_KEYS = ("width", "videowidth")
_HEIGHT_KEYS = ("height", "videoheight")
_SUBTITLE_KINDS = frozenset({"captions", "subtitles", "subtitle", "cc"})

_REST_NOUNS = ("videos", "video", "media", "stream", "embed", "player", "files", "file")
_JS_ASSEMBLY = re.compile(
    r"""((?:['"](?:\\.|[^'"\\])*['"]\s*\+\s*){1,8})"""
    r"""\(\s*(['"])((?:\\.|[^'"\\])*)\2\s*\)"""
    r"""((?:\.substring\(\s*\d+\s*\))+)"""
)
_JS_LITERAL = re.compile(r"""['"]((?:\\.|[^'"\\])*)['"]""")
_JS_SUBSTRING = re.compile(r"\.substring\(\s*(\d+)\s*\)")
_JS_API_PATH = re.compile(
    r"""['"](/(?:api|ajax|player|embed/api|stream/api|source/api)/[\w./-]*)['"]""", re.I
)
_JS_JSON_BODY = re.compile(r"JSON\.stringify\(\s*\{([^{}]{0,400})\}", re.I)
_JS_SELF_PAIR = re.compile(r"(\w+)\s*:\s*\1\b")
_JS_POST = re.compile(r"""method\s*:\s*['"]POST['"]""", re.I)
_APP_SHELL = re.compile(
    r"""<(?:div|main)[^>]+id=['"](?:root|app|__next|__nuxt)['"][^>]*>\s*</(?:div|main)>""", re.I
)
_MEDIA_PAGE_CUE = re.compile(
    r"\b(?:video|player|embed|stream|hls|dash|mp4|m3u8|mpd|watch|episode|movie|playback|jwplayer|videojs|plyr|hls\.js)\b",
    re.I,
)
_PAGE_CODE = re.compile(r"[\w-]{6,64}")
JS_SRC_CALL = re.compile(
    r"""(?:loadSource|setSrc|setMedia|setFile|loadMedia|src)\(\s*['"]((?:\\.|[^'"\\])*)['"]""",
    re.I,
)
_B64_LITERAL = re.compile(r"""['"]([A-Za-z0-9+/=_-]{24,512})['"]""")
_B64_ONLY = re.compile(r"^[A-Za-z0-9+/=_-]{24,512}$")
_JS_CONCAT = re.compile(r"""(?:['"](?:\\.|[^'"\\])*['"]\s*\+\s*){1,8}['"](?:\\.|[^'"\\])*['"]""")
_PCT_EXTS = "|".join(sorted(MEDIA_EXTS, key=lambda e: (-len(e), e)))
_PCT_MEDIA_URL = re.compile(
    rf"""https?%3A%2F%2F[^\s"'<>\\]+?\.(?:{_PCT_EXTS})(?:%3F[^\s"'<>\\]*)?""",
    re.I,
)
_STATE_ASSIGN_RE = re.compile(
    r"""(?:window\.(?:__INITIAL_STATE__|__PRELOADED_STATE__|__APP_STATE__|__CONFIG__|__PLAYER_CONFIG__|__DATA__)\s*=\s*|"""
    r"""jwplayer\([^)]*\)\.setup\s*\(\s*|"""
    r"""new\s+(?:Clappr\.Player|DPlayer|Artplayer)\s*\(\s*|"""
    r"""player\.source\s*=\s*)""",
    re.I,
)
_PACKER_RE = re.compile(r"eval\(function\(p,a,c,k,e,")
_JS_FROMCHARCODE = re.compile(r"fromCharCode\(([\d,\s]{4,4096})\)", re.I)
_JS_ARRAY_JOIN = re.compile(
    r"""\[\s*((?:(?:'(?:\\.|[^'\\])*'|"(?:\\.|[^"\\])*")(?:\s*,\s*)?){2,40})\]\s*\.\s*join\("""
)
_JS_REVERSED = re.compile(
    r"""(['"])((?:\\.|[^'"\\])*)\1\s*\.\s*split\(\s*['"]{2}\s*\)\s*\.\s*reverse\(\s*\)\s*\.\s*join\(\s*['"]{2}\s*\)"""
)


class _QuietDownloader:
    params: ClassVar[dict[str, Any]] = {}

    class Styles:
        EMPHASIS = None

    def report_warning(self, *args: Any, **kwargs: Any) -> None:
        pass

    def report_error(self, *args: Any, **kwargs: Any) -> None:
        pass

    def to_screen(self, *args: Any, **kwargs: Any) -> None:
        pass

    def trouble(self, *args: Any, **kwargs: Any) -> None:
        pass

    def write_debug(self, *args: Any, **kwargs: Any) -> None:
        pass

    def _format_err(self, name: Any, *args: Any, **kwargs: Any) -> str:
        return str(name)


_IE = InfoExtractor(_QuietDownloader())


# ---- HTTP & HTML parsing -----------------------------------------------------


def _decode_html(raw: bytes, content_type: str) -> str:
    charset = ""
    if match := _CHARSET_RE.search(content_type):
        charset = match.group(1)
    if not charset:
        head = raw[:4096].decode("ascii", "ignore")
        if match := re.search(r"<meta[^>]+charset=['\"]?([\w-]+)", head, re.I):
            charset = match.group(1)
    for encoding in (charset, "utf-8"):
        if not encoding:
            continue
        try:
            return raw.decode(encoding)
        except LookupError, UnicodeDecodeError:
            continue
    try:
        from charset_normalizer import from_bytes

        if best := from_bytes(raw).best():
            return str(best)
    except ImportError:
        pass
    return raw.decode("utf-8", "replace")


def _request_headers(opts: ExtractOptions, url: str, cookies: CookieJarStore) -> dict[str, str]:
    headers: dict[str, str] = {
        "User-Agent": opts.user_agent or DEFAULT_UA,
        "Accept-Language": DEFAULT_ACCEPT_LANG,
    }
    if opts.referer:
        headers["Referer"] = opts.referer
    seeds = replay_context_headers(
        headers,
        opts.contexts,
        url,
        collect_cookies=True,
        ua_from_ctx=not opts.user_agent,
    )
    host = host_of(url)
    cookie_parts: list[str] = []
    seen_names: set[str] = set()

    def add_cookie_header(raw: str | None) -> None:
        if not raw:
            return
        for part in raw.split(";"):
            name, sep, _ = part.strip().partition("=")
            if sep and name and name not in seen_names:
                seen_names.add(name)
                cookie_parts.append(part.strip())

    add_cookie_header(cookies.cookie_header(opts, url))
    for chost, cval in seeds:
        if host and host_matches(host, chost):
            add_cookie_header(cval)
    if cookie_parts:
        headers["Cookie"] = "; ".join(cookie_parts)
    return headers


def _fetch_with_error(
    opts: ExtractOptions,
    url: str,
    cookies: CookieJarStore,
    *,
    max_bytes: int,
    accept: Callable[[str], bool],
) -> tuple[tuple[str, str, bytes] | None, str | None]:
    headers = _request_headers(opts, url, cookies)
    try:
        raw, ct, final_url = fetch_public_response(
            url,
            headers,
            max_bytes=max_bytes,
            timeout=float(opts.timeout_secs or 15),
            verify=opts.check_certificate is not False,
            proxy=opts.proxy,
            accept=accept,
        )
    except Exception as exc:
        err = clean_text(str(exc))
        log.debug("page fetch failed", url=url, error=err)
        return None, err
    return (final_url, ct, raw), None


def _fetch(
    opts: ExtractOptions,
    url: str,
    cookies: CookieJarStore,
    *,
    max_bytes: int,
    accept: Callable[[str], bool],
) -> tuple[str, str, bytes] | None:
    fetched, _ = _fetch_with_error(opts, url, cookies, max_bytes=max_bytes, accept=accept)
    return fetched


def fetch_page_with_error(
    opts: ExtractOptions, url: str, cookies: CookieJarStore
) -> tuple[tuple[str, str] | None, str | None]:
    fetched, err = _fetch_with_error(
        opts,
        url,
        cookies,
        max_bytes=MAX_PAGE_BYTES,
        accept=lambda ct: "html" in ct or ct.startswith("text/"),
    )
    if fetched is None:
        return None, err
    final_url, ct, raw = fetched
    return (final_url, _decode_html(raw, ct)), None


def fetch_page(opts: ExtractOptions, url: str, cookies: CookieJarStore) -> tuple[str, str] | None:
    fetched, _ = fetch_page_with_error(opts, url, cookies)
    return fetched


def fetch_oembed(opts: ExtractOptions, url: str, cookies: CookieJarStore) -> dict[str, Any] | None:
    fetched = _fetch(
        opts,
        url,
        cookies,
        max_bytes=MAX_OEMBED_BYTES,
        accept=lambda ct: any(tok in ct for tok in ("json", "xml", "text/", "javascript")),
    )
    if fetched is None:
        return None
    _, ct, raw = fetched
    if "xml" in ct or raw.lstrip()[:1] == b"<":
        try:
            root = SafeET.fromstring(raw)
        except Exception:
            return None
        data: dict[str, Any] = {}
        for name in ("title", "author_name", "thumbnail_url", "provider_name", "type", "duration"):
            if (el := root.find(name)) is not None and el.text:
                data[name] = el.text.strip()
        return data or None
    try:
        data = orjson.loads(raw)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def fetch_api_json(
    opts: ExtractOptions,
    url: str,
    cookies: CookieJarStore,
    post: dict[str, Any] | None = None,
) -> Any:
    headers = _request_headers(opts, url, cookies)
    if post is not None:
        headers["Content-Type"] = "application/json"
    try:
        raw, _, _ = fetch_public_response(
            url,
            headers,
            max_bytes=MAX_API_BYTES,
            timeout=float(opts.timeout_secs or 15),
            verify=opts.check_certificate is not False,
            proxy=opts.proxy,
            json_body=post,
        )
    except Exception as exc:
        log.debug("api fetch failed", url=url, error=clean_text(str(exc)))
        return None
    try:
        return orjson.loads(raw)
    except ValueError:
        return None


def parse_html(text: str) -> Any:
    parser = lxml_html.HTMLParser(recover=True, no_network=True, huge_tree=False)
    return lxml_html.document_fromstring(text.encode("utf-8", "replace"), parser=parser)


# ---- JS decoding -------------------------------------------------------------


def js_unescape(value: str) -> str:
    out: list[str] = []
    idx = 0
    while idx < len(value):
        if value[idx] == "\\" and idx + 1 < len(value):
            nxt = value[idx + 1]
            if nxt in "\\'\"":
                out.append(nxt)
                idx += 2
            elif nxt in "nrtbf":
                out.append({"n": "\n", "r": "\r", "t": "\t", "b": "\b", "f": "\f"}[nxt])
                idx += 2
            elif nxt == "u" and idx + 5 < len(value):
                try:
                    out.append(chr(int(value[idx + 2 : idx + 6], 16)))
                    idx += 6
                except ValueError:
                    out.append(nxt)
                    idx += 2
            elif nxt == "x" and idx + 3 < len(value):
                try:
                    out.append(chr(int(value[idx + 2 : idx + 4], 16)))
                    idx += 4
                except ValueError:
                    out.append(nxt)
                    idx += 2
            else:
                out.append(nxt)
                idx += 2
        else:
            out.append(value[idx])
            idx += 1
    return "".join(out)


def _base_token(number: int, base: int) -> str:
    digits = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
    if not 2 <= base <= len(digits):
        return ""
    if number == 0:
        return "0"
    out: list[str] = []
    while number:
        number, rem = divmod(number, base)
        out.append(digits[rem])
    return "".join(reversed(out))


def unpack_packers(script: str) -> list[str]:
    """Unpack up to 4 Dean Edwards `eval(function(p,a,c,k,e,` blocks (single or double quotes)."""
    results: list[str] = []
    for start_m in _PACKER_RE.finditer(script):
        if len(results) >= 4:
            break
        start = start_m.start()
        quote_pos = -1
        quote_ch = ""
        for ch in ("'", '"'):
            pos = script.find(f"}}({ch}", start)
            if pos >= 0 and (quote_pos < 0 or pos < quote_pos):
                quote_pos, quote_ch = pos, ch
        if quote_pos < 0:
            continue
        payload_start = quote_pos + 3
        end = payload_start
        while end < len(script):
            if script[end] == "\\":
                end += 2
                continue
            if script[end] == quote_ch:
                break
            end += 1
        if end >= len(script):
            continue
        payload = js_unescape(script[payload_start:end])
        match = re.match(
            r"""\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*(['"])((?:\\.|(?!\3).)*)\3\.split\(\s*['"]\|['"]\s*\)""",
            script[end + 1 :],
        )
        if not match:
            continue
        base = int(match.group(1))
        count = min(int(match.group(2)), 10_000)
        words = js_unescape(match.group(4)).split("|")
        for idx in range(count - 1, -1, -1):
            if idx < len(words) and words[idx] and (tok := _base_token(idx, base)):
                payload = re.sub(rf"\b{re.escape(tok)}\b", lambda _m, w=words[idx]: w, payload)
        results.append(payload)
    return results


def unpack_packer(script: str) -> str | None:
    blocks = unpack_packers(script)
    return blocks[0] if blocks else None


def urlish(value: str) -> bool:
    return value.startswith(("http://", "https://", "//", "/"))


def js_assemblies(text: str) -> list[str]:
    found: list[str] = []
    if ".substring(" in text:
        for chain, _quote, junk, slices in _JS_ASSEMBLY.findall(text):
            prefix = "".join(js_unescape(lit) for lit in _JS_LITERAL.findall(chain))
            tail = js_unescape(junk)
            for step in _JS_SUBSTRING.findall(slices):
                tail = tail[int(step) :]
            assembled = prefix + tail
            if assembled.startswith(("http", "//")) and assembled not in found:
                found.append(assembled)
    if "+" in text and ("http" in text or "//" in text):
        for expr in _JS_CONCAT.findall(text):
            if len(found) >= _MAX_DECODED:
                break
            assembled = "".join(js_unescape(lit) for lit in _JS_LITERAL.findall(expr))
            if (
                assembled.startswith(("http://", "https://", "//"))
                and is_media_url(assembled)
                and assembled not in found
            ):
                found.append(assembled)
    return found


def _b64_text(raw: str) -> str | None:
    padded = raw + "=" * (-len(raw) % 4)
    for dec in (base64.urlsafe_b64decode, base64.b64decode):
        try:
            text = dec(padded).decode("utf-8")
        except ValueError, UnicodeDecodeError:
            continue
        if text.isprintable():
            return text
    return None


def decoded_strings(text: str) -> list[str]:
    found: list[str] = []

    def keep(val: str) -> None:
        val = val.strip()
        if len(val) >= 8 and len(found) < _MAX_DECODED and val not in found:
            found.append(val)

    for match in _B64_LITERAL.finditer(text):
        if len(found) >= _MAX_DECODED:
            break
        if dec := _b64_text(match.group(1)):
            if any(tok in dec for tok in ("http", "://", "/", "{", "[")):
                keep(dec)
            elif (
                _B64_ONLY.fullmatch(dec.strip())
                and (dec2 := _b64_text(dec.strip()))
                and any(tok in dec2 for tok in ("http", "://", "/", "{", "["))
            ):
                keep(dec2)
    if "%3a%2f%2f" in text.lower():
        for match in _PCT_MEDIA_URL.finditer(text):
            if len(found) >= _MAX_DECODED:
                break
            keep(unquote(match.group(0)))
    if "fromcharcode" in text.lower():
        for match in _JS_FROMCHARCODE.finditer(text):
            if len(found) >= _MAX_DECODED:
                break
            try:
                keep("".join(chr(int(t)) for t in match.group(1).split(",") if t.strip()))
            except ValueError, OverflowError:
                continue
    if "\\x" in text or "\\u" in text or "\\\\/" in text:
        for match in _JS_LITERAL.finditer(text):
            if len(found) >= _MAX_DECODED:
                break
            raw = match.group(1)
            if ("\\x" in raw or "\\u" in raw or "\\\\/" in raw) and len(raw) < 16384:
                keep(js_unescape(raw).replace("\\/", "/"))
    if ".join(" in text:
        for match in _JS_ARRAY_JOIN.finditer(text):
            if len(found) >= _MAX_DECODED:
                break
            keep("".join(js_unescape(lit) for lit in _JS_LITERAL.findall(match.group(1))))
    if ".reverse(" in text:
        for _quote, raw in _JS_REVERSED.findall(text):
            if len(found) >= _MAX_DECODED:
                break
            keep(js_unescape(raw)[::-1])
    return found


def decrypt_playback(data: Any) -> Any:
    if not isinstance(data, dict) or not isinstance(data.get("playback"), dict):
        return data
    playback = data["playback"]
    parts = playback.get("key_parts")
    if "GCM" not in str(playback.get("algorithm") or "").upper() or not isinstance(parts, list):
        return data
    try:
        decoded = [base64.urlsafe_b64decode(str(p) + "=" * (-len(str(p)) % 4)) for p in parts]
        ver = int(str(playback.get("version") or "").strip())
        key = decoded[ver - 1] + decoded[len(decoded) - ver]
        raw_payload = str(playback.get("payload") or "")
        payload = base64.urlsafe_b64decode(raw_payload + "=" * (-len(raw_payload) % 4))
        raw_iv = str(playback.get("iv") or "")
        iv = base64.urlsafe_b64decode(raw_iv + "=" * (-len(raw_iv) % 4))
        plain = aes_gcm_decrypt_and_verify(
            list(payload[:-16]), list(key), list(payload[-16:]), list(iv)
        )
        decrypted = orjson.loads(bytes(plain))
    except Exception as exc:
        log.debug("playback decrypt failed", error=clean_text(str(exc)))
        return data
    return {**data, "playback": decrypted} if isinstance(decrypted, dict) else data


def api_endpoints(page_url: str, text: str) -> list[tuple[str, dict[str, Any] | None]]:
    parts = urlsplit(page_url)
    code = parts.path.rstrip("/").rsplit("/", 1)[-1]
    if not _PAGE_CODE.fullmatch(code):
        return []
    origin = f"{parts.scheme}://{parts.netloc}"
    endpoints: list[tuple[str, dict[str, Any] | None]] = []
    body = _JS_JSON_BODY.search(text)
    param = _JS_SELF_PAIR.search(body.group(1)) if body else None
    post = _JS_POST.search(text)
    for path in list(dict.fromkeys(_JS_API_PATH.findall(text)))[:MAX_API_PATHS]:
        endpoints.append((f"{origin}{path}/{code}", None))
        if post:
            endpoints.append(
                (f"{origin}{path}", {param.group(1): code} if param else {"code": code})
            )
    if _APP_SHELL.search(text) and _MEDIA_PAGE_CUE.search(text):
        endpoints.extend((f"{origin}/api/{noun}/{code}", None) for noun in _REST_NOUNS)
    return endpoints


# ---- metadata extraction -----------------------------------------------------


def absolute_url(base: str, value: Any) -> str | None:
    raw = str(value or "").strip()
    if not raw or raw.startswith(("data:", "javascript:", "blob:")):
        return None
    try:
        resolved = urljoin(base, raw)
    except ValueError:
        return None
    return resolved if resolved.startswith(("http://", "https://")) else None


def generic_title(value: str, site: str = "", label: str = "") -> bool:
    norm = re.sub(r"[^a-z0-9]+", "", value.lower())
    if not norm or norm in _GENERIC_TITLES or _HEX_ID_RE.fullmatch(norm):
        return True
    return any(
        other and len(other) > 3 and norm == re.sub(r"[^a-z0-9]+", "", other.lower())
        for other in (site, label)
    )


def clean_title(value: Any, site: str = "") -> str:
    text = re.sub(r"\s+", " ", clean_text(str(value or ""))).strip()
    text = _CONTAINER_TAIL.sub("", text).strip()
    lowered = text.lower()
    for sep in _SITE_SEPARATORS:
        suffix = (sep + site).lower() if site else ""
        if suffix and lowered.endswith(suffix):
            text = text[: -len(suffix)].strip()
            break
    return text


def _plain(value: Any) -> str | None:
    text = as_text(value)
    if not text:
        return None
    return re.sub(r"\s+", " ", _TAG_RE.sub(" ", text)).strip()[:2000] or None


def _person(value: Any) -> str | None:
    if isinstance(value, str):
        text = as_text(value)
        return text if text and not text.startswith(("http://", "https://")) else None
    if isinstance(value, dict):
        return as_text(value.get("name"))
    if isinstance(value, list):
        return next((p for item in value if (p := _person(item))), None)
    return None


def _thumb_url(value: Any) -> str | None:
    if isinstance(value, str):
        return as_text(value)
    if isinstance(value, dict):
        return as_text(value.get("url") or value.get("contentUrl"))
    if isinstance(value, list):
        return next((u for item in value if (u := _thumb_url(item))), None)
    return None


def _image_candidate(url: str) -> bool:
    low = url.lower()
    return urlsplit(low).path.rpartition(".")[2] in _IMAGE_SET or any(
        tok in low for tok in ("poster", "thumbnail", "thumb", "/cover", "image")
    )


def _walk(value: Any, depth: int = 0, budget: list[int] | None = None) -> Any:
    """Iterative depth-bounded traversal over dicts/lists (avoids recursive generator overhead)."""
    rem = MAX_JSON_NODES if budget is None else budget[0]
    stack: list[tuple[Any, int]] = [(value, depth)]
    while stack and rem > 0:
        cur, cur_depth = stack.pop()
        if cur_depth > MAX_JSON_DEPTH:
            continue
        rem -= 1
        if isinstance(cur, dict):
            yield cur
            nxt = cur_depth + 1
            if nxt <= MAX_JSON_DEPTH:
                stack.extend((v, nxt) for v in cur.values() if isinstance(v, (dict, list)))
        elif isinstance(cur, list):
            nxt = cur_depth + 1
            if nxt <= MAX_JSON_DEPTH:
                stack.extend((item, nxt) for item in cur if isinstance(item, (dict, list)))
    if budget is not None:
        budget[0] = rem


def _variadic(value: Any) -> list[Any]:
    return [] if value is None else (value if isinstance(value, list) else [value])


def _loads_lenient(text: str) -> Any:
    try:
        return orjson.loads(text)
    except TypeError, ValueError:
        pass
    try:
        return orjson.loads(js_to_json(text))
    except Exception:
        return None


def _unwrap_astro(value: Any) -> Any:
    if isinstance(value, list):
        if len(value) == 2 and value[0] in (0, 1, 2):
            kind, payload = value
            if kind == 1 and isinstance(payload, list):
                return [_unwrap_astro(item) for item in payload]
            if isinstance(payload, dict):
                return {k: _unwrap_astro(v) for k, v in payload.items()}
            return payload
        return [_unwrap_astro(item) for item in value]
    if isinstance(value, dict):
        return {k: _unwrap_astro(v) for k, v in value.items()}
    return value


def _extract_object_after(text: str, start: int, max_len: int = MAX_SCRIPT_BYTES) -> str | None:
    """Return balanced `{...}` or `[...]` slice starting at or right after `start`."""
    idx = start
    limit = min(len(text), start + max_len)
    while idx < limit and text[idx].isspace():
        idx += 1
    if idx >= limit or text[idx] not in "{[":
        return None
    opener = text[idx]
    closer = "}" if opener == "{" else "]"
    depth = 0
    in_str = ""
    while idx < limit:
        ch = text[idx]
        if in_str:
            if ch == "\\":
                idx += 2
                continue
            if ch == in_str:
                in_str = ""
        elif ch in ("'", '"', "`"):
            in_str = ch
        elif ch == opener:
            depth += 1
        elif ch == closer:
            depth -= 1
            if depth == 0:
                return text[start : idx + 1].lstrip()
        idx += 1
    return None


def _embedded_blocks(
    doc: Any, text: str, scripts: list[tuple[Any, str]] | None = None
) -> list[Any]:
    blocks: list[Any] = []
    budget = MAX_SCRIPT_BYTES * 4
    source = (
        scripts if scripts is not None else [(el, el.text or "") for el in doc.xpath("//script")]
    )
    for el, body in source:
        if len(blocks) >= MAX_BLOCKS or budget <= 0:
            break
        if not body or len(body) > MAX_SCRIPT_BYTES:
            continue
        kind = str(el.get("type") or "").lower()
        sid = str(el.get("id") or "")
        is_json_tag = (
            "json" in kind
            or sid in ("__NEXT_DATA__", "__NUXT_DATA__")
            or body.lstrip()[:1] in ("{", "[")
        )
        if is_json_tag:
            budget -= len(body)
            if (data := _loads_lenient(body)) is not None:
                blocks.append(data)
            continue
        candidates = [body, *unpack_packers(body)]
        for chunk in candidates:
            for m in _STATE_ASSIGN_RE.finditer(chunk):
                if len(blocks) >= MAX_BLOCKS or budget <= 0:
                    break
                if (raw_obj := _extract_object_after(chunk, m.end())) is not None:
                    budget -= len(raw_obj)
                    if (data := _loads_lenient(raw_obj)) is not None:
                        blocks.append(data)
    for el in doc.xpath("//astro-island[@props]"):
        if len(blocks) >= MAX_BLOCKS:
            break
        raw = el.get("props") or ""
        if raw and len(raw) <= MAX_SCRIPT_BYTES and (data := _loads_lenient(raw)) is not None:
            blocks.append(_unwrap_astro(data))
    for marker, attr in (
        ("__NEXT_DATA__", "_search_nextjs_data"),
        ("self.__next_f", "_search_nextjs_v13_data"),
        ("__NUXT__", "_search_nuxt_data"),
        ("__NUXT_DATA__", "_search_nuxt_json"),
    ):
        if marker in text:
            try:
                if val := getattr(_IE, attr)(text, "page", fatal=False):
                    blocks.append(val)
            except Exception:
                log.debug("embedded state parse failed", marker=marker, exc_info=True)
    return blocks


_RELEVANT_KEY_SET = frozenset(
    {
        *_URL_KEY_HINTS,
        *_GUARDED_URL_KEYS,
        "sources",
        "levels",
        "tracks",
    }
)


def json_facts(blocks: list[Any]) -> dict[str, Any]:
    facts: dict[str, Any] = {
        "media": [],
        "title": None,
        "thumbnail": None,
        "duration": None,
        "description": None,
        "uploader": None,
        "published": None,
        "width": None,
        "height": None,
        "subtitles": [],
    }
    relevant = _RELEVANT_KEY_SET
    url_hints = _URL_KEY_HINTS
    guarded = _GUARDED_URL_KEYS
    for block in blocks:
        for obj in _walk(block):
            if not obj:
                continue
            keys: dict[str, Any] = {}
            has_candidate = obj is block
            for k, v in obj.items():
                if not isinstance(k, str):
                    k = str(k)
                low = k.lower()
                if low in keys:
                    norm = low
                else:
                    keys[low] = v
                    if low.isascii() and low.isalnum():
                        norm = low
                    else:
                        norm = _KEY_SEP.sub("", low)
                        if norm != low and norm not in keys:
                            keys[norm] = v
                if not has_candidate and (
                    norm in relevant
                    or (isinstance(v, str) and _MEDIA_KEY.search(norm) and is_media_url(v))
                ):
                    has_candidate = True
            if not has_candidate:
                continue
            urls: list[tuple[str, str | None]] = [
                (keys[k], hint)
                for k, hint in url_hints.items()
                if isinstance(keys.get(k), str) and keys[k].strip()
            ]
            urls.extend(
                (keys[gkey], None)
                for gkey in guarded
                if isinstance(keys.get(gkey), str) and is_media_url(keys[gkey])
            )
            urls.extend(
                (v, None)
                for k, v in keys.items()
                if isinstance(v, str) and _MEDIA_KEY.search(k) and is_media_url(v)
            )
            has_sources = isinstance(keys.get("sources"), list) or isinstance(
                keys.get("levels"), list
            )
            has_tracks = isinstance(keys.get("tracks"), list)
            label = (
                (as_text(keys.get("name")) or as_text(keys.get("label")) or "")
                if "quality" in keys
                else ""
            )
            if not urls and not has_sources and not has_tracks and obj is not block:
                continue
            for url, hint in urls:
                entry: dict[str, Any] = {"url": url, "hint": hint}
                if label:
                    entry["label"] = label
                facts["media"].append(entry)
            for key in _TITLE_KEYS:
                if title := as_text(keys.get(key)):
                    if generic_title(title):
                        continue
                    if key != "name" or has_sources:
                        facts["title"] = facts["title"] or title
                    break
            for key in _THUMB_KEYS:
                if (thumb := _thumb_url(keys.get(key))) and _image_candidate(thumb):
                    facts["thumbnail"] = facts["thumbnail"] or thumb
                    break
            for key in _DESCRIPTION_KEYS:
                if val := as_text(keys.get(key)):
                    facts["description"] = facts["description"] or val[:2000]
                    break
            for key in _UPLOADER_KEYS:
                if val := _person(keys.get(key)):
                    facts["uploader"] = facts["uploader"] or val[:200]
                    break
            for key in _PUBLISHED_KEYS:
                if val := as_timestamp(keys.get(key)):
                    facts["published"] = facts["published"] or val
                    break
            for key in _DURATION_KEYS:
                if val := as_duration(keys.get(key)):
                    facts["duration"] = facts["duration"] or val
                    break
            for key in _WIDTH_KEYS:
                if val := as_int(keys.get(key)):
                    facts["width"] = facts["width"] or val
                    break
            for key in _HEIGHT_KEYS:
                if val := as_int(keys.get(key)):
                    facts["height"] = facts["height"] or val
                    break
            for track in _variadic(keys.get("tracks")):
                if not isinstance(track, dict):
                    continue
                kind = str(track.get("kind") or "").lower()
                url = as_text(track.get("file") or track.get("src"))
                if url and (kind in _SUBTITLE_KINDS or re.search(r"\.(?:vtt|srt)$", url, re.I)):
                    sub: dict[str, Any] = {"url": url}
                    if lang := as_text(track.get("srclang") or track.get("language")):
                        sub["lang"] = lang
                    if name := as_text(track.get("label")):
                        sub["name"] = name
                    facts["subtitles"].append(sub)
    seen: set[str] = set()
    unique: list[dict[str, Any]] = []
    for entry in facts["media"]:
        url = str(entry.get("url") or "")
        if url and url not in seen:
            seen.add(url)
            unique.append(entry)
    facts["media"] = unique
    return facts


def _script_pairs(doc: Any, scripts: list[tuple[Any, str]] | None = None) -> dict[str, Any]:
    facts: dict[str, Any] = {"media": [], "thumbnail": None, "duration": None, "title": None}
    budget = MAX_PAIR_BYTES
    source = (
        scripts if scripts is not None else [(el, el.text or "") for el in doc.xpath("//script")]
    )
    for el, body in source:
        if budget <= 0:
            break
        if el.get("src"):
            continue
        if not body or len(body) > MAX_SCRIPT_BYTES:
            continue
        budget -= len(body)
        if ":" not in body:
            continue
        texts = [body, *unpack_packers(body)]
        for text in texts:
            found_media = False
            found_thumb = False
            found_dur: float | None = None
            found_title: str | None = None
            for match in _JS_PAIR.finditer(text.replace("\\/", "/")):
                key = match.group(1).lower()
                raw = match.group(2)
                value = js_unescape(raw[1:-1]) if raw[:1] in ("'", '"') else raw
                if key in _URL_KEY_HINTS:
                    hint = _URL_KEY_HINTS[key]
                    facts["media"].append({"url": value, "hint": hint})
                    found_media = found_media or plausible_media(value, hint)
                elif key in ("image", "poster", "thumb", "thumbnail", "cover"):
                    if _image_candidate(value):
                        facts["thumbnail"] = facts["thumbnail"] or value
                        found_thumb = True
                elif key in ("duration", "length", "runtime"):
                    found_dur = found_dur or as_duration(value)
                elif key in ("videotitle", "mediatitle"):
                    found_title = found_title or as_text(value)
            if found_media or found_thumb:
                facts["duration"] = facts["duration"] or found_dur
                facts["title"] = facts["title"] or found_title
    return facts


def _concat_strings(tail: str) -> str:
    parts: list[str] = []
    pos = 0
    while (match := _JS_STRING.search(tail, pos)) is not None:
        if tail[pos : match.start()].strip() not in ("", "+"):
            break
        parts.append(js_unescape(match.group(2)))
        pos = match.end()
    return "".join(parts)


def _script_title(doc: Any, scripts: list[tuple[Any, str]] | None = None) -> str:
    source = (
        scripts if scripts is not None else [(el, el.text or "") for el in doc.xpath("//script")]
    )
    for _el, text in source:
        if "document.title" not in text:
            continue
        if (m := _DOC_TITLE_DECODE.search(text)) and (t := js_unescape(m.group(2)).strip()):
            return t
        for m in _DOC_TITLE.finditer(text):
            if t := _concat_strings(text[m.end() : m.end() + 1000]).strip():
                return t
    return ""


def _attr_number(doc: Any, expr: str, attr: str) -> int | None:
    return next((v for el in doc.xpath(expr) if (v := as_int(el.get(attr)))), None)


def _attr_text(doc: Any, expr: str) -> str:
    return next((t for el in doc.xpath(expr) if (t := as_text(" ".join(el.itertext())))), "")


def _microdata(doc: Any) -> dict[str, Any]:
    out: dict[str, Any] = {
        "title": None,
        "thumbnail": None,
        "duration": None,
        "description": None,
        "uploader": None,
        "published": None,
        "width": None,
        "height": None,
        "media": [],
    }
    for scope in doc.xpath("//*[@itemtype]"):
        kind = str(scope.get("itemtype") or "").lower()
        if not any(tok in kind for tok in _MICRODATA_TYPES):
            continue
        props: dict[str, str] = {}
        for el in scope.xpath(".//*[@itemprop]"):
            name = str(el.get("itemprop") or "").strip().lower()
            val = (
                el.get("content")
                or el.get("href")
                or el.get("src")
                or as_text(" ".join(el.itertext()))
            )
            if name and val:
                props.setdefault(name, val)
        out["title"] = out["title"] or props.get("name")
        out["thumbnail"] = out["thumbnail"] or props.get("thumbnailurl") or props.get("image")
        out["duration"] = out["duration"] or as_duration(props.get("duration"))
        out["description"] = out["description"] or props.get("description")
        if out["uploader"] is None:
            for author in scope.xpath(".//*[@itemprop='author']"):
                if name := as_text(" ".join(author.itertext())):
                    out["uploader"] = name
                    break
        out["published"] = out["published"] or as_timestamp(
            props.get("uploaddate") or props.get("datepublished")
        )
        out["width"] = out["width"] or as_int(props.get("width"))
        out["height"] = out["height"] or as_int(props.get("height"))
        for key in ("contenturl", "embedurl"):
            if url := props.get(key):
                out["media"].append({"url": url, "hint": None})
    return out


def _ld_media(blocks: list[Any]) -> dict[str, Any]:
    best: dict[str, Any] | None = None
    best_score = -1
    urls: list[dict[str, Any]] = []
    subtitles: list[dict[str, Any]] = []
    for block in blocks:
        for obj in _walk(block):
            types = {str(item).lower() for item in _variadic(obj.get("@type"))}
            if not types & _MEDIA_TYPES:
                continue
            score = (
                int(bool(obj.get("contentUrl") or obj.get("embedUrl")))
                + int(bool(obj.get("name")))
                + int(bool(obj.get("thumbnailUrl")))
                + int(bool(obj.get("duration")))
            )
            if score > best_score:
                best, best_score = obj, score
            for key in ("contentUrl", "embedUrl"):
                urls.extend(
                    {"url": url, "hint": None}
                    for val in _variadic(obj.get(key))
                    if (url := as_text(val))
                )
            for key in ("caption", "subtitle", "transcript"):
                for val in _variadic(obj.get(key)):
                    url = as_text(val)
                    if url and re.search(r"\.(?:vtt|srt|ass|ssa|ttml)(?:$|\?)", url, re.I):
                        subtitles.append({"url": url})
    return {"object": best or {}, "urls": urls, "subtitles": subtitles}


def analyze_page(
    doc: Any,
    text: str,
    base: str,
    *,
    title_hint: str | None = None,
    thumbnail_hint: str | None = None,
    scripts: list[tuple[Any, str]] | None = None,
) -> dict[str, Any]:
    entries: list[tuple[str, str]] = []
    meta: dict[str, str] = {}
    for el in doc.xpath("//meta"):
        name = str(el.get("property") or el.get("name") or el.get("itemprop") or "").strip().lower()
        content = str(el.get("content") or "").strip()
        if name and content:
            entries.append((name, content))
            meta.setdefault(name, content)
    site = meta.get("og:site_name") or ""
    host = (urlsplit(base).hostname or "").lower()
    label = host.split(".")[0] if host else ""
    script_list = (
        scripts if scripts is not None else [(el, el.text or "") for el in doc.xpath("//script")]
    )
    blocks = _embedded_blocks(doc, text, script_list)
    ld: dict[str, Any] = {}
    if "ld+json" in text:
        try:
            raw_ld = _IE._search_json_ld(text, "page", fatal=False)
            ld = raw_ld if isinstance(raw_ld, dict) else {}
        except Exception:
            ld = {}
    typed = _ld_media(blocks)
    state = json_facts(blocks)
    pairs = _script_pairs(doc, script_list)
    micro = _microdata(doc)
    media_obj = typed["object"] if isinstance(typed["object"], dict) else {}

    title, title_source = "", "none"
    for val, src in (
        (meta.get("og:title"), "meta"),
        (meta.get("twitter:title"), "meta"),
        (media_obj.get("name"), "json_ld"),
        (ld.get("title"), "json_ld"),
        (micro.get("title"), "microdata"),
        (state.get("title"), "config"),
        (pairs.get("title"), "config"),
        (_script_title(doc, script_list), "script"),
        (doc.findtext(".//title"), "document_title"),
        (_attr_text(doc, "//h1"), "h1"),
        (title_hint, "hint"),
    ):
        cleaned = clean_title(val, site)
        if cleaned and not generic_title(cleaned, site, label):
            title, title_source = cleaned, src
            break

    thumb_cands: list[dict[str, Any]] = []
    cur: dict[str, Any] | None = None
    for name, content in entries:
        if name in ("og:image", "og:image:url", "og:image:secure_url"):
            cur = {"url": content, "width": None, "height": None}
            thumb_cands.append(cur)
        elif name == "og:image:width" and cur is not None:
            cur["width"] = as_int(content)
        elif name == "og:image:height" and cur is not None:
            cur["height"] = as_int(content)
        elif name in ("twitter:image", "twitter:image:src", "thumbnail"):
            thumb_cands.append({"url": content, "width": None, "height": None})
    thumb_cands.extend(
        {"url": href, "width": None, "height": None}
        for el in doc.xpath("//link[@rel='image_src' or @rel='apple-touch-icon']")
        if (href := el.get("href"))
    )
    thumb_cands.extend(
        {"url": val, "width": None, "height": None}
        for el in doc.xpath("//*[@itemprop='thumbnailUrl' or @itemprop='image']")
        if (val := next((el.get(a) for a in ("content", "href", "src") if el.get(a)), None))
    )
    thumb_cands.extend(
        {"url": poster, "width": None, "height": None}
        for el in doc.iter("video")
        if (poster := el.get("poster") or el.get("data-poster"))
    )
    for el in doc.xpath("//img[@src or @data-src]"):
        ctx = ""
        node = el
        for _ in range(3):
            if node is None:
                break
            ctx += f" {node.get('class') or ''} {node.get('id') or ''}"
            node = node.getparent()
        if _PLAYER_CONTEXT.search(ctx):
            thumb_cands.append(
                {"url": el.get("src") or el.get("data-src"), "width": None, "height": None}
            )
    for val in (
        media_obj.get("thumbnailUrl"),
        ld.get("thumbnails"),
        micro.get("thumbnail"),
        state.get("thumbnail"),
        pairs.get("thumbnail"),
    ):
        thumb_cands.extend(
            {"url": url, "width": None, "height": None}
            for item in _variadic(val)
            if (url := (_thumb_url(item) if not isinstance(item, str) else item))
        )

    thumbnail: str | None = None
    best_key: tuple[Any, ...] | None = None
    for order, cand in enumerate(thumb_cands):
        url = absolute_url(base, cand.get("url"))
        if not url or site_asset(url):
            continue
        area = (cand.get("width") or 0) * (cand.get("height") or 0)
        key = (bool(area), area, int(bool(_THUMB_BONUS.search(url))), -order)
        if best_key is None or key > best_key:
            thumbnail, best_key = url, key
    if thumbnail is None and thumbnail_hint:
        hinted = absolute_url(base, thumbnail_hint)
        if hinted and not site_asset(hinted):
            thumbnail = hinted

    media: list[dict[str, Any]] = []
    seen: set[str] = set()
    for entry in (*typed["urls"], *micro["media"], *state["media"], *pairs["media"]):
        url = str(entry.get("url") or "")
        if url and url not in seen:
            seen.add(url)
            media.append(entry)

    oembed = next(
        (
            absolute_url(base, el.get("href"))
            for el in doc.xpath("//link[@rel='alternate'][@href]")
            if "oembed" in str(el.get("type") or "").lower()
        ),
        None,
    )
    description = (
        _plain(meta.get("og:description"))
        or _plain(meta.get("twitter:description"))
        or _plain(media_obj.get("description"))
        or _plain(ld.get("description"))
        or _plain(micro.get("description"))
        or state.get("description")
        or _plain(meta.get("description"))
    )
    uploader = (
        _person(media_obj.get("author"))
        or _person(media_obj.get("publisher"))
        or as_text(ld.get("uploader"))
        or as_text(micro.get("uploader"))
        or state.get("uploader")
        or as_text(meta.get("author"))
    )
    return {
        "title": title,
        "title_source": title_source,
        "thumbnail": thumbnail,
        "durationSecs": (
            as_duration(media_obj.get("duration"))
            or as_duration(ld.get("duration"))
            or as_duration(meta.get("video:duration"))
            or as_duration(meta.get("og:video:duration"))
            or as_duration(meta.get("duration"))
            or micro.get("duration")
            or state.get("duration")
            or pairs.get("duration")
        ),
        "description": description[:2000] if description else None,
        "uploader": uploader[:200] if uploader else None,
        "publishedAt": (
            as_timestamp(media_obj.get("uploadDate"))
            or as_timestamp(media_obj.get("datePublished"))
            or as_timestamp(ld.get("timestamp"))
            or micro.get("published")
            or state.get("published")
            or as_timestamp(meta.get("article:published_time"))
        ),
        "width": (
            as_int(meta.get("og:video:width"))
            or as_int(media_obj.get("width"))
            or micro.get("width")
            or state.get("width")
            or _attr_number(doc, "//video[@width]", "width")
        ),
        "height": (
            as_int(meta.get("og:video:height"))
            or as_int(media_obj.get("height"))
            or micro.get("height")
            or state.get("height")
            or _attr_number(doc, "//video[@height]", "height")
        ),
        "media": media,
        "subtitles": typed["subtitles"] + state["subtitles"],
        "oembed": oembed,
        "meta": meta,
    }
