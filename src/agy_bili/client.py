"""High-level async Bilibili client: metadata, subtitles, comments, danmaku, and FFmpeg media."""

from __future__ import annotations

import asyncio
import datetime
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from agy_bili.auth import (
    DEFAULT_USER_AGENT,
    AuthManager,
    detect_system_proxy_env,
    get_active_profile,
    get_data_dir,
    get_proxy_settings,
    list_profiles,
)
from agy_bili.errors import (
    format_safe_proxy_url,
    sanitize_session_refresh,
    sanitize_status_error_text,
    sanitize_subtitle_note,
    summarize_exception,
)
from agy_bili.media_grid import (
    FFMPEG_PROTOCOL_WHITELIST,
    SheetTile,
    build_contact_sheet,
    select_distinct_slide_tiles,
    validate_media_stream_url,
)
from agy_bili.opus import fetch_opus_post
from agy_bili.peaks import detect_danmaku_peaks, parse_danmaku_xml
from agy_bili.series import (
    export_series_notes as _export_series_notes,
)
from agy_bili.series import (
    extract_season_from_view,
    fetch_series_outline,
    search_series_transcripts,
)
from agy_bili.space import fetch_bangumi_readonly, fetch_space_radar
from agy_bili.transcript import SubtitleCue, slice_transcript
from agy_bili.url_utils import (
    ALLOWED_SUBTITLE_DOMAINS,
    extract_url_from_text,
    fetch_checked_bilibili_url,
    format_timestamp,
    parse_media_id,
    parse_mid,
    parse_timestamp,
    parse_video_id_sync,
    resolve_any_target,
    resolve_video_target,
    strip_html_tags,
    validate_bilibili_url,
)
from agy_bili.vault import KnowledgeVault
from agy_bili.wbi import WbiKeyStore, sign_wbi_params

_CACHE_TTL_SEC = 3600
_MEDIA_TTL_SEC = 7 * 86400
_CLEANUP_INTERVAL_SEC = 600.0
_MEM_CACHE_MAX_ITEMS = 4
_MEM_CACHE_TTL_SEC = 300.0
_MAX_DESC_CHARS = 1500
_HASHTAG_RE = re.compile(r"#([^#\n]{2,24})#")
_RANK_RID_MAP: dict[str, int] = {
    "": 0,
    "all": 0,
    "全站": 0,
    "动画": 1,
    "anime": 1,
    "音乐": 3,
    "music": 3,
    "游戏": 4,
    "game": 4,
    "娱乐": 5,
    "ent": 5,
    "知识": 36,
    "knowledge": 36,
    "鬼畜": 119,
    "kichiku": 119,
    "时尚": 155,
    "fashion": 155,
    "生活": 160,
    "life": 160,
    "影视": 181,
    "cinephile": 181,
    "科技": 188,
    "tech": 188,
    "资讯": 202,
    "news": 202,
    "汽车": 223,
    "car": 223,
}


def _extract_video_tags(view_data: dict[str, Any]) -> list[str]:
    """Extract up to 5 compact tags from /view metadata with zero extra API calls."""
    tags: list[str] = []
    for field in ("tname_v2", "tname"):
        val = str(view_data.get(field) or "").strip()
        if val and val not in tags:
            tags.append(val)
    dyn = str(view_data.get("dynamic") or "")
    for m in _HASHTAG_RE.findall(dyn):
        cleaned = m.strip()
        if cleaned and cleaned not in tags:
            tags.append(cleaned)
        if len(tags) >= 5:
            break
    return tags[:5]


def _resolve_rank_rid(target: str | int | None) -> int:
    if target is None:
        return 0
    raw = str(target).strip()
    if not raw:
        return 0
    if raw.isdigit():
        return int(raw)
    key = raw.lower()
    if key in _RANK_RID_MAP:
        return _RANK_RID_MAP[key]
    raise ValueError(
        f"Unknown ranking category: {target!r}. Use numeric rid or one of: 全站, 知识, 科技, 游戏, 动画, 音乐, 生活, 影视, 资讯."
    )


_LANG_CODE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_CACHE_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_WINDOWS_RESERVED_NAMES = frozenset(
    {
        "con",
        "prn",
        "aux",
        "nul",
        *(f"com{i}" for i in range(1, 10)),
        *(f"lpt{i}" for i in range(1, 10)),
    }
)
_FFMPEG_HTTP_STATUS_RE = re.compile(r"(?i)\b(?:http\s+error|server\s+returned)\s+(\d{3})\b")


def _normalize_subtitle_lang(lang: str | None) -> str:
    """Validate and normalize an optional subtitle language code for safe cache keys."""
    if lang is None:
        return ""
    if any(ch in lang for ch in ("\r", "\n", "\x00")):
        raise ValueError(
            f"Invalid subtitle language code: {lang!r}. Use 1-32 letters, digits, '-', or '_'."
        )
    raw = lang.strip().lower()
    if not raw:
        return ""
    if ".." in raw or "/" in raw or "\\" in raw or not _LANG_CODE_RE.fullmatch(raw):
        raise ValueError(
            f"Invalid subtitle language code: {lang!r}. Use 1-32 letters, digits, '-', or '_'."
        )
    return raw


def _summarize_ffmpeg_failure(stderr: str | bytes | None) -> str:
    """Extract only a bounded, credential-free error category from FFmpeg stderr."""
    if isinstance(stderr, bytes):
        raw = stderr.decode("utf-8", errors="replace")
    else:
        raw = stderr or ""
    m = _FFMPEG_HTTP_STATUS_RE.search(raw)
    if m:
        return f"HTTP {m.group(1)}"
    low = raw.lower()
    if "403 forbidden" in low:
        return "HTTP 403"
    if "412 precondition" in low:
        return "HTTP 412"
    if "404 not found" in low:
        return "HTTP 404"
    if "429 too many" in low:
        return "HTTP 429"
    if "timed out" in low or "timeout" in low:
        return "network timeout"
    if "connection refused" in low or "connection reset" in low or "could not connect" in low:
        return "network connection error"
    if "tls" in low or "ssl" in low:
        return "TLS/SSL error"
    if "invalid data" in low or "moov atom not found" in low:
        return "invalid media stream"
    return "process error"


def _run_ffmpeg_sync(
    cmd: list[str],
    *,
    timeout: int,
    env: dict[str, str],
    context: str,
) -> subprocess.CompletedProcess[str]:
    """Run FFmpeg synchronously without leaking cmd/headers/stderr or retaining raw __context__."""
    err_msg: str | None = None
    try:
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
        )
    except subprocess.TimeoutExpired:
        err_msg = f"FFmpeg {context} timed out after {timeout}s."
    except subprocess.CalledProcessError as exc:
        cat = _summarize_ffmpeg_failure(exc.stderr)
        err_msg = f"FFmpeg {context} failed (exit={exc.returncode}, category={cat})."
    except OSError as exc:
        err_code = getattr(exc, "errno", None)
        detail = f"errno={err_code}" if err_code is not None else exc.__class__.__name__
        err_msg = f"FFmpeg {context} failed to start ({detail})."
    except Exception as exc:
        err_msg = f"FFmpeg {context} failed ({exc.__class__.__name__})."
    raise RuntimeError(err_msg)


def _sanitize_cached_data(data: dict[str, Any]) -> dict[str, Any]:
    """Defensively sanitize cached error/warning fields on read and write."""
    out = dict(data)
    sr = out.get("session_refresh")
    if isinstance(sr, dict):
        out["session_refresh"] = sanitize_session_refresh(sr)
    cw = out.get("comments_warning")
    if isinstance(cw, str) and cw:
        out["comments_warning"] = sanitize_status_error_text(cw)
    sn = out.get("subtitle_note")
    if isinstance(sn, str) and sn:
        out["subtitle_note"] = sanitize_subtitle_note(sn)
    return out


def _is_shortlink(url_or_id: str) -> bool:
    extracted = extract_url_from_text(url_or_id)
    if not extracted.startswith(("http://", "https://")):
        return False
    host = (urlparse(extracted).hostname or "").strip().lower().rstrip(".")
    return host in ("b23.tv", "bili2233.cn", "acg.tv") or host.endswith(
        (".b23.tv", ".bili2233.cn", ".acg.tv")
    )


def _fmt_unix(ts: int | float | None) -> str:
    if not ts:
        return ""
    return datetime.datetime.fromtimestamp(int(ts)).strftime("%Y-%m-%d %H:%M")


def _norm_cover(raw: Any) -> str:
    url = str(raw or "").strip()
    if not url:
        return ""
    if url.startswith("//"):
        return "https:" + url
    if url.startswith("http://"):
        return "https://" + url[len("http://") :]
    return url


def _find_ffmpeg() -> str | None:
    """Locate ffmpeg on PATH, with common Windows package-manager fallbacks."""
    found = shutil.which("ffmpeg")
    if found:
        return found
    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA", "")
        user_prof = os.environ.get("USERPROFILE", "")
        candidates = [
            Path(local_app) / "Microsoft" / "WinGet" / "Links" / "ffmpeg.exe" if local_app else None,
            Path(user_prof) / "scoop" / "shims" / "ffmpeg.exe" if user_prof else None,
            Path(r"C:\ProgramData\chocolatey\bin\ffmpeg.exe"),
            Path(r"C:\ffmpeg\bin\ffmpeg.exe"),
        ]
        for cand in candidates:
            if cand and cand.is_file():
                return str(cand)
    return None


def _select_best_subtitle(
    subtitles: list[dict[str, Any]], *, preferred_lang: str | None = None
) -> dict[str, Any] | None:
    """Prefer requested language if given; else human Chinese > AI Chinese > English > first."""
    if not subtitles:
        return None

    pref = preferred_lang.strip().lower() if preferred_lang else ""

    def _priority(item: dict[str, Any]) -> tuple[int, str]:
        lan = str(item.get("lan") or "").lower()
        if pref:
            if lan == pref:
                return (-4, lan)
            if lan == f"ai-{pref}":
                return (-3, lan)
            if pref in lan and not lan.startswith("ai-"):
                return (-2, lan)
            if pref in lan:
                return (-1, lan)
        if lan in ("zh", "zh-cn", "zh-hans", "zh-hk", "zh-tw"):
            return (0, lan)
        if lan == "ai-zh":
            return (1, lan)
        if lan.startswith("zh"):
            return (2, lan)
        if lan in ("en", "en-us", "en-gb") or (lan.startswith("en") and not lan.startswith("ai-")):
            return (3, lan)
        if lan == "ai-en":
            return (4, lan)
        return (5, lan)

    ordered = sorted(subtitles, key=_priority)
    return ordered[0]


