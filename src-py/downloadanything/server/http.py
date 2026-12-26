"""HTTP side channels: `/health` and HMAC-authenticated `/thumb` proxy."""

from __future__ import annotations

import asyncio
import hmac
from urllib.parse import urlsplit

import msgspec
from cachebox import TTLCache
from litestar import Request, Response, get
from litestar.di import NamedDependency

from ..net import fetch_thumbnail
from ..schema.taxonomy import MAX_THUMB_URL_CHARS
from .runtime import AppRuntime, thumb_token


def _is_http_url(url: str) -> bool:
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    return parsed.scheme in ("http", "https") and bool(parsed.hostname)


class ThumbProxy:
    """Instance-owned bounded cover-art cache with single-flight coalescing."""

    def __init__(self) -> None:
        self._cache: TTLCache[tuple[str, str], tuple[bytes, str]] = TTLCache(128, 3600)
        self._neg: TTLCache[tuple[str, str], None] = TTLCache(256, 60)
        self._inflight: dict[tuple[str, str], asyncio.Task[tuple[bytes, str]]] = {}

    async def fetch(self, url: str, referer: str, *, verify: bool) -> tuple[bytes, str] | None:
        key = (url, referer)
        if (hit := self._cache.get(key)) is not None:
            return hit
        if key in self._neg:
            return None
        task = self._inflight.get(key)
        if task is None:
            task = asyncio.create_task(
                asyncio.to_thread(fetch_thumbnail, url, referer, verify=verify)
            )
            self._inflight[key] = task
            task.add_done_callback(lambda _t, k=key: self._inflight.pop(k, None))
        try:
            hit = await asyncio.shield(task)
        except Exception:
            self._neg.insert(key, None)
            return None
        self._cache.insert(key, hit)
        return hit


@get("/health", include_in_schema=False)
async def health(runtime: NamedDependency[AppRuntime]) -> Response[bytes]:
    return Response(
        msgspec.json.encode(runtime.health_payload()),
        media_type="application/json",
    )


@get("/thumb", include_in_schema=False)
async def thumbnail_proxy(
    runtime: NamedDependency[AppRuntime], request: Request
) -> Response[bytes | str]:
    token = request.query_params.get("token") or ""
    expected = thumb_token(runtime.settings().api_token)
    if not hmac.compare_digest(token.encode(), expected.encode()):
        return Response("forbidden", status_code=403, media_type="text/plain")
    url = request.query_params.get("u") or ""
    referer = request.query_params.get("r") or ""
    if (
        len(url) > MAX_THUMB_URL_CHARS
        or len(referer) > MAX_THUMB_URL_CHARS
        or not _is_http_url(url)
    ):
        return Response("bad url", status_code=400, media_type="text/plain")
    hit = await request.app.state.thumbs.fetch(
        url, referer, verify=runtime.settings().check_certificate
    )
    if hit is None:
        return Response("thumbnail unavailable", status_code=502, media_type="text/plain")
    body, content_type = hit
    return Response(
        body,
        media_type=content_type,
        headers={"cache-control": "private, max-age=86400"},
    )
