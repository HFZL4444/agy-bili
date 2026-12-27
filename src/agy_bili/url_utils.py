"""Bilibili URL, b23.tv short-link, BV/av ID, and timestamp parsing helpers."""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import parse_qs, urlparse

import httpx

from agy_bili.auth import DEFAULT_HEADERS

_URL_IN_TEXT_RE = re.compile(r"https?://[^\s<>\"'\]）)】]+")
_BV_RE = re.compile(r"(BV[0-9A-Za-z]{10})")
_AV_RE = re.compile(r"(?i)\bav(\d+)\b")


@dataclass(slots=True)
class VideoTarget:
    bvid: str | None = None
    aid: int | None = None
    page: int = 1
    start_time: float | None = None
    resolved_url: str = ""


def extract_url_from_text(raw: str) -> str:
    """Extract a Bilibili URL from raw text (e.g. mobile share copy) or return stripped input."""
    text = raw.strip()
    m = _URL_IN_TEXT_RE.search(text)
    return m.group(0) if m else text


def parse_timestamp(value: str | int | float) -> float:
    """Parse seconds or `MM:SS` / `HH:MM:SS` string into float seconds."""
    if isinstance(value, (int, float)):
        return max(0.0, float(value))
    s = value.strip()
    if not s:
        return 0.0
    if s.endswith("s") and s[:-1].replace(".", "", 1).isdigit():
        return max(0.0, float(s[:-1]))
    parts = s.split(":")
    if len(parts) == 1:
        return max(0.0, float(parts[0]))
    if len(parts) == 2:
        return max(0.0, int(parts[0]) * 60 + float(parts[1]))
    if len(parts) == 3:
        return max(0.0, int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2]))
    raise ValueError(f"Unsupported timestamp format: {value!r}")


def format_timestamp(seconds: float) -> str:
    """Format seconds as `MM:SS` or `H:MM:SS`."""
    total = max(0, int(round(seconds)))
    hrs, rem = divmod(total, 3600)
    mins, secs = divmod(rem, 60)
    if hrs > 0:
        return f"{hrs}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"


def parse_video_id_sync(url_or_id: str, *, page_override: int | None = None) -> VideoTarget:
    """Parse a direct BV/av ID or full bilibili.com URL without network calls."""
    extracted = extract_url_from_text(url_or_id)
    page = 1
    start_time: float | None = None

    if extracted.startswith(("http://", "https://")):
        parsed = urlparse(extracted)
        qs = parse_qs(parsed.query)
        if "p" in qs and qs["p"] and qs["p"][0].isdigit():
            page = max(1, int(qs["p"][0]))
        if "t" in qs and qs["t"]:
            try:
                start_time = parse_timestamp(qs["t"][0])
            except ValueError:
                start_time = None

    if page_override is not None and page_override >= 1:
        page = page_override

    bv_match = _BV_RE.search(extracted)
    if bv_match:
        return VideoTarget(
            bvid=bv_match.group(1),
            page=page,
            start_time=start_time,
            resolved_url=extracted,
        )

    av_match = _AV_RE.search(extracted)
    if av_match:
        return VideoTarget(
            aid=int(av_match.group(1)),
            page=page,
            start_time=start_time,
            resolved_url=extracted,
        )

    return VideoTarget(page=page, start_time=start_time, resolved_url=extracted)


async def resolve_video_target(
    url_or_id: str,
    *,
    page_override: int | None = None,
    client: httpx.AsyncClient | None = None,
) -> VideoTarget:
    """Resolve `b23.tv` short links, share copy, full URLs, or bare BV/av IDs."""
    extracted = extract_url_from_text(url_or_id)
    target = parse_video_id_sync(extracted, page_override=page_override)
    if target.bvid or target.aid:
        return target

    if extracted.startswith(("http://", "https://")):
        own_client = client is None
        http = (
            httpx.AsyncClient(headers=DEFAULT_HEADERS, follow_redirects=True, timeout=15.0)
            if own_client
            else client
        )
        try:
            resp = await http.get(extracted)
            final_url = str(resp.url)
        finally:
            if own_client:
                await http.aclose()

        resolved = parse_video_id_sync(final_url, page_override=page_override)
        if resolved.bvid or resolved.aid:
            return resolved

    raise ValueError(
        f"Could not extract a Bilibili BV or av video ID from: {url_or_id!r}"
    )
