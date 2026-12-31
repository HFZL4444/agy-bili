"""Bilibili URL, b23.tv short-link, BV/av, Opus/dynamic, article, series, and timestamp helpers."""

from __future__ import annotations

import html
import ipaddress
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal
from urllib.parse import parse_qs, urljoin, urlparse

import httpx

from agy_bili.auth import DEFAULT_USER_AGENT, make_httpx_client

ALLOWED_RESOLVE_DOMAINS: tuple[str, ...] = (
    "bilibili.com",
    "b23.tv",
    "bili2233.cn",
    "acg.tv",
)
ALLOWED_SUBTITLE_DOMAINS: tuple[str, ...] = (
    "hdslb.com",
    "bilibili.com",
    "biliapi.net",
    "biliapi.com",
    "bilivideo.com",
    "bilivideo.cn",
    "bilivideo.net",
    "biliimg.com",
)
_REDIRECT_STATUS_CODES = frozenset({301, 302, 303, 307, 308})
_ANON_REDIRECT_HEADERS: dict[str, str] = {
    "User-Agent": DEFAULT_USER_AGENT,
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Referer": "https://www.bilibili.com/",
}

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


def is_allowed_bilibili_host(
    host: str, allowed_domains: tuple[str, ...] = ALLOWED_RESOLVE_DOMAINS
) -> bool:
    """Return True if `host` exactly matches or is a subdomain of `allowed_domains`."""
    raw = (host or "").strip().lower()
    if not raw or ".." in raw:
        return False
    h = raw[:-1] if raw.endswith(".") else raw
    if not h or h.endswith("."):
        return False
    return any(h == d or h.endswith("." + d) for d in allowed_domains)


def validate_bilibili_url(
    url: str, *, allowed_domains: tuple[str, ...] = ALLOWED_RESOLVE_DOMAINS
) -> str:
    """Validate that `url` is a safe HTTP(S) URL pointing to an allowlisted Bilibili domain."""
    raw = (url or "").strip()
    if not raw or any(ch in raw for ch in ("\r", "\n", "\x00", "\\")):
        raise ValueError("Invalid or empty URL.")
    parsed = urlparse(raw)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise ValueError(f"Disallowed URL scheme: {parsed.scheme!r}")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("URL must not contain embedded credentials.")
    port = parsed.port
    if (scheme == "http" and port not in (None, 80)) or (
        scheme == "https" and port not in (None, 443)
    ):
        raise ValueError(f"Disallowed non-standard URL port: {port!r}")
    raw_host = (parsed.hostname or "").strip().lower()
    if not raw_host or ".." in raw_host:
        raise ValueError(f"Disallowed URL host: {raw_host!r}")
    host = raw_host[:-1] if raw_host.endswith(".") else raw_host
    if not host or host in ("localhost", "localhost.localdomain"):
        raise ValueError(f"Disallowed URL host: {host!r}")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise ValueError(f"Disallowed IP address host in URL: {host!r}")
    if not is_allowed_bilibili_host(host, allowed_domains):
        raise ValueError(f"Disallowed non-Bilibili URL host: {host!r}")
    return raw


def _client_has_auth_state(client: httpx.AsyncClient) -> bool:
    headers = getattr(client, "headers", None)
    if headers and any(
        str(k).lower() in ("cookie", "authorization", "proxy-authorization") for k in headers
    ):
        return True
    cookies = getattr(client, "cookies", None)
    if cookies:
        return True
    return getattr(client, "auth", None) is not None


async def _follow_checked_redirects(
    url: str,
    *,
    allowed_domains: tuple[str, ...],
    timeout: float = 15.0,
    max_redirects: int = 5,
    client: httpx.AsyncClient | None = None,
    stop_matcher: Callable[[str], ResolvedTarget | None] | None = None,
) -> tuple[httpx.Response | None, ResolvedTarget | None]:
    """Fetch an allowlisted Bilibili URL hop-by-hop anonymously without inheriting cookies/auth."""
    current = validate_bilibili_url(url, allowed_domains=allowed_domains)
    use_own = client is None or _client_has_auth_state(client)
    http = (
        make_httpx_client(
            headers=dict(_ANON_REDIRECT_HEADERS),
            timeout=timeout,
            follow_redirects=False,
        )
        if use_own
        else client
    )
    assert http is not None
    redirects = 0
    try:
        while True:
            current = validate_bilibili_url(current, allowed_domains=allowed_domains)
            current_scheme = urlparse(current).scheme.lower()
            if hasattr(http, "cookies") and http.cookies is not None:
                http.cookies.clear()
            req = http.build_request(
                "GET",
                current,
                headers=dict(_ANON_REDIRECT_HEADERS),
                cookies={},
            )
            for h_name in ("cookie", "authorization", "proxy-authorization"):
                req.headers.pop(h_name, None)
            resp = await http.send(req, auth=None, follow_redirects=False)

            if resp.status_code in _REDIRECT_STATUS_CODES:
                raw_location = resp.headers.get("location")
                location = raw_location.strip() if raw_location is not None else ""
                if not location:
                    raise ValueError(
                        f"Redirect response (HTTP {resp.status_code}) missing Location header."
                    )
                redirects += 1
                if redirects > max_redirects:
                    raise ValueError("Too many redirects while fetching Bilibili URL.")
                next_url = validate_bilibili_url(
                    urljoin(current, location), allowed_domains=allowed_domains
                )
                next_scheme = urlparse(next_url).scheme.lower()
                if current_scheme == "https" and next_scheme == "http":
                    raise ValueError("Disallowed HTTPS-to-HTTP redirect downgrade.")
                if stop_matcher is not None:
                    matched = stop_matcher(next_url)
                    if matched is not None:
                        return None, matched
                current = next_url
                continue

            final_url = str(resp.url)
            if final_url:
                final_url = validate_bilibili_url(final_url, allowed_domains=allowed_domains)
                if current_scheme == "https" and urlparse(final_url).scheme.lower() == "http":
                    raise ValueError("Disallowed HTTPS-to-HTTP redirect downgrade.")
                if stop_matcher is not None:
                    matched = stop_matcher(final_url)
                    if matched is not None:
                        return resp, matched
            return resp, None
    finally:
        if use_own:
            await http.aclose()


async def fetch_checked_bilibili_url(
    url: str,
    *,
    allowed_domains: tuple[str, ...],
    timeout: float = 15.0,
    max_redirects: int = 5,
    client: httpx.AsyncClient | None = None,
) -> httpx.Response:
    """Fetch an allowlisted Bilibili HTTP(S) URL anonymously, validating every redirect hop."""
    resp, _ = await _follow_checked_redirects(
        url,
        allowed_domains=allowed_domains,
        timeout=timeout,
        max_redirects=max_redirects,
        client=client,
    )
    assert resp is not None
    return resp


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

    if extracted.lower().startswith(("http://", "https://")):
        _, resolved = await _follow_checked_redirects(
            extracted,
            allowed_domains=ALLOWED_RESOLVE_DOMAINS,
            timeout=15.0,
            max_redirects=5,
            client=client,
            stop_matcher=lambda u: _match_any_sync(u, page_override=page_override),
        )
        if resolved is not None:
            return resolved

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
