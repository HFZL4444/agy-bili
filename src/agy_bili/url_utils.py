"""Bilibili URL, b23.tv short-link, BV/av, Opus/dynamic, article, series, and timestamp helpers."""

from __future__ import annotations

import html
import re
from dataclasses import dataclass
from typing import Literal
from urllib.parse import parse_qs, urljoin, urlparse

import httpx

from agy_bili.auth import make_httpx_client

_URL_IN_TEXT_RE = re.compile(r"https?://[^\s<>\"'\]）)】]+")
_BV_RE = re.compile(r"(BV[0-9A-Za-z]{10})")
_AV_RE = re.compile(r"(?i)\bav(\d+)\b")
_SPACE_MID_RE = re.compile(r"space\.bilibili\.com/(\d+)")
_HTML_TAG_RE = re.compile(r"<[^>]+>")

_OPUS_URL_RE = re.compile(
    r"(?:(?:www|m)\.bilibili\.com/opus/|t\.bilibili\.com/|m\.bilibili\.com/dynamic/)(\d+)"
)
_OPUS_PREFIX_RE = re.compile(r"^(?:opus|dyn|dynamic)[:/](\d+)$", re.IGNORECASE)
_ARTICLE_URL_RE = re.compile(
    r"bilibili\.com/read/(?:cv|mobile/)(\d+)", re.IGNORECASE
)
_ARTICLE_ID_RE = re.compile(r"(?i)\bcv(\d+)\b")
_SPACE_LISTS_RE = re.compile(r"space\.bilibili\.com/(\d+)/lists/(\d+)")
_SPACE_CHANNEL_RE = re.compile(
    r"space\.bilibili\.com/(\d+)/channel/(collectiondetail|seriesdetail)"
)
_BANGUMI_URL_RE = re.compile(r"bilibili\.com/bangumi/play/(ep|ss)(\d+)", re.IGNORECASE)
_SPACE_HOME_RE = re.compile(
    r"space\.bilibili\.com/(\d+)(?:/(?:video|dynamic|article)?)?(?:[?#].*)?$"
)


def strip_html_tags(text: str) -> str:
    """Remove HTML highlight tags (e.g. `<em class='keyword'>`) and unescape entities."""
    return html.unescape(_HTML_TAG_RE.sub("", text or "")).strip()


def parse_mid(raw: str | int) -> int:
    """Parse a Bilibili user UID from a bare integer or `space.bilibili.com/<mid>` URL."""
    if isinstance(raw, int):
        return raw
    s = str(raw).strip()
    if s.isdigit():
        return int(s)
    m = _SPACE_MID_RE.search(s)
    if m:
        return int(m.group(1))
    raise ValueError(f"Could not extract Bilibili user mid from: {raw!r}")


def parse_media_id(raw: str | int) -> int:
    """Parse a Bilibili favorite folder media_id from a bare integer or `favlist?fid=...` URL."""
    if isinstance(raw, int):
        return raw
    s = str(raw).strip()
    if s.isdigit():
        return int(s)
    if s.startswith(("http://", "https://")):
        qs = parse_qs(urlparse(s).query)
        for key in ("fid", "media_id"):
            if key in qs and qs[key] and qs[key][0].isdigit():
                return int(qs[key][0])
    raise ValueError(f"Could not extract Bilibili favorite folder media_id from: {raw!r}")


@dataclass(slots=True)
class VideoTarget:
    bvid: str | None = None
    aid: int | None = None
    page: int = 1
    start_time: float | None = None
    resolved_url: str = ""


@dataclass(slots=True)
class PostTarget:
    kind: Literal["opus", "article"]
    post_id: str
    resolved_url: str = ""


@dataclass(slots=True)
class SeriesTarget:
    kind: Literal["multipart", "season", "series"]
    bvid: str | None = None
    aid: int | None = None
    mid: int | None = None
    season_id: int | None = None
    series_id: int | None = None
    page: int = 1
    resolved_url: str = ""


@dataclass(slots=True)
class BangumiTarget:
    kind: Literal["ep", "ss"]
    target_id: int
    resolved_url: str = ""


@dataclass(slots=True)
class SpaceTarget:
    mid: int
    resolved_url: str = ""


@dataclass(slots=True)
class ResolvedTarget:
    kind: Literal["video", "opus", "article", "season", "series", "bangumi", "space"]
    video: VideoTarget | None = None
    post: PostTarget | None = None
    series: SeriesTarget | None = None
    bangumi: BangumiTarget | None = None
    space: SpaceTarget | None = None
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


