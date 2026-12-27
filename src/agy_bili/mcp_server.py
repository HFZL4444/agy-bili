"""FastMCP Stdio server for agy-bili (Antigravity, Claude Code, Codex, Cursor)."""

from __future__ import annotations

import json
import logging
from typing import Any

try:
    from mcp.server.mcpserver import MCPServer
except ModuleNotFoundError:  # pragma: no cover - compatibility with mcp 1.x
    from mcp.server.fastmcp import FastMCP as MCPServer  # type: ignore[no-redef]

from agy_bili.client import BiliClient

logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

mcp = MCPServer("agy-bili")
_client = BiliClient()


def _to_json(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2)


@mcp.tool()
async def bili_login(
    action: str = "status",
    qrcode_key: str | None = None,
) -> str:
    """Manage local Bilibili QR login with automatic cookie refresh.

    Args:
        action: One of "start" (generate local QR PNG + ASCII), "poll" (complete login after scanning),
            "status" (inspect local/remote session), "refresh" (force check/rotate cookie), or "logout".
        qrcode_key: Optional QR key returned by action="start" (auto-loaded from pending state if omitted).
    """
    try:
        act = action.strip().lower()
        if act == "start":
            return _to_json(await _client.auth.start_qr_login())
        if act == "poll":
            return _to_json(await _client.auth.poll_qr_login(qrcode_key=qrcode_key))
        if act == "status":
            return _to_json(await _client.auth.get_status(verify_remote=True))
        if act == "refresh":
            _, info = await _client.auth.ensure_fresh_session(force=True)
            return _to_json(info)
        if act == "logout":
            return _to_json(_client.auth.logout())
        return _to_json(
            {"error": f"Unknown action: {action!r}. Use start, poll, status, refresh, or logout."}
        )
    except Exception as exc:
        return _to_json({"error": str(exc)})


@mcp.tool()
async def bili_extract(
    url: str,
    page: int | None = None,
    lang: str | None = None,
    overview: bool = False,
    cursor: int = 0,
    max_chars: int = 4500,
    at_time: str | int | float | None = None,
    window_sec: float = 30.0,
    query: str | None = None,
    refresh_cache: bool = False,
) -> str:
    """Read Bilibili video metadata, chapters, and bounded subtitle transcript (transcript-first).

    Supports full URLs, b23.tv short links, mobile share text, BV/av IDs, and multi-part `?p=N`.
    Use `overview=True` for a quick skeleton of long videos, `cursor` to page through full transcripts,
    `at_time` (e.g. "03:25" or 205) for a local time window, `lang` (e.g. "en" or "ja") for a specific
    subtitle track, or `query` to search keywords.
    """
    try:
        res = await _client.extract_video(
            url,
            page=page,
            lang=lang,
            overview=overview,
            cursor=cursor,
            max_chars=max_chars,
            at_time=at_time,
            window_sec=window_sec,
            query=query,
            refresh_cache=refresh_cache,
        )
        return _to_json(res)
    except Exception as exc:
        return _to_json({"error": str(exc)})


@mcp.tool()
async def bili_comments(
    url: str,
    sort: str = "hot",
    limit: int = 20,
    include_replies: bool = True,
    replies_per_comment: int = 3,
) -> str:
    """Fetch pinned, hot, or latest Bilibili comments and nested replies.

    Set `sort="latest"` to check recent user feedback (e.g. whether a tutorial or link still works).
    """
    try:
        res = await _client.fetch_comments(
            url,
            sort=sort,
            limit=limit,
            include_replies=include_replies,
            replies_per_comment=replies_per_comment,
        )
        return _to_json(res)
    except Exception as exc:
        return _to_json({"error": str(exc)})


@mcp.tool()
async def bili_danmaku(
    url: str,
    page: int | None = None,
    limit: int = 80,
) -> str:
    """Fetch an evenly sampled timeline of on-screen danmaku for a Bilibili video part."""
    try:
        res = await _client.fetch_danmaku(url, page=page, limit=limit)
        return _to_json(res)
    except Exception as exc:
        return _to_json({"error": str(exc)})


@mcp.tool()
async def bili_media(
    url: str,
    mode: str = "frames",
    timestamps: list[str | int | float] | None = None,
    start_time: str | int | float | None = None,
    duration_sec: float = 30.0,
    page: int | None = None,
) -> str:
    """Extract on-demand keyframes, lightweight audio (.m4a), or short clips (.mp4) via FFmpeg.

    Args:
        url: Bilibili video URL, b23.tv link, or BV ID.
        mode: "frames" (capture sharp JPGs at `timestamps`), "audio" (lightweight .m4a for native listening
            when a video lacks subtitles), or "clip" (short <=120s .mp4 segment for native video viewing).
        timestamps: List of timestamps (seconds or "MM:SS") when mode="frames" (max 8).
        start_time: Start timestamp for mode="clip" or optional segment audio.
        duration_sec: Clip or audio segment length in seconds (clip capped at 120s).
        page: Optional multi-part index (1-based).
    """
    try:
        res = await _client.extract_media(
            url,
            mode=mode,
            timestamps=timestamps,
            start_time=start_time,
            duration_sec=duration_sec,
            page=page,
        )
        return _to_json(res)
    except Exception as exc:
        return _to_json({"error": str(exc)})


@mcp.tool()
async def bili_doctor() -> str:
    """Check local login validity, WBI signing reachability, FFmpeg availability, and cache stats."""
    try:
        return _to_json(await _client.doctor())
    except Exception as exc:
        return _to_json({"error": str(exc)})


def run() -> None:
    """Start the FastMCP stdio server."""
    mcp.run(transport="stdio")


if __name__ == "__main__":
    run()