class BiliClient:
    """Async Bilibili API client with WBI signing, cookie auto-refresh, and disk cache."""

    def __init__(self, data_dir: Path | None = None, *, profile: str | None = None) -> None:
        self.profile = get_active_profile(profile)
        self.data_dir = data_dir if data_dir is not None else get_data_dir(profile=self.profile or None)
        self.auth = AuthManager(self.data_dir)
        self.wbi = WbiKeyStore(self.data_dir / "wbi-cache.json")
        self.vault = KnowledgeVault(self.data_dir)
        self.cache_dir = self.data_dir / "cache"
        self.media_dir = self.data_dir / "media"
        self.asr_cache_dir = self.data_dir / "asr_cache"
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.media_dir.mkdir(parents=True, exist_ok=True)
        self.asr_cache_dir.mkdir(parents=True, exist_ok=True)
        self._last_cleanup_ts: float = 0.0
        self._mem_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._asr_mem_cache: dict[tuple[str, int], dict[str, Any]] = {}

    def _asr_cache_path(self, bvid: str, page: int) -> Path:
        return self.asr_cache_dir / f"{bvid}_p{page}.json"

    def _put_asr_mem_cache(self, bvid: str, page: int, payload: dict[str, Any]) -> None:
        key = (bvid, page)
        if key in self._asr_mem_cache:
            self._asr_mem_cache.pop(key, None)
        elif len(self._asr_mem_cache) >= _MEM_CACHE_MAX_ITEMS:
            self._asr_mem_cache.pop(next(iter(self._asr_mem_cache)), None)
        self._asr_mem_cache[key] = payload

    def _read_asr_cache(self, bvid: str, page: int) -> dict[str, Any] | None:
        if not bvid:
            return None
        p = self._asr_cache_path(bvid, page)
        mem = self._asr_mem_cache.get((bvid, page))
        if mem is not None and p.is_file():
            return mem
        if not p.is_file():
            self._asr_mem_cache.pop((bvid, page), None)
            return None
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("cues"), list) and data["cues"]:
                self._put_asr_mem_cache(bvid, page, data)
                return data
        except Exception:
            return None
        return None

    def _write_asr_cache(
        self,
        bvid: str,
        page: int,
        *,
        backend: str,
        language: str,
        cues: list[dict[str, Any]],
        partial: bool = False,
    ) -> Path:
        p = self._asr_cache_path(bvid, page)
        payload = {
            "bvid": bvid,
            "page": page,
            "backend": backend,
            "language": language,
            "partial": partial,
            "saved_at": time.time(),
            "cues": cues,
        }
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        tmp.replace(p)
        self._put_asr_mem_cache(bvid, page, payload)

        # Backfill warm video cache entry if present with empty cues
        cache_id = f"video_{bvid}_p{page}"
        existing = self._read_cache(cache_id)
        if existing is not None and not existing.get("cues"):
            updated = dict(existing)
            updated["cues"] = cues
            updated["subtitle_source"] = f"local_asr:{backend}"
            updated["subtitle_note"] = ""
            self._write_cache(cache_id, updated)
        return p

    def _apply_asr_cache_if_empty(self, bundle: dict[str, Any]) -> dict[str, Any]:
        if bundle.get("cues"):
            return bundle
        bvid = str(bundle.get("bvid") or "")
        part = int(bundle.get("part") or 1)
        hit = self._read_asr_cache(bvid, part)
        if not hit:
            return bundle
        updated = dict(bundle)
        updated["cues"] = hit["cues"]
        updated["subtitle_source"] = f"local_asr:{hit.get('backend', 'local')}"
        updated["subtitle_note"] = ""
        return updated

    def _cache_file_path(self, key: str) -> Path:
        if (
            not key
            or ".." in key
            or "/" in key
            or "\\" in key
            or not _CACHE_KEY_RE.fullmatch(key)
            or key.split(".", 1)[0].lower() in _WINDOWS_RESERVED_NAMES
        ):
            raise ValueError(f"Unsafe cache key: {key!r}")
        base = self.cache_dir.resolve()
        path = (base / f"{key}.json").resolve()
        if path.parent != base:
            raise ValueError(f"Cache key escapes cache directory: {key!r}")
        return path

    def _read_cache(self, key: str) -> dict[str, Any] | None:
        now = time.time()
        hit = self._mem_cache.get(key)
        if hit is not None:
            ts, data = hit
            if (now - ts) < _MEM_CACHE_TTL_SEC:
                return _sanitize_cached_data(data)
            self._mem_cache.pop(key, None)

        p = self._cache_file_path(key)
        if not p.is_file():
            return None
        try:
            payload = json.loads(p.read_text(encoding="utf-8"))
            if (now - float(payload.get("_cached_at", 0))) < _CACHE_TTL_SEC:
                data = payload.get("data")
                if isinstance(data, dict):
                    sanitized = _sanitize_cached_data(data)
                    self._put_mem_cache(key, sanitized, now)
                    return sanitized
                return data
        except Exception:
            return None
        return None

    def _put_mem_cache(self, key: str, data: dict[str, Any], now: float | None = None) -> None:
        ts = time.time() if now is None else now
        if key in self._mem_cache:
            self._mem_cache.pop(key, None)
        elif len(self._mem_cache) >= _MEM_CACHE_MAX_ITEMS:
            oldest_key = next(iter(self._mem_cache))
            self._mem_cache.pop(oldest_key, None)
        self._mem_cache[key] = (ts, data)

    def _write_cache(self, key: str, data: dict[str, Any]) -> None:
        now = time.time()
        p = self._cache_file_path(key)
        safe_data = _sanitize_cached_data(data)
        self._put_mem_cache(key, safe_data, now)
        p.write_text(
            json.dumps({"_cached_at": now, "data": safe_data}, ensure_ascii=False, separators=(",", ":")),
            encoding="utf-8",
        )

    def cleanup_storage(self, *, max_age_sec: float = _MEDIA_TTL_SEC, force_all: bool = False) -> dict[str, Any]:
        """Remove expired (or all) cached metadata and extracted FFmpeg media files."""
        now = time.time()
        if force_all:
            self._mem_cache.clear()
            self._asr_mem_cache.clear()
        removed_files = 0
        freed_bytes = 0

        for directory in (self.cache_dir, self.media_dir):
            if not directory.is_dir():
                continue
            for item in directory.rglob("*"):
                if not item.is_file():
                    continue
                try:
                    st = item.stat()
                    if force_all or (now - st.st_mtime) >= max_age_sec:
                        freed_bytes += st.st_size
                        item.unlink()
                        removed_files += 1
                except OSError:
                    pass
            for sub in sorted(directory.rglob("*"), reverse=True):
                if sub.is_dir():
                    try:
                        sub.rmdir()
                    except OSError:
                        pass

        return {
            "removed_files": removed_files,
            "freed_bytes": freed_bytes,
            "freed_mb": round(freed_bytes / (1024 * 1024), 2),
        }

    async def _build_authed_client(self, state: Any, *, timeout: float = 20.0) -> httpx.AsyncClient:
        extra = None if state.is_logged_in else await self.auth.ensure_anon_cookies()
        return self.auth.build_client(state, timeout=timeout, extra_cookies=extra)

    async def _wbi_get(
        self, client: httpx.AsyncClient, url: str, params: dict[str, Any]
    ) -> dict[str, Any]:
        img_key, sub_key = await self.wbi.get_keys(client)
        signed = sign_wbi_params(params, img_key, sub_key)
        resp = await client.get(url, params=signed)
        resp.raise_for_status()
        data = resp.json()

        # Retry once with fresh WBI keys if Bilibili signals risk/signature mismatch
        if data.get("code") in (-352, -403):
            img_key, sub_key = await self.wbi.get_keys(client, force_refresh=True)
            signed = sign_wbi_params(params, img_key, sub_key)
            resp = await client.get(url, params=signed)
            resp.raise_for_status()
            data = resp.json()
        return data

    def _maybe_cleanup_storage(self) -> None:
        now = time.time()
        if (now - self._last_cleanup_ts) >= _CLEANUP_INTERVAL_SEC:
            self._last_cleanup_ts = now
            self.cleanup_storage()

    async def fetch_video_bundle(
        self,
        url_or_id: str,
        *,
        page: int | None = None,
        lang: str | None = None,
        refresh_cache: bool = False,
    ) -> dict[str, Any]:
        """Fetch and cache video metadata, chapters, and complete subtitle cues."""
        norm_lang = _normalize_subtitle_lang(lang)
        lang_tag = f"_{norm_lang}" if norm_lang else ""

        # Zero-HTTP, zero-scan fast path for direct BV/av URLs hitting warm disk cache
        if not refresh_cache and not _is_shortlink(url_or_id):
            direct = parse_video_id_sync(url_or_id, page_override=page)
            if direct.bvid or direct.aid:
                cache_id = f"video_{direct.bvid or direct.aid}_p{direct.page}{lang_tag}"
                cached = self._read_cache(cache_id)
                if cached is not None:
                    local_state = self.auth.load_state()
                    if cached.get("logged_in") or not local_state.is_logged_in:
                        return self._apply_asr_cache_if_empty(cached)

        target = await resolve_video_target(url_or_id, page_override=page)
        cache_id = f"video_{target.bvid or target.aid}_p{target.page}{lang_tag}"

        self._maybe_cleanup_storage()
        state, refresh_info = await self.auth.ensure_fresh_session()
        if not refresh_cache:
            cached = self._read_cache(cache_id)
            if cached is not None and (cached.get("logged_in") or not state.is_logged_in):
                return self._apply_asr_cache_if_empty(cached)

        async with await self._build_authed_client(state, timeout=20.0) as client:

            view_params: dict[str, Any] = {}
            if target.bvid:
                view_params["bvid"] = target.bvid
            elif target.aid:
                view_params["aid"] = target.aid

            view_resp = await client.get(
                "https://api.bilibili.com/x/web-interface/view", params=view_params
            )
            view_resp.raise_for_status()
            view_json = view_resp.json()
            if view_json.get("code") != 0 or not view_json.get("data"):
                raise RuntimeError(
                    f"Bilibili view API error (code={view_json.get('code')}): {view_json.get('message')}"
                )

            v = view_json["data"]
            bvid = str(v["bvid"])
            aid = int(v["aid"])
            pages_raw = v.get("pages") or []
            part_idx = max(0, min(target.page - 1, len(pages_raw) - 1)) if pages_raw else 0
            selected_part = pages_raw[part_idx] if pages_raw else {}
            cid = int(selected_part.get("cid") or v.get("cid"))
            part_duration = int(selected_part.get("duration") or v.get("duration") or 0)
            owner_mid = int((v.get("owner") or {}).get("mid") or 0)

            # Pre-warm WBI keys once before parallel player/v2 + conclusion/get calls
            try:
                await self.wbi.get_keys(client)
            except Exception:
                pass

            async def _fetch_player_and_subs() -> tuple[
                list[dict[str, Any]], list[dict[str, Any]], str, list[str], str, bool
            ]:
                chaps: list[dict[str, Any]] = []
                cues_out: list[dict[str, Any]] = []
                sub_src = "none"
                sub_tracks: list[str] = []
                sub_note = ""
                sub_fetch_failed = False
                try:
                    p2 = await self._wbi_get(
                        client,
                        "https://api.bilibili.com/x/player/wbi/v2",
                        {"bvid": bvid, "cid": cid, "aid": aid},
                    )
                    if not isinstance(p2, dict) or p2.get("code") != 0:
                        sub_fetch_failed = True
                        p2_code = p2.get("code") if isinstance(p2, dict) else "invalid"
                        sub_note = f"Subtitle fetch failed: player API error (code={p2_code})"
                        return chaps, cues_out, sub_src, sub_tracks, sub_note, sub_fetch_failed
                    p2_data = p2.get("data") or {}

                    for vp in p2_data.get("view_points") or []:
                        chaps.append(
                            {
                                "from": float(vp.get("from") or 0),
                                "to": float(vp.get("to") or 0),
                                "time": format_timestamp(float(vp.get("from") or 0)),
                                "title": str(vp.get("content") or ""),
                            }
                        )

                    subs = ((p2_data.get("subtitle") or {}).get("subtitles")) or []
                    sub_tracks = [
                        f"{s.get('lan')} ({s.get('lan_doc')})" for s in subs if s.get("lan")
                    ]
                    chosen = _select_best_subtitle(subs, preferred_lang=norm_lang or None)
                    if chosen and chosen.get("subtitle_url"):
                        sub_url = str(chosen["subtitle_url"]).strip()
                        if sub_url.startswith("//"):
                            sub_url = "https:" + sub_url
                        safe_host = ""
                        try:
                            sub_url = validate_bilibili_url(
                                sub_url, allowed_domains=ALLOWED_SUBTITLE_DOMAINS
                            )
                            safe_host = (urlparse(sub_url).hostname or "").strip().lower()
                            sub_resp = await fetch_checked_bilibili_url(
                                sub_url, allowed_domains=ALLOWED_SUBTITLE_DOMAINS, timeout=15.0
                            )
                            sub_resp.raise_for_status()
                        except ValueError:
                            sub_fetch_failed = True
                            sub_note = "Subtitle fetch blocked: disallowed subtitle URL"
                        except httpx.HTTPStatusError as exc:
                            sub_fetch_failed = True
                            st_code = exc.response.status_code if exc.response is not None else "unknown"
                            host_part = f" ({safe_host})" if safe_host else ""
                            sub_note = f"Subtitle fetch failed: HTTP {st_code}{host_part}"
                        except Exception as exc:
                            sub_fetch_failed = True
                            host_part = f" ({safe_host})" if safe_host else ""
                            sub_note = f"Subtitle fetch failed: {summarize_exception(exc)}{host_part}"
                        else:
                            try:
                                sub_payload = sub_resp.json()
                            except ValueError:
                                sub_fetch_failed = True
                                host_part = f" ({safe_host})" if safe_host else ""
                                sub_note = f"Subtitle fetch failed: invalid subtitle JSON{host_part}"
                            else:
                                if not isinstance(sub_payload, dict):
                                    sub_fetch_failed = True
                                    host_part = f" ({safe_host})" if safe_host else ""
                                    sub_note = f"Subtitle fetch failed: invalid subtitle payload{host_part}"
                                elif "code" in sub_payload and sub_payload.get("code") != 0:
                                    sub_fetch_failed = True
                                    sub_note = (
                                        f"Subtitle fetch failed: subtitle API error (code={sub_payload.get('code')})"
                                    )
                                elif not isinstance(sub_payload.get("body"), list):
                                    sub_fetch_failed = True
                                    host_part = f" ({safe_host})" if safe_host else ""
                                    sub_note = f"Subtitle fetch failed: missing subtitle body{host_part}"
                                else:
                                    for item in sub_payload["body"]:
                                        if not isinstance(item, dict):
                                            continue
                                        text = str(item.get("content") or "").strip()
                                        if text:
                                            cues_out.append(
                                                {
                                                    "start": float(item.get("from") or 0.0),
                                                    "end": float(item.get("to") or 0.0),
                                                    "text": text,
                                                }
                                            )
                                    sub_src = f"{chosen.get('lan')} ({chosen.get('lan_doc')})"
                    elif not state.is_logged_in:
                        sub_note = (
                            "No anonymous subtitles returned. Bilibili restricts AI subtitles (ai-zh) "
                            "to logged-in accounts — run bili_login(action='start') once to unlock."
                        )
                    else:
                        sub_note = (
                            "This video has no CC or AI subtitles on Bilibili. Use bili_media(mode='audio') "
                            "to download a lightweight audio track for direct listening."
                        )
                except Exception as exc:
                    sub_fetch_failed = True
                    sub_note = f"Subtitle fetch failed: {summarize_exception(exc)}"
                return chaps, cues_out, sub_src, sub_tracks, sub_note, sub_fetch_failed

            async def _fetch_ai_summary() -> dict[str, Any] | None:
                try:
                    ai_res = await self._wbi_get(
                        client,
                        "https://api.bilibili.com/x/web-interface/view/conclusion/get",
                        {"bvid": bvid, "cid": cid, "up_mid": owner_mid},
                    )
                    ai_data = ai_res.get("data") or {}
                    if ai_res.get("code") == 0 and ai_data.get("code") == 0:
                        mr = ai_data.get("model_result") or {}
                        summary_text = str(mr.get("summary") or "").strip()
                        outlines: list[dict[str, Any]] = []
                        for sec_item in mr.get("outline") or []:
                            pts = [
                                {
                                    "time": format_timestamp(float(pt.get("timestamp") or 0)),
                                    "content": str(pt.get("content") or "").strip(),
                                }
                                for pt in (sec_item.get("part_outline") or [])
                                if str(pt.get("content") or "").strip()
                            ]
                            outlines.append(
                                {
                                    "title": str(sec_item.get("title") or "").strip(),
                                    "time": format_timestamp(float(sec_item.get("timestamp") or 0)),
                                    "points": pts,
                                }
                            )
                        if summary_text or outlines:
                            return {"summary": summary_text, "outline": outlines}
                except Exception:
                    return None
                return None

            (
                chapters,
                cues_raw,
                subtitle_source,
                subtitle_tracks,
                subtitle_note,
                subtitle_fetch_failed,
            ), ai_summary = await asyncio.gather(_fetch_player_and_subs(), _fetch_ai_summary())

            # Auto-hydrate from permanent local ASR cache when Bilibili has no official/AI subtitles
            if not cues_raw:
                asr_cached = self._read_asr_cache(bvid, part_idx + 1)
                if asr_cached:
                    cues_raw = list(asr_cached["cues"])
                    subtitle_source = f"local_asr:{asr_cached.get('backend', 'local')}"
                    subtitle_note = ""

            raw_desc = str(v.get("desc") or "").strip()
            if len(raw_desc) > _MAX_DESC_CHARS:
                raw_desc = raw_desc[:_MAX_DESC_CHARS] + "...(truncated)"

            stat = v.get("stat") or {}
            owner = v.get("owner") or {}
            season_raw = extract_season_from_view(v)
            ugc_season_brief = (
                {
                    "season_id": season_raw["season_id"],
                    "title": season_raw["title"],
                    "total_items": season_raw["total_items"],
                }
                if season_raw
                else None
            )
            bundle = {
                "content_type": "video",
                "bvid": bvid,
                "aid": aid,
                "cid": cid,
                "url": f"https://www.bilibili.com/video/{bvid}/?p={part_idx + 1}",
                "title": str(v.get("title") or ""),
                "uploader": str(owner.get("name") or ""),
                "uploader_mid": int(owner.get("mid") or 0),
                "pubdate": _fmt_unix(v.get("pubdate")),
                "duration_sec": part_duration,
                "duration_text": format_timestamp(part_duration),
                "part": part_idx + 1,
                "total_parts": len(pages_raw) or 1,
                "part_title": str(selected_part.get("part") or ""),
                "pages": [
                    {
                        "page": int(p.get("page") or idx + 1),
                        "part": str(p.get("part") or ""),
                        "duration": format_timestamp(float(p.get("duration") or 0)),
                    }
                    for idx, p in enumerate(pages_raw[:30])
                ],
                "ugc_season": ugc_season_brief,
                "tags": _extract_video_tags(v),
                "desc": raw_desc,
                "stats": {
                    "view": int(stat.get("view") or 0),
                    "like": int(stat.get("like") or 0),
                    "coin": int(stat.get("coin") or 0),
                    "favorite": int(stat.get("favorite") or 0),
                    "share": int(stat.get("share") or 0),
                    "reply": int(stat.get("reply") or 0),
                    "danmaku": int(stat.get("danmaku") or 0),
                },
                "chapters": chapters,
                "ai_summary": ai_summary,
                "subtitle_source": subtitle_source,
                "subtitle_tracks": subtitle_tracks,
                "subtitle_note": subtitle_note,
                "cues": cues_raw,
                "logged_in": state.is_logged_in,
                "session_refresh": refresh_info,
            }
            if not subtitle_fetch_failed:
                self._write_cache(cache_id, bundle)
                try:
                    self.vault.index_video_bundle(bundle)
                except Exception:
                    pass
            return bundle

    async def extract_video(
        self,
        url_or_id: str,
        *,
        page: int | None = None,
        lang: str | None = None,
        overview: bool = False,
        cursor: int = 0,
        max_chars: int = 4500,
        at_time: str | int | float | None = None,
        window_sec: float = 30.0,
        query: str | None = None,
        refresh_cache: bool = False,
    ) -> dict[str, Any]:
        """Extract video metadata/transcript, or auto-route Bilibili dynamic/Opus, column article, or collection."""
        _normalize_subtitle_lang(lang)
        resolved = await resolve_any_target(url_or_id, page_override=page)

        if resolved.kind in ("opus", "article") and resolved.post is not None:
            post = await fetch_opus_post(
                self,
                resolved.post,
                max_chars=max_chars,
                include_comments=True,
                refresh_cache=refresh_cache,
            )
            post["untrusted_content"] = True
            try:
                self.vault.index_post(post)
            except Exception:
                pass
            return post

        if resolved.kind == "space" and resolved.space is not None:
            return await fetch_space_radar(self, resolved.space.mid)

        if resolved.kind == "bangumi" and resolved.bangumi is not None:
            return await fetch_bangumi_readonly(
                self, resolved.bangumi.kind, resolved.bangumi.target_id
            )

        if resolved.kind in ("season", "series"):
            if query and query.strip():
                return await search_series_transcripts(self, resolved.resolved_url or url_or_id, query)
            return await fetch_series_outline(self, resolved.resolved_url or url_or_id)

        bundle = await self.fetch_video_bundle(
            resolved.resolved_url or url_or_id,
            page=page,
            lang=lang,
            refresh_cache=refresh_cache,
        )
        cues = [
            SubtitleCue(start=c["start"], end=c["end"], text=c["text"])
            for c in bundle.get("cues") or []
        ]
        at_sec = parse_timestamp(at_time) if at_time is not None else None
        transcript_slice = slice_transcript(
            cues,
            overview=overview,
            cursor=cursor,
            max_chars=max_chars,
            at_sec=at_sec,
            window_sec=window_sec,
            query=query,
        )

        if cursor > 0 and not overview and not query and at_sec is None:
            # Slim continuation envelope avoids re-sending heavy metadata on follow-up pages
            return {
                "content_type": "video",
                "bvid": bundle.get("bvid"),
                "title": bundle.get("title"),
                "part": bundle.get("part"),
                "total_parts": bundle.get("total_parts"),
                "url": bundle.get("url"),
                "subtitle_source": bundle.get("subtitle_source"),
                "untrusted_content": True,
                "metadata_omitted": "cursor>0",
                "transcript": transcript_slice,
            }

        out = {k: v for k, v in bundle.items() if k != "cues"}
        out.setdefault("content_type", "video")
        out["untrusted_content"] = True
        out["transcript"] = transcript_slice
        if (
            not overview
            and not query
            and at_sec is None
            and cursor == 0
            and int(bundle.get("duration_sec") or 0) >= 1800
            and (transcript_slice.get("next_cursor") is not None or transcript_slice.get("truncated"))
        ):
            out["token_saving_tip"] = (
                "Long video (>=30m): call with overview=True for outline first, or query/at_time to expand target sections."
            )
        return out

    async def extract_series(
        self,
        url_or_id: str,
        *,
        mode: str = "outline",
        query: str | None = None,
        start_index: int = 1,
        max_items: int = 25,
        output_dir: str | Path | None = None,
        include_comments: bool = False,
        incremental: bool = True,
        with_slides: bool = False,
        with_peaks: bool = False,
        anki_csv: bool = False,
    ) -> dict[str, Any]:
        """Inspect a multi-part video or collection, search transcripts across parts, or batch-export Obsidian notes."""
        m = mode.strip().lower()
        if m == "search" or (query and query.strip() and m == "outline"):
            return await search_series_transcripts(
                self,
                url_or_id,
                query or "",
                start_index=start_index,
                max_items=max_items,
            )
        if m == "export_notes":
            dest = Path(output_dir) if output_dir else None
            return await _export_series_notes(
                self,
                url_or_id,
                output_dir=dest,
                start_index=start_index,
                max_items=max_items,
                include_comments=include_comments,
                incremental=incremental,
                with_slides=with_slides,
                with_peaks=with_peaks,
                anki_csv=anki_csv,
            )
        if m == "outline":
            return await fetch_series_outline(self, url_or_id)
        raise ValueError(
            f"Unsupported series mode: {mode!r}. Use 'outline', 'search', or 'export_notes'."
        )

    async def export_series_notes(
        self,
        url_or_id: str,
        *,
        output_dir: Path | None = None,
        start_index: int = 1,
        max_items: int = 25,
        include_comments: bool = False,
        incremental: bool = True,
        with_slides: bool = False,
        with_peaks: bool = False,
        anki_csv: bool = False,
    ) -> dict[str, Any]:
        """Batch-export a multi-part video or collection to Obsidian-linked Markdown notes."""
        return await _export_series_notes(
            self,
            url_or_id,
            output_dir=output_dir,
            start_index=start_index,
            max_items=max_items,
            include_comments=include_comments,
            incremental=incremental,
            with_slides=with_slides,
            with_peaks=with_peaks,
            anki_csv=anki_csv,
        )

    async def fetch_comments_by_oid(
        self,
        oid: int,
        *,
        reply_type: int = 1,
        sort: str = "hot",
        limit: int = 20,
        include_replies: bool = True,
        replies_per_comment: int = 3,
        meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Fetch pinned, hot, or latest comments + nested replies by `(oid, reply_type)`."""
        state, _ = await self.auth.ensure_fresh_session()
        mode = 2 if sort.lower() in ("latest", "time", "new") else 3
        limit = max(1, min(limit, 50))

        def _format_reply(r: dict[str, Any], *, with_sub: bool) -> dict[str, Any]:
            member = r.get("member") or {}
            content = (r.get("content") or {}).get("message") or ""
            item: dict[str, Any] = {
                "rpid": int(r.get("rpid") or 0),
                "author": str(member.get("uname") or ""),
                "time": _fmt_unix(r.get("ctime")),
                "likes": int(r.get("like") or 0),
                "reply_count": int(r.get("rcount") or 0),
                "content": str(content).strip(),
            }
            if with_sub:
                subs = r.get("replies") or []
                item["top_replies"] = [
                    _format_reply(sub, with_sub=False)
                    for sub in subs[:replies_per_comment]
                ]
            return item

        async with await self._build_authed_client(state, timeout=20.0) as client:
            pinned: list[dict[str, Any]] = []
            comments: list[dict[str, Any]] = []
            seen_rpids: set[int] = set()
            next_offset = ""
            max_pages = 3

            for page_idx in range(max_pages):
                params: dict[str, Any] = {
                    "oid": oid,
                    "type": reply_type,
                    "mode": mode,
                    "pagination_str": json.dumps({"offset": next_offset}, separators=(",", ":")),
                    "plat": 1,
                    "seek_rpid": "",
                    "web_location": "1315875",
                }
                res = await self._wbi_get(
                    client, "https://api.bilibili.com/x/v2/reply/wbi/main", params
                )
                if res.get("code") != 0 and page_idx == 0:
                    fb = await client.get(
                        "https://api.bilibili.com/x/v2/reply",
                        params={
                            "type": reply_type,
                            "oid": oid,
                            "sort": 0 if mode == 2 else 2,
                            "ps": min(limit, 20),
                            "pn": 1,
                        },
                    )
                    fb.raise_for_status()
                    res = fb.json()

                if res.get("code") != 0:
                    if page_idx == 0:
                        raise RuntimeError(
                            f"Bilibili comments API error (code={res.get('code')}): {res.get('message')}"
                        )
                    break

                data = res.get("data") or {}
                if page_idx == 0:
                    top_replies_raw = (data.get("top_replies") or []) or (
                        [data["upper"]["top"]] if (data.get("upper") or {}).get("top") else []
                    )
                    pinned = [
                        _format_reply(r, with_sub=include_replies)
                        for r in top_replies_raw
                        if r
                    ]

                raw_list = data.get("replies") or []
                if not raw_list:
                    break

                for r in raw_list:
                    rpid = int(r.get("rpid") or 0)
                    if rpid and rpid in seen_rpids:
                        continue
                    seen_rpids.add(rpid)
                    comments.append(_format_reply(r, with_sub=include_replies))
                    if len(comments) >= limit:
                        break

                if len(comments) >= limit:
                    break

                cursor_info = data.get("cursor") or {}
                if cursor_info.get("is_end"):
                    break
                next_offset = str(
                    (cursor_info.get("pagination_reply") or {}).get("next_offset") or ""
                )
                if not next_offset:
                    break

            if include_replies and replies_per_comment > 0:
                targets = [
                    c
                    for c in (pinned + comments)
                    if c.get("reply_count", 0) > 0 and not c.get("top_replies")
                ][:8]

                async def _hydrate_sub(item: dict[str, Any]) -> None:
                    try:
                        sub_resp = await client.get(
                            "https://api.bilibili.com/x/v2/reply/reply",
                            params={
                                "type": reply_type,
                                "oid": oid,
                                "root": item["rpid"],
                                "ps": replies_per_comment,
                                "pn": 1,
                            },
                        )
                        sub_json = sub_resp.json()
                        if sub_json.get("code") == 0:
                            subs = (sub_json.get("data") or {}).get("replies") or []
                            item["top_replies"] = [
                                _format_reply(s, with_sub=False)
                                for s in subs[:replies_per_comment]
                            ]
                    except Exception:
                        pass

                if targets:
                    await asyncio.gather(*(_hydrate_sub(t) for t in targets))

            from agy_bili.errata import extract_comment_radar

            radar = extract_comment_radar(pinned, comments, max_items=6)
            extra = meta or {}
            res_payload: dict[str, Any] = {
                **extra,
                "untrusted_content": True,
                "oid": oid,
                "reply_type": reply_type,
                "sort": "latest" if mode == 2 else "hot",
                "logged_in": state.is_logged_in,
                "returned_count": len(comments),
                "pinned": pinned,
                "comments": comments,
                "note": (
                    ""
                    if state.is_logged_in
                    else "Anonymous mode may return fewer or older comments. Run bili_login for full latest comments."
                ),
            }
            if radar:
                res_payload["radar"] = radar
            return res_payload

    async def fetch_comments(
        self,
        url_or_id: str,
        *,
        sort: str = "hot",
        limit: int = 20,
        include_replies: bool = True,
        replies_per_comment: int = 3,
    ) -> dict[str, Any]:
        """Fetch pinned, hot, or latest comments + nested replies for a video, dynamic/Opus, or column article."""
        resolved = await resolve_any_target(url_or_id)

        if resolved.kind in ("opus", "article") and resolved.post is not None:
            post = await fetch_opus_post(
                self, resolved.post, include_comments=False
            )
            oid = int(post.get("comment_oid") or 0)
            rtype = int(post.get("comment_type") or 17)
            if not oid:
                raise RuntimeError(f"Could not determine comment OID for {url_or_id!r}")
            return await self.fetch_comments_by_oid(
                oid,
                reply_type=rtype,
                sort=sort,
                limit=limit,
                include_replies=include_replies,
                replies_per_comment=replies_per_comment,
                meta={
                    "post_id": post.get("post_id", ""),
                    "title": post.get("title") or post.get("content", "")[:40],
                    "total_reply_count": int((post.get("stats") or {}).get("comment") or 0),
                },
            )

        bundle = await self.fetch_video_bundle(resolved.resolved_url or url_or_id)
        return await self.fetch_comments_by_oid(
            int(bundle["aid"]),
            reply_type=1,
            sort=sort,
            limit=limit,
            include_replies=include_replies,
            replies_per_comment=replies_per_comment,
            meta={
                "bvid": bundle["bvid"],
                "title": bundle["title"],
                "total_reply_count": bundle["stats"]["reply"],
            },
        )

    async def _fetch_danmaku_entries(self, cid: int) -> list[tuple[float, str]]:
        """Download and parse raw danmaku XML entries for a video cid."""
        state = self.auth.load_state()
        async with self.auth.build_client(state, timeout=15.0) as client:
            resp = await client.get(f"https://comment.bilibili.com/{cid}.xml")
            resp.raise_for_status()
        return parse_danmaku_xml(resp.content)

    async def fetch_danmaku(
        self, url_or_id: str, *, page: int | None = None, limit: int = 80
    ) -> dict[str, Any]:
        """Fetch and evenly sample on-screen danmaku for a video part."""
        bundle = await self.fetch_video_bundle(url_or_id, page=page)
        cid = int(bundle["cid"])
        entries = await self._fetch_danmaku_entries(cid)

        total = len(entries)
        limit = max(1, min(limit, 200))
        if total > limit:
            step = (total - 1) / float(limit - 1)
            sampled = [entries[int(round(i * step))] for i in range(limit)]
        else:
            sampled = entries

        return {
            "untrusted_content": True,
            "bvid": bundle["bvid"],
            "part": bundle["part"],
            "total_danmaku": total,
            "sampled_count": len(sampled),
            "danmaku": [f"[{format_timestamp(sec)}] {txt}" for sec, txt in sampled],
        }

    async def _get_play_streams(
        self, client: httpx.AsyncClient, bvid: str, cid: int
    ) -> tuple[str | None, str | None]:
        """Fetch lightweight DASH video URL and audio URL via WBI playurl API."""
        res = await self._wbi_get(
            client,
            "https://api.bilibili.com/x/player/wbi/playurl",
            {"bvid": bvid, "cid": cid, "qn": 64, "fnval": 16, "fourk": 0},
        )
        if res.get("code") != 0:
            raise RuntimeError(
                f"Bilibili playurl API error (code={res.get('code')}): {res.get('message')}"
            )
        data = res.get("data") or {}
        dash = data.get("dash") or {}

        video_url: str | None = None
        audio_url: str | None = None

        videos = dash.get("video") or []
        if videos:
            # Pick a crisp but bandwidth-friendly stream (prefer 720p/480p avc1/hevc)
            videos_sorted = sorted(
                videos,
                key=lambda v: (
                    abs(int(v.get("height") or 720) - 720),
                    int(v.get("bandwidth") or 0),
                ),
            )
            video_url = videos_sorted[0].get("baseUrl") or videos_sorted[0].get("base_url")

        audios = dash.get("audio") or []
        if audios:
            audios_sorted = sorted(audios, key=lambda a: int(a.get("bandwidth") or 0))
            audio_url = audios_sorted[0].get("baseUrl") or audios_sorted[0].get("base_url")

        if not video_url and data.get("durl"):
            video_url = data["durl"][0].get("url")

        return video_url, audio_url

    async def extract_media(
        self,
        url_or_id: str,
        *,
        mode: str = "frames",
        timestamps: list[str | int | float] | None = None,
        start_time: str | int | float | None = None,
        duration_sec: float = 30.0,
        count: int = 6,
        page: int | None = None,
        transcribe: str | None = None,
    ) -> dict[str, Any]:
        """Extract keyframes, patch-aligned slides/peaks/storyboard grids, audio/podcast (.m4a), or clips (.mp4)."""
        want_asr = (transcribe or "").strip().lower() in ("local", "auto", "whisper")

        # Ultra-fast zero-HTTP / zero-bundle / zero-FFmpeg path for cached local ASR
        if mode in ("audio", "podcast") and want_asr and start_time is None and not _is_shortlink(url_or_id):
            direct = parse_video_id_sync(url_or_id, page_override=page)
            if direct.bvid:
                asr_hit = self._read_asr_cache(direct.bvid, direct.page)
                if asr_hit and not asr_hit.get("partial") and asr_hit.get("cues"):
                    cached_cues = [
                        SubtitleCue(start=c["start"], end=c["end"], text=c["text"])
                        for c in asr_hit["cues"]
                    ]
                    out_dir_fast = self.media_dir / f"{direct.bvid}_p{direct.page}"
                    existing_audio = out_dir_fast / (
                        "podcast_full.m4a" if mode == "podcast" else "audio_full.m4a"
                    )
                    return {
                        "bvid": direct.bvid,
                        "mode": mode,
                        "path": str(existing_audio) if existing_audio.is_file() else "",
                        "asr_cache_hit": True,
                        "local_asr": {
                            "ok": True,
                            "backend": str(asr_hit.get("backend") or "local_asr"),
                            "cue_count": len(cached_cues),
                            "cached": True,
                        },
                        "transcript": slice_transcript(cached_cues, max_chars=4500),
                        "hint": "Loaded permanently cached local ASR transcript (zero FFmpeg/re-transcription).",
                    }

        bundle = await self.fetch_video_bundle(url_or_id, page=page)
        bvid = str(bundle["bvid"])
        cid = int(bundle["cid"])
        part_num = int(bundle["part"])
        out_dir = self.media_dir / f"{bvid}_p{part_num}"

        # Fallback cached ASR hit (for shortlinks / av IDs resolved via fetch_video_bundle)
        if mode in ("audio", "podcast") and want_asr and start_time is None:
            asr_hit = self._read_asr_cache(bvid, part_num)
            if asr_hit and not asr_hit.get("partial") and asr_hit.get("cues"):
                cached_cues = [
                    SubtitleCue(start=c["start"], end=c["end"], text=c["text"])
                    for c in asr_hit["cues"]
                ]
                existing_audio = out_dir / ("podcast_full.m4a" if mode == "podcast" else "audio_full.m4a")
                return {
                    "bvid": bvid,
                    "mode": mode,
                    "path": str(existing_audio) if existing_audio.is_file() else "",
                    "asr_cache_hit": True,
                    "local_asr": {
                        "ok": True,
                        "backend": str(asr_hit.get("backend") or "local_asr"),
                        "cue_count": len(cached_cues),
                        "cached": True,
                    },
                    "transcript": slice_transcript(cached_cues, max_chars=4500),
                    "hint": "Loaded permanently cached local ASR transcript (zero FFmpeg/re-transcription).",
                }

        # Zero-HTTP / zero-FFmpeg fast path when the exact audio/podcast segment is already cached on disk
        if mode in ("audio", "podcast"):
            start_s_pre = parse_timestamp(start_time) if start_time is not None else 0.0
            max_seg_pre = 1800.0 if mode == "podcast" else 600.0
            seg_dur_pre = min(duration_sec, max_seg_pre) if (start_time is not None and duration_sec > 0) else 0.0
            tag_pre = (
                f"{mode}_{int(round(start_s_pre))}s_{int(round(seg_dur_pre))}s"
                if start_time is not None
                else f"{mode}_full"
            )
            cached_m4a = out_dir / f"{tag_pre}.m4a"
            if cached_m4a.is_file() and cached_m4a.stat().st_size > 0:
                audio_res_fast: dict[str, Any] = {
                    "bvid": bvid,
                    "mode": mode,
                    "audio_codec_mode": "cached_file",
                    "path": str(cached_m4a),
                    "bytes": cached_m4a.stat().st_size,
                    "hint": "Listen directly via read_file(Path=..., AudioOptions=...) without needing local Whisper.",
                }
                if want_asr:
                    from agy_bili.asr_fallback import transcribe_audio_local

                    asr = await asyncio.to_thread(transcribe_audio_local, cached_m4a, offset_sec=start_s_pre)
                    audio_res_fast["local_asr"] = {
                        "ok": asr["ok"],
                        "backend": asr["backend"],
                        "cue_count": len(asr.get("cues") or []),
                        "message": asr.get("message", ""),
                    }
                    if asr["ok"] and asr.get("cues"):
                        cues_fast = [
                            SubtitleCue(start=c["start"], end=c["end"], text=c["text"])
                            for c in asr["cues"]
                        ]
                        audio_res_fast["transcript"] = slice_transcript(cues_fast, max_chars=4500)
                        self._write_asr_cache(
                            bvid,
                            part_num,
                            backend=str(asr["backend"]),
                            language=str(asr.get("language") or "auto"),
                            cues=asr["cues"],
                            partial=(start_time is not None),
                        )
                        audio_res_fast["asr_cached"] = True
                        bundle_copy = dict(bundle)
                        bundle_copy["cues"] = asr["cues"]
                        bundle_copy["subtitle_source"] = f"local_asr:{asr['backend']}"
                        try:
                            self.vault.index_video_bundle(bundle_copy)
                        except Exception:
                            pass
                return audio_res_fast

        ffmpeg_bin = _find_ffmpeg()
        if not ffmpeg_bin:
            raise RuntimeError(
                "FFmpeg was not found on PATH. Install FFmpeg to use frame/audio/clip extraction."
            )

        state, _ = await self.auth.ensure_fresh_session()

        async with self.auth.build_client(state, timeout=20.0) as client:
            video_url, audio_url = await self._get_play_streams(client, bvid, cid)

        if video_url:
            video_url = validate_media_stream_url(video_url)
        if audio_url:
            audio_url = validate_media_stream_url(audio_url)

        cookie_line = f"Cookie: {state.cookie_header()}\r\n" if state.cookies else ""
        ff_headers = (
            f"Referer: https://www.bilibili.com/\r\n"
            f"User-Agent: {DEFAULT_USER_AGENT}\r\n"
            f"{cookie_line}"
        )

        out_dir.mkdir(parents=True, exist_ok=True)

        proxy_cfg = get_proxy_settings()
        ff_env = dict(os.environ)
        if proxy_cfg["mode"] == "direct":
            for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
                ff_env.pop(k, None)
        elif proxy_cfg["proxy"]:
            ff_env["http_proxy"] = str(proxy_cfg["proxy"])
            ff_env["https_proxy"] = str(proxy_cfg["proxy"])

        ff_base = [
            ffmpeg_bin,
            "-y",
            "-loglevel",
            "error",
            "-protocol_whitelist",
            FFMPEG_PROTOCOL_WHITELIST,
        ]

        if mode == "frames":
            if not video_url:
                raise RuntimeError("No playable video stream returned by Bilibili playurl API.")
            ts_list = [parse_timestamp(t) for t in (timestamps or [5.0])][:8]
            frames: list[dict[str, Any]] = []
            for sec in ts_list:
                out_jpg = out_dir / f"frame_{int(round(sec))}s.jpg"
                cmd = [
                    *ff_base,
                    "-headers",
                    ff_headers,
                    "-ss",
                    f"{sec:.2f}",
                    "-i",
                    video_url,
                    "-frames:v",
                    "1",
                    "-vf",
                    "scale='min(1280,iw)':-2",
                    "-q:v",
                    "3",
                    str(out_jpg),
                ]
                proc = await asyncio.to_thread(
                    _run_ffmpeg_sync,
                    cmd,
                    timeout=45,
                    env=ff_env,
                    context=f"frame capture at {sec}s",
                )
                if proc.returncode != 0 or not out_jpg.is_file():
                    cat = _summarize_ffmpeg_failure(proc.stderr)
                    raise RuntimeError(
                        f"FFmpeg frame capture failed at {sec}s (exit={proc.returncode}, category={cat})."
                    )
                frames.append(
                    {
                        "seconds": sec,
                        "time": format_timestamp(sec),
                        "path": str(out_jpg),
                        "bytes": out_jpg.stat().st_size,
                    }
                )
            return {
                "bvid": bvid,
                "mode": "frames",
                "frames": frames,
                "hint": "Inspect any saved frame using read_file(Path=...) with ImageOptions.",
            }

        if mode in ("audio", "podcast"):
            start_s = parse_timestamp(start_time) if start_time is not None else 0.0
            stream_url = audio_url or video_url
            if not stream_url:
                raise RuntimeError("No audio stream returned by Bilibili playurl API.")
            is_podcast = mode == "podcast"
            max_seg = 1800.0 if is_podcast else 600.0
            seg_dur = min(duration_sec, max_seg) if (start_time is not None and duration_sec > 0) else 0.0
            tag = (
                f"{mode}_{int(round(start_s))}s_{int(round(seg_dur))}s"
                if start_time is not None
                else f"{mode}_full"
            )
            out_m4a = out_dir / f"{tag}.m4a"

            codec_mode = "speech_32k_16khz" if is_podcast else "aac_64k"
            if out_m4a.is_file() and out_m4a.stat().st_size > 0:
                codec_mode = "cached_file"
            else:
                base_in_args = [*ff_base, "-headers", ff_headers]
                if start_time is not None:
                    base_in_args += ["-ss", f"{start_s:.2f}"]
                base_in_args += ["-i", stream_url]
                if seg_dur > 0:
                    base_in_args += ["-t", f"{seg_dur:.2f}"]

                if is_podcast:
                    cmd = [
                        *base_in_args,
                        "-vn",
                        "-ac",
                        "1",
                        "-ar",
                        "16000",
                        "-c:a",
                        "aac",
                        "-b:a",
                        "32k",
                        "-movflags",
                        "+faststart",
                        str(out_m4a),
                    ]
                    proc = await asyncio.to_thread(
                        _run_ffmpeg_sync,
                        cmd,
                        timeout=240,
                        env=ff_env,
                        context="podcast extraction",
                    )
                elif audio_url is not None:
                    # Fast path: zero-reencode stream copy directly from Bilibili DASH AAC audio
                    copy_cmd = [
                        *base_in_args,
                        "-vn",
                        "-c:a",
                        "copy",
                        "-movflags",
                        "+faststart",
                        str(out_m4a),
                    ]
                    proc = await asyncio.to_thread(
                        _run_ffmpeg_sync,
                        copy_cmd,
                        timeout=180,
                        env=ff_env,
                        context="audio stream copy",
                    )
                    if proc.returncode == 0 and out_m4a.is_file() and out_m4a.stat().st_size > 0:
                        codec_mode = "stream_copy"
                    else:
                        fallback_cmd = [*base_in_args, "-vn", "-c:a", "aac", "-b:a", "64k", str(out_m4a)]
                        proc = await asyncio.to_thread(
                            _run_ffmpeg_sync,
                            fallback_cmd,
                            timeout=180,
                            env=ff_env,
                            context="audio extraction",
                        )
                else:
                    fallback_cmd = [*base_in_args, "-vn", "-c:a", "aac", "-b:a", "64k", str(out_m4a)]
                    proc = await asyncio.to_thread(
                        _run_ffmpeg_sync,
                        fallback_cmd,
                        timeout=180,
                        env=ff_env,
                        context="audio extraction",
                    )

                if proc.returncode != 0 or not out_m4a.is_file():
                    cat = _summarize_ffmpeg_failure(proc.stderr)
                    raise RuntimeError(
                        f"FFmpeg audio extraction failed (exit={proc.returncode}, category={cat})."
                    )
            audio_res: dict[str, Any] = {
                "bvid": bvid,
                "mode": mode,
                "audio_codec_mode": codec_mode,
                "path": str(out_m4a),
                "bytes": out_m4a.stat().st_size,
                "hint": "Listen directly via read_file(Path=..., AudioOptions=...) without needing local Whisper.",
            }
            if want_asr:
                from agy_bili.asr_fallback import transcribe_audio_local

                asr = await asyncio.to_thread(transcribe_audio_local, out_m4a, offset_sec=start_s)
                audio_res["local_asr"] = {
                    "ok": asr["ok"],
                    "backend": asr["backend"],
                    "cue_count": len(asr.get("cues") or []),
                    "message": asr.get("message", ""),
                }
                if asr["ok"] and asr.get("cues"):
                    cues = [
                        SubtitleCue(start=c["start"], end=c["end"], text=c["text"])
                        for c in asr["cues"]
                    ]
                    audio_res["transcript"] = slice_transcript(cues, max_chars=4500)
                    self._write_asr_cache(
                        bvid,
                        part_num,
                        backend=str(asr["backend"]),
                        language=str(asr.get("language") or "auto"),
                        cues=asr["cues"],
                        partial=(start_time is not None),
                    )
                    audio_res["asr_cached"] = True
                    bundle_copy = dict(bundle)
                    bundle_copy["cues"] = asr["cues"]
                    bundle_copy["subtitle_source"] = f"local_asr:{asr['backend']}"
                    try:
                        self.vault.index_video_bundle(bundle_copy)
                    except Exception:
                        pass
            return audio_res

        if mode == "clip":
            if not video_url:
                raise RuntimeError("No video stream returned by Bilibili playurl API.")
            start_s = parse_timestamp(start_time) if start_time is not None else 0.0
            dur_s = max(3.0, min(float(duration_sec), 120.0))
            out_mp4 = out_dir / f"clip_{int(round(start_s))}s_{int(round(dur_s))}s.mp4"
            cmd = [
                *ff_base,
                "-headers",
                ff_headers,
                "-ss",
                f"{start_s:.2f}",
                "-t",
                f"{dur_s:.2f}",
                "-i",
                video_url,
            ]
            if audio_url:
                cmd += [
                    "-headers",
                    ff_headers,
                    "-ss",
                    f"{start_s:.2f}",
                    "-t",
                    f"{dur_s:.2f}",
                    "-i",
                    audio_url,
                    "-map",
                    "0:v:0",
                    "-map",
                    "1:a:0",
                ]
            cmd += [
                "-vf",
                "scale='min(960,iw)':-2",
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-crf",
                "28",
                "-c:a",
                "aac",
                "-b:a",
                "64k",
                "-movflags",
                "+faststart",
                str(out_mp4),
            ]
            proc = await asyncio.to_thread(
                _run_ffmpeg_sync,
                cmd,
                timeout=180,
                env=ff_env,
                context="clip extraction",
            )
            if proc.returncode != 0 or not out_mp4.is_file():
                cat = _summarize_ffmpeg_failure(proc.stderr)
                raise RuntimeError(
                    f"FFmpeg clip extraction failed (exit={proc.returncode}, category={cat})."
                )
            return {
                "bvid": bvid,
                "mode": "clip",
                "start_time": format_timestamp(start_s),
                "duration_sec": dur_s,
                "path": str(out_mp4),
                "bytes": out_mp4.stat().st_size,
                "hint": "Inspect this clip natively via read_file(Path=..., VideoOptions=...).",
            }

        if mode in ("storyboard", "peaks", "slides"):
            if not video_url:
                raise RuntimeError("No playable video stream returned by Bilibili playurl API.")
            tile_count = max(2, min(int(count), 9))
            total_dur = max(1.0, float(bundle.get("duration_sec") or 60.0))

            peaks_meta: list[dict[str, Any]] = []
            total_danmaku = 0
            win_start = 0.0
            if mode == "peaks":
                try:
                    dm_entries = await self._fetch_danmaku_entries(cid)
                except Exception:
                    dm_entries = []
                total_danmaku = len(dm_entries)
                peaks_meta = detect_danmaku_peaks(dm_entries, total_dur, count=tile_count)
                ts_list = [float(p["seconds"]) for p in peaks_meta]
            else:
                if start_time is not None:
                    win_start = min(parse_timestamp(start_time), max(0.0, total_dur - 1.0))
                    win_end = min(total_dur - 0.5, win_start + max(4.0, float(duration_sec)))
                else:
                    win_start = total_dur * 0.04 if total_dur > 20 else 0.5
                    win_end = (
                        total_dur * 0.96
                        if total_dur > 20
                        else max(win_start + 1.0, total_dur - 0.5)
                    )
                if win_end <= win_start:
                    win_end = min(total_dur, win_start + 1.0)
                # For slides mode, oversample via fast HTTP Range-Seek then deduplicate with dHash
                sample_n = min(max(tile_count * 2 + 4, 12), 18) if mode == "slides" else tile_count
                step = (win_end - win_start) / float(sample_n - 1) if sample_n > 1 else 0.0
                ts_list = [round(win_start + i * step, 2) for i in range(sample_n)]

            scale_w = 640 if mode in ("peaks", "slides") else 480
            ff_sem = asyncio.Semaphore(4)

            async def _capture_tile(idx: int, sec: float) -> tuple[int, float, Path] | None:
                tile_jpg = out_dir / f"_tile_{mode}_{idx}_{int(round(sec))}s.jpg"
                cmd = [
                    *ff_base,
                    "-headers",
                    ff_headers,
                    "-ss",
                    f"{sec:.2f}",
                    "-i",
                    video_url,
                    "-frames:v",
                    "1",
                    "-vf",
                    f"scale={scale_w}:-2",
                    "-q:v",
                    "4",
                    str(tile_jpg),
                ]
                async with ff_sem:
                    proc = await asyncio.to_thread(
                        _run_ffmpeg_sync,
                        cmd,
                        timeout=45,
                        env=ff_env,
                        context=f"{mode} tile capture at {sec}s",
                    )
                if proc.returncode == 0 and tile_jpg.is_file():
                    return (idx, sec, tile_jpg)
                return None

            raw_tiles = await asyncio.gather(
                *(_capture_tile(idx, sec) for idx, sec in enumerate(ts_list))
            )
            tile_paths = [t for t in raw_tiles if t is not None]
            tile_paths.sort(key=lambda item: item[0])

            if not tile_paths:
                raise RuntimeError(f"FFmpeg failed to capture any frames for mode={mode!r}.")

            from PIL import Image

            all_sheet_tiles: list[SheetTile] = []
            sheet_tiles: list[SheetTile] = []
            try:
                for orig_idx, sec, p in tile_paths:
                    with Image.open(p) as im:
                        rgb = im.convert("RGB")
                    if mode == "peaks" and orig_idx < len(peaks_meta):
                        pm = peaks_meta[orig_idx]
                        if pm["source"] == "danmaku_peak":
                            label = f"{format_timestamp(sec)} #{pm['rank']} ({pm['danmaku_count']}dm)"
                            accent = int(pm["rank"]) <= 2
                            prio = float(pm.get("score") or 0.0)
                        else:
                            label = format_timestamp(sec)
                            accent = False
                            prio = 0.0
                    else:
                        label = format_timestamp(sec)
                        accent = False
                        prio = 0.0
                    all_sheet_tiles.append(
                        SheetTile(seconds=sec, label=label, image=rgb, priority=prio, accent=accent)
                    )

                sampled_candidates = len(all_sheet_tiles)
                sheet_tiles = (
                    select_distinct_slide_tiles(all_sheet_tiles, target_count=tile_count)
                    if mode == "slides"
                    else list(all_sheet_tiles)
                )

                out_grid = (
                    out_dir / f"peaks_{len(sheet_tiles)}x.jpg"
                    if mode == "peaks"
                    else (
                        out_dir / f"slides_{int(round(win_start))}s_{len(sheet_tiles)}x.jpg"
                        if mode == "slides"
                        else out_dir / f"storyboard_{int(round(win_start))}s_{len(sheet_tiles)}x.jpg"
                    )
                )
                layout_mode = "weighted" if mode == "peaks" else "uniform"
                sheet_info = build_contact_sheet(
                    sheet_tiles, out_grid, layout=layout_mode
                )
            finally:
                for tile in all_sheet_tiles:
                    try:
                        tile.image.close()
                    except Exception:
                        pass
                for _, _, p in tile_paths:
                    try:
                        p.unlink()
                    except OSError:
                        pass

            result: dict[str, Any] = {
                "bvid": bvid,
                "mode": mode,
                "grid": sheet_info["grid"],
                "width": sheet_info["width"],
                "height": sheet_info["height"],
                "patch_aligned": sheet_info["patch_aligned"],
                "timestamps": [format_timestamp(t.seconds) for t in sheet_tiles],
                "path": sheet_info["path"],
                "bytes": sheet_info["bytes"],
                "hint": "Inspect this patch-aligned contact sheet via read_file(Path=...) before zooming in with mode='frames'.",
            }
            if mode == "slides":
                result["candidates_sampled"] = sampled_candidates
                result["distinct_slides"] = len(sheet_tiles)
                if bundle.get("cues"):
                    from agy_bili.study_pack import align_slides_with_transcript

                    anchors = align_slides_with_transcript(
                        [t.seconds for t in sheet_tiles],
                        bundle["cues"],
                        max_excerpt_chars=52,
                    )
                    compact_anchors = [
                        {"slide": a["slide"], "time": a["time"], "excerpt": a["excerpt"]}
                        for a in anchors
                        if a.get("excerpt")
                    ]
                    if compact_anchors:
                        result["slide_anchors"] = compact_anchors
            if mode == "peaks":
                captured_secs = {round(t.seconds, 2) for t in sheet_tiles}
                result["total_danmaku"] = total_danmaku
                result["peaks"] = [
                    p for p in peaks_meta if round(float(p["seconds"]), 2) in captured_secs
                ]
            return result

        raise ValueError(
            f"Unsupported media mode: {mode!r}. Use 'frames', 'storyboard', 'peaks', 'slides', 'audio', 'podcast', or 'clip'."
        )

    async def search_videos(
        self,
        keyword: str,
        *,
        sort: str = "relevance",
        limit: int = 10,
        page: int = 1,
    ) -> dict[str, Any]:
        """Search Bilibili videos via WBI-signed search API."""
        order_map = {
            "relevance": "totalrank",
            "totalrank": "totalrank",
            "latest": "pubdate",
            "pubdate": "pubdate",
            "views": "click",
            "click": "click",
            "danmaku": "dm",
            "dm": "dm",
            "favorites": "stow",
            "stow": "stow",
        }
        order = order_map.get(sort.strip().lower(), "totalrank")
        limit = max(1, min(int(limit), 30))
        page = max(1, int(page))

        state, _ = await self.auth.ensure_fresh_session()
        async with await self._build_authed_client(state, timeout=20.0) as client:
            res = await self._wbi_get(
                client,
                "https://api.bilibili.com/x/web-interface/wbi/search/type",
                {
                    "search_type": "video",
                    "keyword": keyword.strip(),
                    "order": order,
                    "page": page,
                    "page_size": limit,
                },
            )
            if res.get("code") != 0:
                raise RuntimeError(
                    f"Bilibili search API error (code={res.get('code')}): {res.get('message')}"
                )
            data = res.get("data") or {}
            raw_items = data.get("result") or []
            results: list[dict[str, Any]] = []
            for item in raw_items[:limit]:
                bvid = str(item.get("bvid") or "")
                desc = strip_html_tags(str(item.get("description") or ""))
                if len(desc) > 220:
                    desc = desc[:220] + "..."
                results.append(
                    {
                        "bvid": bvid,
                        "url": f"https://www.bilibili.com/video/{bvid}/" if bvid else str(item.get("arcurl") or ""),
                        "title": strip_html_tags(str(item.get("title") or "")),
                        "author": str(item.get("author") or ""),
                        "cover": _norm_cover(item.get("pic")),
                        "mid": int(item.get("mid") or 0),
                        "pubdate": _fmt_unix(item.get("pubdate")),
                        "duration": str(item.get("duration") or ""),
                        "views": int(item.get("play") or 0),
                        "favorites": int(item.get("favorites") or 0),
                        "comments": int(item.get("review") or 0),
                        "desc": desc,
                    }
                )
            return {
                "keyword": keyword.strip(),
                "sort": order,
                "page": page,
                "total_results": int(data.get("numResults") or len(results)),
                "returned_count": len(results),
                "results": results,
            }

    async def list_videos(
        self,
        *,
        source: str = "toview",
        target: str | int | None = None,
        sort: str = "latest",
        limit: int = 15,
        page: int = 1,
        query: str | None = None,
    ) -> dict[str, Any]:
        """Read-only feed reader for Watch History (`history`), Watch Later (`toview`), Favorites (`fav`), UP (`user`), or local FTS5 (`vault`)."""
        src = source.strip().lower()
        limit = max(1, min(int(limit), 30))
        page = max(1, int(page))

        if src == "vault":
            q_val = (query if query is not None else (str(target) if target is not None else "")).strip()
            s_mode = sort.strip().lower()
            if s_mode in ("compare", "matrix", "diff"):
                if not q_val:
                    raise ValueError("source='vault' with sort='compare' requires `query`.")
                return self.vault.compare(q_val, limit=limit)
            if s_mode == "semantic":
                return self.vault.search(q_val or None, limit=limit, semantic=True)
            return self.vault.search(q_val or None, limit=limit)

        state, _ = await self.auth.ensure_fresh_session()

        async with await self._build_authed_client(state, timeout=20.0) as client:
            if src == "history":
                if not state.is_logged_in:
                    raise RuntimeError("Watch History requires QR login. Run bili_login(action='start').")
                resp = await client.get(
                    "https://api.bilibili.com/x/web-interface/history/cursor",
                    params={"ps": min(limit, 30), "type": "archive"},
                )
                resp.raise_for_status()
                payload = resp.json()
                if payload.get("code") != 0:
                    raise RuntimeError(
                        f"Bilibili history API error (code={payload.get('code')}): {payload.get('message')}"
                    )
                raw_list = (payload.get("data") or {}).get("list") or []
                items = []
                for entry in raw_list[:limit]:
                    h = entry.get("history") or {}
                    bvid = str(h.get("bvid") or "")
                    prog = int(entry.get("progress") or 0)
                    dur = int(entry.get("duration") or 0)
                    items.append(
                        {
                            "bvid": bvid,
                            "url": f"https://www.bilibili.com/video/{bvid}/" if bvid else "",
                            "title": str(entry.get("title") or ""),
                            "uploader": str(entry.get("author_name") or ""),
                            "cover": _norm_cover(entry.get("cover")),
                            "duration": format_timestamp(dur),
                            "progress_sec": prog,
                            "progress_text": "finished" if prog < 0 else format_timestamp(prog),
                            "watched_at": _fmt_unix(entry.get("view_at")),
                        }
                    )
                return {
                    "source": "history",
                    "returned_count": len(items),
                    "videos": items,
                }

            if src == "toview":
                if not state.is_logged_in:
                    raise RuntimeError("Watch Later (toview) requires QR login. Run bili_login(action='start').")
                resp = await client.get("https://api.bilibili.com/x/v2/history/toview/web")
                resp.raise_for_status()
                payload = resp.json()
                if payload.get("code") != 0:
                    raise RuntimeError(
                        f"Bilibili toview API error (code={payload.get('code')}): {payload.get('message')}"
                    )
                raw_list = (payload.get("data") or {}).get("list") or []
                start = (page - 1) * limit
                sliced = raw_list[start : start + limit]
                items = []
                for v in sliced:
                    bvid = str(v.get("bvid") or "")
                    owner = v.get("owner") or {}
                    stat = v.get("stat") or {}
                    items.append(
                        {
                            "bvid": bvid,
                            "url": f"https://www.bilibili.com/video/{bvid}/" if bvid else "",
                            "title": str(v.get("title") or ""),
                            "uploader": str(owner.get("name") or ""),
                            "cover": _norm_cover(v.get("pic")),
                            "duration": format_timestamp(float(v.get("duration") or 0)),
                            "pubdate": _fmt_unix(v.get("pubdate")),
                            "added_at": _fmt_unix(v.get("add_at")),
                            "views": int(stat.get("view") or 0),
                        }
                    )
                return {
                    "source": "toview",
                    "total_count": len(raw_list),
                    "page": page,
                    "returned_count": len(items),
                    "videos": items,
                }

            if src == "user":
                if target is None or not str(target).strip():
                    raise ValueError("source='user' requires `target` (UP user UID or space.bilibili.com URL).")
                mid = parse_mid(target)
                order_map = {"latest": "pubdate", "pubdate": "pubdate", "views": "click", "click": "click", "favorites": "stow", "stow": "stow"}
                order = order_map.get(sort.strip().lower(), "pubdate")
                res = await self._wbi_get(
                    client,
                    "https://api.bilibili.com/x/space/wbi/arc/search",
                    {"mid": mid, "ps": limit, "pn": page, "order": order},
                )
                if res.get("code") != 0:
                    raise RuntimeError(
                        f"Bilibili user videos API error (code={res.get('code')}): {res.get('message')}"
                    )
                data = res.get("data") or {}
                vlist = ((data.get("list") or {}).get("vlist")) or []
                total_cnt = int((data.get("page") or {}).get("count") or len(vlist))
                items = []
                for v in vlist[:limit]:
                    bvid = str(v.get("bvid") or "")
                    items.append(
                        {
                            "bvid": bvid,
                            "url": f"https://www.bilibili.com/video/{bvid}/" if bvid else "",
                            "title": str(v.get("title") or ""),
                            "uploader": str(v.get("author") or ""),
                            "cover": _norm_cover(v.get("pic")),
                            "duration": str(v.get("length") or ""),
                            "pubdate": _fmt_unix(v.get("created")),
                            "views": int(v.get("play") or 0),
                            "comments": int(v.get("comment") or 0),
                        }
                    )
                return {
                    "source": "user",
                    "mid": mid,
                    "sort": order,
                    "total_count": total_cnt,
                    "page": page,
                    "returned_count": len(items),
                    "videos": items,
                }

            if src == "fav":
                if target is None or not str(target).strip():
                    if not state.is_logged_in or not state.mid:
                        raise RuntimeError("Listing your own favorite folders requires QR login (or pass a public folder media_id in `target`).")
                    resp = await client.get(
                        "https://api.bilibili.com/x/v3/fav/folder/created/list-all",
                        params={"up_mid": state.mid},
                    )
                    resp.raise_for_status()
                    payload = resp.json()
                    if payload.get("code") != 0:
                        raise RuntimeError(
                            f"Bilibili fav folders API error (code={payload.get('code')}): {payload.get('message')}"
                        )
                    folders = (payload.get("data") or {}).get("list") or []
                    return {
                        "source": "fav_folders",
                        "total_folders": len(folders),
                        "folders": [
                            {
                                "media_id": int(f.get("id") or 0),
                                "title": str(f.get("title") or ""),
                                "media_count": int(f.get("media_count") or 0),
                            }
                            for f in folders
                        ],
                        "hint": "Pass any folder's `media_id` as `target` to list videos inside that folder.",
                    }

                media_id = parse_media_id(target)
                resp = await client.get(
                    "https://api.bilibili.com/x/v3/fav/resource/list",
                    params={"media_id": media_id, "ps": min(limit, 20), "pn": page, "platform": "web"},
                )
                resp.raise_for_status()
                payload = resp.json()
                if payload.get("code") != 0:
                    raise RuntimeError(
                        f"Bilibili fav resource API error (code={payload.get('code')}): {payload.get('message')}"
                    )
                data = payload.get("data") or {}
                info = data.get("info") or {}
                medias = data.get("medias") or []
                items = []
                for m in medias[:limit]:
                    bvid = str(m.get("bvid") or m.get("bv_id") or "")
                    upper = m.get("upper") or {}
                    cnt = m.get("cnt_info") or {}
                    items.append(
                        {
                            "bvid": bvid,
                            "url": f"https://www.bilibili.com/video/{bvid}/" if bvid else "",
                            "title": str(m.get("title") or ""),
                            "uploader": str(upper.get("name") or ""),
                            "cover": _norm_cover(m.get("cover")),
                            "duration": format_timestamp(float(m.get("duration") or 0)),
                            "fav_time": _fmt_unix(m.get("fav_time")),
                            "views": int(cnt.get("play") or 0),
                        }
                    )
                folder_title = str(info.get("title") or "")
                try:
                    self.vault.index_fav_items(folder_title, items)
                except Exception:
                    pass
                return {
                    "source": "fav",
                    "media_id": media_id,
                    "folder_title": folder_title,
                    "total_count": int(info.get("media_count") or len(items)),
                    "page": page,
                    "returned_count": len(items),
                    "videos": items,
                }

            if src == "feed":
                if not state.is_logged_in:
                    raise RuntimeError(
                        "Following dynamic feed (`feed`) requires QR login. Run bili_login(action='start')."
                    )
                feed_params: dict[str, Any] = {"type": "video", "page": page}
                host_mid: int | None = None
                if target is not None and str(target).strip():
                    host_mid = parse_mid(target)
                    feed_params["host_mid"] = host_mid
                resp = await client.get(
                    "https://api.bilibili.com/x/polymer/web-dynamic/v1/feed/all",
                    params=feed_params,
                )
                resp.raise_for_status()
                payload = resp.json()
                if payload.get("code") != 0:
                    raise RuntimeError(
                        f"Bilibili following feed API error (code={payload.get('code')}): {payload.get('message')}"
                    )
                raw_items = (payload.get("data") or {}).get("items") or []
                items = []
                for entry in raw_items:
                    mods = entry.get("modules") or {}
                    auth_mod = mods.get("module_author") or {}
                    dyn_mod = mods.get("module_dynamic") or {}
                    arc = ((dyn_mod.get("major") or {}).get("archive")) or {}
                    bvid = str(arc.get("bvid") or "")
                    if not bvid:
                        continue
                    stat = arc.get("stat") or {}
                    items.append(
                        {
                            "bvid": bvid,
                            "url": f"https://www.bilibili.com/video/{bvid}/",
                            "title": str(arc.get("title") or ""),
                            "uploader": str(auth_mod.get("name") or ""),
                            "mid": int(auth_mod.get("mid") or 0),
                            "cover": _norm_cover(arc.get("cover")),
                            "duration": str(arc.get("duration_text") or ""),
                            "pubdate": _fmt_unix(auth_mod.get("pub_ts")) or str(auth_mod.get("pub_time") or ""),
                            "views": str(stat.get("play") or ""),
                        }
                    )
                    if len(items) >= limit:
                        break
                res_feed: dict[str, Any] = {
                    "source": "feed",
                    "page": page,
                    "returned_count": len(items),
                    "videos": items,
                }
                if host_mid is not None:
                    res_feed["host_mid"] = host_mid
                return res_feed

            if src == "popular":
                resp = await client.get(
                    "https://api.bilibili.com/x/web-interface/popular",
                    params={"pn": page, "ps": min(limit, 20)},
                )
                resp.raise_for_status()
                payload = resp.json()
                if payload.get("code") != 0:
                    raise RuntimeError(
                        f"Bilibili popular API error (code={payload.get('code')}): {payload.get('message')}"
                    )
                raw_list = (payload.get("data") or {}).get("list") or []
                items = []
                for v in raw_list[:limit]:
                    bvid = str(v.get("bvid") or "")
                    owner = v.get("owner") or {}
                    stat = v.get("stat") or {}
                    reason = str((v.get("rcmd_reason") or {}).get("content") or "").strip()
                    item_row: dict[str, Any] = {
                        "bvid": bvid,
                        "url": f"https://www.bilibili.com/video/{bvid}/" if bvid else "",
                        "title": str(v.get("title") or ""),
                        "uploader": str(owner.get("name") or ""),
                        "cover": _norm_cover(v.get("pic")),
                        "duration": format_timestamp(float(v.get("duration") or 0)),
                        "pubdate": _fmt_unix(v.get("pubdate")),
                        "views": int(stat.get("view") or 0),
                        "category": str(v.get("tname") or ""),
                    }
                    if reason:
                        item_row["reason"] = reason
                    items.append(item_row)
                return {
                    "source": "popular",
                    "page": page,
                    "returned_count": len(items),
                    "videos": items,
                }

            if src == "rank":
                rid = _resolve_rank_rid(target)
                res = await self._wbi_get(
                    client,
                    "https://api.bilibili.com/x/web-interface/ranking/v2",
                    {"rid": rid, "type": "all"},
                )
                if res.get("code") != 0:
                    raise RuntimeError(
                        f"Bilibili ranking API error (code={res.get('code')}): {res.get('message')}"
                    )
                raw_list = (res.get("data") or {}).get("list") or []
                start = (page - 1) * limit
                sliced = raw_list[start : start + limit]
                items = []
                for idx, v in enumerate(sliced, start=start + 1):
                    bvid = str(v.get("bvid") or "")
                    owner = v.get("owner") or {}
                    stat = v.get("stat") or {}
                    items.append(
                        {
                            "rank": idx,
                            "bvid": bvid,
                            "url": f"https://www.bilibili.com/video/{bvid}/" if bvid else "",
                            "title": str(v.get("title") or ""),
                            "uploader": str(owner.get("name") or ""),
                            "cover": _norm_cover(v.get("pic")),
                            "duration": format_timestamp(float(v.get("duration") or 0)),
                            "pubdate": _fmt_unix(v.get("pubdate")),
                            "views": int(stat.get("view") or 0),
                            "category": str(v.get("tname") or ""),
                        }
                    )
                return {
                    "source": "rank",
                    "rid": rid,
                    "category": str(target or "全站"),
                    "page": page,
                    "returned_count": len(items),
                    "videos": items,
                }

        raise ValueError(
            f"Unsupported list source: {source!r}. Use 'history', 'toview', 'fav', 'user', 'feed', 'popular', 'rank', or 'vault'."
        )

    async def export_favorites(
        self,
        target: str | int,
        *,
        fmt: str = "md",
        output_path: Path | None = None,
        max_items: int = 200,
    ) -> dict[str, Any]:
        """Read-only export of a Bilibili Favorites folder to Markdown, CSV, or JSON."""
        from agy_bili.study_pack import export_favorites_to_format

        return await export_favorites_to_format(
            self, target, fmt=fmt, output_path=output_path, max_items=max_items
        )

    async def export_markdown_note_info(
        self,
        url_or_id: str,
        *,
        page: int | None = None,
        include_comments: bool = True,
        comment_limit: int = 8,
        with_slides: bool = False,
        with_peaks: bool = False,
        anki_csv: bool = False,
        output_dir: Path | None = None,
        asset_prefix: str | None = None,
    ) -> dict[str, Any]:
        """Render an Obsidian/Notion-ready Markdown note with optional PPT slides, danmaku peaks, and Anki CSV."""
        resolved = await resolve_any_target(url_or_id, page_override=page)

        if resolved.kind in ("opus", "article") and resolved.post is not None:
            post = await fetch_opus_post(
                self,
                resolved.post,
                max_chars=20000,
                include_comments=include_comments,
                comment_limit=comment_limit,
            )
            title_raw = str(post.get("title") or post.get("post_id") or "B站动态")
            title_esc = title_raw.replace('"', "'")
            lines = [
                "---",
                f'title: "{title_esc}"',
                f"post_id: {post['post_id']}",
                f"content_type: {post['content_type']}",
                f"author: {post['author']}",
                f"pubdate: {post['pubdate']}",
                f"url: {post['url']}",
                "---",
                "",
                f"# {title_raw}",
                "",
                f"- **作者**：{post['author']} · **发布时间**：{post['pubdate']}",
                f"- **链接**：{post['url']}",
                "",
                "## 正文内容",
                "",
                str(post.get("content") or "（无文字正文）"),
                "",
            ]
            if post.get("images"):
                lines += ["## 配图链接", ""]
                for idx, img in enumerate(post["images"], start=1):
                    lines.append(f"- 图{idx}：{img}")
                lines.append("")
            if include_comments and (post.get("pinned_comments") or post.get("latest_comments")):
                lines += ["## 最新与置顶评论", ""]
                for item in (post.get("pinned_comments") or []) + (post.get("latest_comments") or []):
                    lines.append(
                        f"- **{item['author']}**（{item['time']}）：{item['content'].replace(chr(10), ' ')}"
                    )
                lines.append("")
            return {
                "bvid": str(post["post_id"]),
                "part": 1,
                "title": title_raw,
                "filename": f"{post['content_type']}_{post['post_id']}.md",
                "markdown": "\n".join(lines),
            }

        bundle = await self.fetch_video_bundle(resolved.resolved_url or url_or_id, page=page)
        notes_root = output_dir or (self.data_dir / "notes")
        stem_base = asset_prefix or f"{bundle['bvid']}_p{bundle['part']}"

        slides_rel: str | None = None
        slides_path: str | None = None
        slides_meta: dict[str, Any] | None = None
        if with_slides:
            try:
                slides_meta = await self.extract_media(
                    bundle["bvid"], mode="slides", count=6, page=bundle["part"]
                )
                src_jpg = Path(str(slides_meta["path"]))
                if src_jpg.is_file():
                    assets_dir = notes_root / "assets"
                    assets_dir.mkdir(parents=True, exist_ok=True)
                    dest_jpg = assets_dir / f"{stem_base}_slides.jpg"
                    shutil.copy2(src_jpg, dest_jpg)
                    slides_rel = f"assets/{dest_jpg.name}"
                    slides_path = str(dest_jpg)
            except Exception:
                slides_meta = None

        peaks_list: list[dict[str, Any]] | None = None
        if with_peaks:
            try:
                dm_entries = await self._fetch_danmaku_entries(int(bundle["cid"]))
                if dm_entries:
                    peaks_list = detect_danmaku_peaks(
                        dm_entries, float(bundle.get("duration_sec") or 60.0), count=5
                    )
            except Exception:
                peaks_list = None

        title = bundle["title"].replace('"', "'")
        lines = [
            "---",
            f'title: "{title}"',
            f"bvid: {bundle['bvid']}",
            f"part: {bundle['part']}",
            f"uploader: {bundle['uploader']}",
            f"pubdate: {bundle['pubdate']}",
            f"duration: {bundle['duration_text']}",
            f"url: {bundle['url']}",
            "---",
            "",
            f"# {bundle['title']}" + (f" - P{bundle['part']} {bundle['part_title']}" if bundle["total_parts"] > 1 else ""),
            "",
            f"- **UP 主**：{bundle['uploader']} · **发布时间**：{bundle['pubdate']} · **时长**：{bundle['duration_text']}",
            f"- **链接**：{bundle['url']}",
            f"- **字幕来源**：{bundle['subtitle_source']}",
            "",
        ]

        if bundle.get("desc"):
            lines += ["## 视频简介", "", bundle["desc"], ""]

        if slides_rel or peaks_list:
            from agy_bili.study_pack import render_study_markdown_sections

            lines.extend(
                render_study_markdown_sections(
                    bundle=bundle,
                    slides_rel_path=slides_rel,
                    slides_meta=slides_meta,
                    peaks=peaks_list,
                )
            )

        if bundle.get("ai_summary"):
            ai_sum = bundle["ai_summary"]
            lines += ["## B 站官方 AI 摘要", ""]
            if ai_sum.get("summary"):
                lines += [ai_sum["summary"], ""]
            for sec_item in ai_sum.get("outline") or []:
                lines.append(f"### `{sec_item['time']}` {sec_item['title']}")
                for pt in sec_item.get("points") or []:
                    lines.append(f"- `{pt['time']}` {pt['content']}")
                lines.append("")

        if bundle.get("chapters"):
            lines += ["## 章节导航", ""]
            for ch in bundle["chapters"]:
                lines.append(f"- `{ch['time']}` {ch['title']}")
            lines.append("")

        cues = bundle.get("cues") or []
        lines += ["## 完整字幕文稿", ""]
        if cues:
            for c in cues:
                lines.append(f"- `[{format_timestamp(c['start'])}]` {c['text']}")
        else:
            lines.append(bundle.get("subtitle_note") or "（该视频暂无可用字幕）")
        lines.append("")

        if include_comments:
            try:
                hot = await self.fetch_comments(bundle["bvid"], sort="hot", limit=comment_limit)
                latest = await self.fetch_comments(bundle["bvid"], sort="latest", limit=comment_limit)
                from agy_bili.errata import extract_comment_radar, render_errata_markdown

                merged_radar = extract_comment_radar(
                    hot.get("pinned", []),
                    (hot.get("comments", []) or []) + (latest.get("comments", []) or []),
                    max_items=6,
                )
                if merged_radar:
                    lines.extend(render_errata_markdown(merged_radar))

                lines += ["## 精选热评", ""]
                for item in hot.get("pinned", []) + hot.get("comments", []):
                    lines.append(
                        f"- **{item['author']}**（{item['time']} · 👍 {item['likes']}）：{item['content'].replace(chr(10), ' ')}"
                    )
                lines += ["", "## 最新评论（时效与避坑参考）", ""]
                for item in latest.get("comments", []):
                    lines.append(
                        f"- **{item['author']}**（{item['time']}）：{item['content'].replace(chr(10), ' ')}"
                    )
                lines.append("")
            except Exception as exc:
                lines += ["## 评论区", "", f"（评论拉取失败：{exc}）", ""]

        anki_info: dict[str, Any] | None = None
        if anki_csv:
            from agy_bili.study_pack import extract_anki_cards_from_bundle, write_anki_csv

            cards = extract_anki_cards_from_bundle(bundle, slides_rel_path=slides_rel)
            anki_info = write_anki_csv(cards, notes_root / f"{stem_base}_anki.csv")

        out_info: dict[str, Any] = {
            "bvid": bundle["bvid"],
            "part": bundle["part"],
            "title": bundle["title"],
            "filename": f"{bundle['bvid']}_p{bundle['part']}.md",
            "markdown": "\n".join(lines),
            "slides_rel": slides_rel,
            "slides_path": slides_path,
            "peaks_count": len(peaks_list or []),
            "_bundle": bundle,
        }
        if anki_info:
            out_info["anki_csv_path"] = anki_info["path"]
            out_info["anki_card_count"] = anki_info["card_count"]
        return out_info

    async def export_markdown_note(
        self,
        url_or_id: str,
        *,
        page: int | None = None,
        include_comments: bool = True,
        comment_limit: int = 8,
        with_slides: bool = False,
        with_peaks: bool = False,
        anki_csv: bool = False,
        output_dir: Path | None = None,
    ) -> str:
        """Render a clean, Obsidian/Notion-ready Markdown note string."""
        info = await self.export_markdown_note_info(
            url_or_id,
            page=page,
            include_comments=include_comments,
            comment_limit=comment_limit,
            with_slides=with_slides,
            with_peaks=with_peaks,
            anki_csv=anki_csv,
            output_dir=output_dir,
        )
        return str(info["markdown"])

    async def doctor(self) -> dict[str, Any]:
        """Run end-to-end health check of auth, WBI/Passport egress, TUN/proxy, FFmpeg, ASR, and storage."""
        status = await self.auth.get_status(verify_remote=True)
        ffmpeg_path = _find_ffmpeg()
        proxy_cfg = get_proxy_settings()
        sys_proxy = detect_system_proxy_env()

        async def _probe_wbi() -> tuple[bool, str, float]:
            t0 = time.perf_counter()
            try:
                async with self.auth.build_client(timeout=12.0) as client:
                    await self.wbi.get_keys(client, force_refresh=True)
                return True, "", round((time.perf_counter() - t0) * 1000.0, 1)
            except Exception as exc:
                return False, summarize_exception(exc), round((time.perf_counter() - t0) * 1000.0, 1)

        async def _probe_passport() -> tuple[bool, str, float]:
            t0 = time.perf_counter()
            try:
                async with self.auth.build_client(timeout=10.0) as client:
                    resp = await client.get(
                        "https://passport.bilibili.com/x/passport-login/web/qrcode/poll",
                        params={"qrcode_key": "0"},
                    )
                    elapsed = round((time.perf_counter() - t0) * 1000.0, 1)
                    if resp.status_code == 412:
                        return False, "HTTP 412 anti-bot block on passport.bilibili.com", elapsed
                    resp.raise_for_status()
                    data = resp.json()
                    if isinstance(data, dict) and "code" in data:
                        return True, "", elapsed
                    return False, f"Unexpected passport response (HTTP {resp.status_code})", elapsed
            except Exception as exc:
                return False, summarize_exception(exc), round((time.perf_counter() - t0) * 1000.0, 1)

        (wbi_ok, wbi_err, wbi_ms), (passport_ok, passport_err, passport_ms) = await asyncio.gather(
            _probe_wbi(), _probe_passport()
        )

        cache_files = list(self.cache_dir.glob("*.json"))
        asr_cache_files = list(self.asr_cache_dir.glob("*.json"))
        media_files = [p for p in self.media_dir.rglob("*") if p.is_file()]
        media_bytes = sum(p.stat().st_size for p in media_files)
        from agy_bili.asr_fallback import detect_local_asr

        vault_stats = self.vault.stats()
        asr_info = detect_local_asr(include_hardware=True, probe_gpu=False)

        repair_hints: list[str] = []
        combined_err = f"{wbi_err} {passport_err}".lower()
        if wbi_ok and passport_ok:
            network_diagnosis = (
                "ok_bypassed_system_proxy"
                if (proxy_cfg["mode"] == "direct" and sys_proxy)
                else "ok"
            )
        elif any(tok in combined_err for tok in ("412", "-352", "timeout", "timed out", "connect", "ssl")):
            network_diagnosis = "overseas_or_tun_blocked"
        else:
            network_diagnosis = "degraded"

        if not status.get("logged_in"):
            repair_hints.append("Login: run `agy-bili login` or call bili_login(action='start').")
        if not ffmpeg_path:
            if sys.platform == "win32":
                repair_hints.append("Install FFmpeg: `winget install Gyan.FFmpeg`")
            elif sys.platform == "darwin":
                repair_hints.append("Install FFmpeg: `brew install ffmpeg`")
            else:
                repair_hints.append("Install FFmpeg: `sudo apt install ffmpeg`")
        if not wbi_ok or not passport_ok:
            if proxy_cfg["mode"] == "direct":
                repair_hints.append(
                    "Clash TUN / VPN users: add DIRECT rules for `bilibili.com` & `bilivideo.com`; "
                    "overseas/US IPs: set `AGY_BILI_PROXY=http://<cn-or-hk-proxy>` or `AGY_BILI_PROXY=system`."
                )
            else:
                repair_hints.append(
                    "Proxy mode active but Bilibili endpoint failed: try `AGY_BILI_PROXY=direct` or switch to a CN/HK node."
                )

        return {
            "profile": self.profile or "default",
            "available_profiles": list_profiles(),
            "data_dir": str(self.data_dir),
            "proxy_mode": proxy_cfg["mode"],
            "proxy_url": format_safe_proxy_url(str(proxy_cfg["proxy"])) if proxy_cfg["proxy"] else "",
            "system_proxy_detected": bool(sys_proxy),
            "network_diagnosis": network_diagnosis,
            "auth": status,
            "wbi_keys_ok": wbi_ok,
            "wbi_ms": wbi_ms,
            "wbi_error": wbi_err,
            "passport_ok": passport_ok,
            "passport_ms": passport_ms,
            "passport_error": passport_err,
            "ffmpeg_path": ffmpeg_path or "",
            "ffmpeg_ok": bool(ffmpeg_path),
            "cached_videos": len(cache_files),
            "asr_cached_videos": len(asr_cache_files),
            "media_files": len(media_files),
            "media_mb": round(media_bytes / (1024 * 1024), 2),
            "vault": vault_stats,
            "local_asr": asr_info,
            "repair_hints": repair_hints,
        }
