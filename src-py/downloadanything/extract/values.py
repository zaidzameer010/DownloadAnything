"""Untrusted HTML/JSON value coercion helpers."""

from __future__ import annotations

import re
from typing import Any

from yt_dlp.utils import parse_duration, unified_timestamp

MAX_MEDIA_DURATION = 7 * 86_400


def as_text(value: Any) -> str | None:
    if isinstance(value, str):
        text = re.sub(r"\s+", " ", value).strip()
        return text or None
    return None


def as_int(value: Any, low: int = 1, high: int = 100_000) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        num = int(float(str(value).strip()))
    except TypeError, ValueError:
        return None
    return num if low <= num <= high else None


def as_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        num = float(str(value).strip())
    except TypeError, ValueError:
        return None
    return num if num > 0 else None


def as_duration(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        num = float(value)
    else:
        try:
            num = float(parse_duration(str(value).strip()))
        except Exception:
            return None
    return num if 0 < num < MAX_MEDIA_DURATION else None


def as_timestamp(value: Any) -> int | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        num = float(value)
        return int(num) if 1_000_000_000 <= num <= 4_000_000_000 else None
    text = str(value or "").strip()
    if not text:
        return None
    if re.fullmatch(r"\d{9,12}", text):
        return int(text)
    stamp = unified_timestamp(text)
    return int(stamp) if stamp and stamp > 0 else None