def parse_post_target_sync(url_or_id: str) -> PostTarget | None:
    """Parse a Bilibili dynamic/Opus or column article (`cv...`) target without network calls."""
    extracted = extract_url_from_text(url_or_id)

    m_opus = _OPUS_URL_RE.search(extracted)
    if m_opus:
        return PostTarget(kind="opus", post_id=m_opus.group(1), resolved_url=extracted)

    m_prefix = _OPUS_PREFIX_RE.match(extracted)
    if m_prefix:
        pid = m_prefix.group(1)
        return PostTarget(
            kind="opus",
            post_id=pid,
            resolved_url=f"https://www.bilibili.com/opus/{pid}",
        )

    m_art = _ARTICLE_URL_RE.search(extracted)
    if m_art:
        return PostTarget(kind="article", post_id=m_art.group(1), resolved_url=extracted)

    if not extracted.startswith(("http://", "https://")):
        m_cv = _ARTICLE_ID_RE.search(extracted)
        if m_cv:
            cv_id = m_cv.group(1)
            return PostTarget(
                kind="article",
                post_id=cv_id,
                resolved_url=f"https://www.bilibili.com/read/cv{cv_id}",
            )

    return None


def parse_series_target_sync(url_or_id: str) -> SeriesTarget | None:
    """Parse a Bilibili collection (`season_id`), series (`series_id`), or video target."""
    extracted = extract_url_from_text(url_or_id)

    if extracted.startswith(("http://", "https://")):
        parsed = urlparse(extracted)
        qs = parse_qs(parsed.query)

        m_lists = _SPACE_LISTS_RE.search(extracted)
        if m_lists:
            mid = int(m_lists.group(1))
            lid = int(m_lists.group(2))
            ltype = (qs.get("type", ["season"])[0] or "season").strip().lower()
            if ltype == "series":
                return SeriesTarget(
                    kind="series",
                    mid=mid,
                    series_id=lid,
                    resolved_url=extracted,
                )
            return SeriesTarget(
                kind="season",
                mid=mid,
                season_id=lid,
                resolved_url=extracted,
            )

        m_ch = _SPACE_CHANNEL_RE.search(extracted)
        if m_ch:
            mid = int(m_ch.group(1))
            ch_kind = m_ch.group(2).lower()
            sid_raw = (qs.get("sid", [""])[0] or "").strip()
            if sid_raw.isdigit():
                sid = int(sid_raw)
                if ch_kind == "seriesdetail":
                    return SeriesTarget(
                        kind="series",
                        mid=mid,
                        series_id=sid,
                        resolved_url=extracted,
                    )
                return SeriesTarget(
                    kind="season",
                    mid=mid,
                    season_id=sid,
                    resolved_url=extracted,
                )

    vt = parse_video_id_sync(extracted)
    if vt.bvid or vt.aid:
        return SeriesTarget(
            kind="multipart",
            bvid=vt.bvid,
            aid=vt.aid,
            page=vt.page,
            resolved_url=vt.resolved_url,
        )

    return None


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


def parse_bangumi_target_sync(url_or_id: str) -> BangumiTarget | None:
    """Parse a Bilibili Bangumi (`ep`/`ss`) URL without network calls."""
    extracted = extract_url_from_text(url_or_id)
    m = _BANGUMI_URL_RE.search(extracted)
    if m:
        kind = "ep" if m.group(1).lower() == "ep" else "ss"
        return BangumiTarget(kind=kind, target_id=int(m.group(2)), resolved_url=extracted)
    return None


def parse_space_target_sync(url_or_id: str) -> SpaceTarget | None:
    """Parse an UP uploader's space URL (`space.bilibili.com/<mid>`) excluding lists/favlists."""
    extracted = extract_url_from_text(url_or_id)
    if not extracted.startswith(("http://", "https://")):
        return None
    if any(seg in extracted for seg in ("/lists/", "/channel/", "favlist")):
        return None
    m = _SPACE_HOME_RE.search(extracted)
    if m:
        return SpaceTarget(mid=int(m.group(1)), resolved_url=extracted)
    return None


def _match_any_sync(url_or_id: str, *, page_override: int | None = None) -> ResolvedTarget | None:
    post = parse_post_target_sync(url_or_id)
    if post is not None:
        return ResolvedTarget(kind=post.kind, post=post, resolved_url=post.resolved_url)

    bangumi = parse_bangumi_target_sync(url_or_id)
    if bangumi is not None:
        return ResolvedTarget(kind="bangumi", bangumi=bangumi, resolved_url=bangumi.resolved_url)

    series = parse_series_target_sync(url_or_id)
    if series is not None and series.kind in ("season", "series"):
        return ResolvedTarget(kind=series.kind, series=series, resolved_url=series.resolved_url)

    space = parse_space_target_sync(url_or_id)
    if space is not None:
        return ResolvedTarget(kind="space", space=space, resolved_url=space.resolved_url)

    video = parse_video_id_sync(url_or_id, page_override=page_override)
    if video.bvid or video.aid:
        return ResolvedTarget(kind="video", video=video, resolved_url=video.resolved_url)

    return None


_ALLOWED_RESOLVE_DOMAINS: tuple[str, ...] = (
    "b23.tv",
    "bili2233.cn",
    "bilibili.com",
    "biliintl.com",
    "biliapi.net",
    "biliapi.com",
    "biligame.com",
    "acg.tv",
)
_ALLOWED_SUBTITLE_DOMAINS: tuple[str, ...] = (
    "hdslb.com",
    "bilibili.com",
    "biliapi.net",
    "biliapi.com",
)
_MAX_RESOLVE_REDIRECTS = 5


def is_allowed_bilibili_resolve_url(url: str) -> bool:
    """Return True only for safe public HTTP(S) URLs hosted on official Bilibili domains."""
    raw = (url or "").strip()
    if not raw or any(ch in raw for ch in ("\r", "\n", "\x00")):
        return False
    parsed = urlparse(raw)
    if parsed.scheme not in ("http", "https"):
        return False
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        return False
    return any(host == dom or host.endswith("." + dom) for dom in _ALLOWED_RESOLVE_DOMAINS)


is_allowed_redirect_url = is_allowed_bilibili_resolve_url


def is_allowed_subtitle_url(url: str) -> bool:
    """Return True only for HTTPS subtitle URLs hosted on official Bilibili CDN domains."""
    raw = (url or "").strip()
    if not raw or any(ch in raw for ch in ("\r", "\n", "\x00")):
        return False
    parsed = urlparse(raw)
    if parsed.scheme != "https":
        return False
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        return False
    return any(host == dom or host.endswith("." + dom) for dom in _ALLOWED_SUBTITLE_DOMAINS)


async def resolve_any_target(
    url_or_id: str,
    *,
    page_override: int | None = None,
    client: httpx.AsyncClient | None = None,
) -> ResolvedTarget:
    """Resolve videos, dynamics/Opus, column articles, seasons/series, or `b23.tv` short links."""
    extracted = extract_url_from_text(url_or_id)
    direct = _match_any_sync(extracted, page_override=page_override)
    if direct is not None:
        return direct

    if extracted.startswith(("http://", "https://")):
        if not is_allowed_bilibili_resolve_url(extracted):
            raise ValueError(
                f"Disallowed non-Bilibili URL for resolution: {extracted!r}"
            )
        # Always use an unauthenticated client for shortlink/redirect resolution unless a caller
        # explicitly injects a mock/custom client, and verify every redirect hop stays on Bilibili.
        own_client = client is None
        http = make_httpx_client(timeout=15.0, follow_redirects=False) if own_client else client
        current_url = extracted
        try:
            for _ in range(_MAX_RESOLVE_REDIRECTS + 1):
                resp = await http.get(current_url, follow_redirects=False)
                if resp.is_redirect:
                    loc = (resp.headers.get("location") or "").strip()
                    if not loc:
                        break
                    next_url = urljoin(current_url, loc)
                    if not is_allowed_bilibili_resolve_url(next_url):
                        raise ValueError(
                            f"Blocked redirect to non-Bilibili URL during resolution: {next_url!r}"
                        )
                    current_url = next_url
                    resolved = _match_any_sync(current_url, page_override=page_override)
                    if resolved is not None:
                        return resolved
                    continue
                final_url = str(resp.url)
                if not is_allowed_bilibili_resolve_url(final_url):
                    raise ValueError(
                        f"Blocked non-Bilibili final URL during resolution: {final_url!r}"
                    )
                resolved = _match_any_sync(final_url, page_override=page_override)
                if resolved is not None:
                    return resolved
                break
        finally:
            if own_client:
                await http.aclose()

    raise ValueError(
        f"Could not extract a Bilibili video, dynamic/opus, article (cv), or collection target from: {url_or_id!r}"
    )


async def resolve_video_target(
    url_or_id: str,
    *,
    page_override: int | None = None,
    client: httpx.AsyncClient | None = None,
) -> VideoTarget:
    """Resolve `b23.tv` short links, share copy, full URLs, or bare BV/av IDs."""
    resolved = await resolve_any_target(
        url_or_id, page_override=page_override, client=client
    )
    if resolved.kind == "video" and resolved.video is not None:
        return resolved.video
    raise ValueError(
        f"Target resolved to {resolved.kind!r}, not a Bilibili video: {url_or_id!r}"
    )
