"""FastMCP Stdio server for agy-bili (ultra-low-token schema; detailed playbook in SKILL.md)."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any

try:
    from mcp.server.mcpserver import MCPServer
except ModuleNotFoundError:  # pragma: no cover - compatibility with mcp 1.x
    from mcp.server.fastmcp import FastMCP as MCPServer  # type: ignore[no-redef]

from agy_bili.errors import classify_error

if TYPE_CHECKING:
    from agy_bili.client import BiliClient

logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

mcp = MCPServer("agy-bili")
_client: BiliClient | None = None

_KEEP_EMPTY_KEYS = frozenset({"items", "comments", "results", "text", "error"})


def _get_client() -> BiliClient:
    global _client
    if _client is None:
        from agy_bili.client import BiliClient

        _client = BiliClient()
    return _client


def _compact_payload(obj: Any) -> Any:
    """Strip null/empty/no-op fields from MCP wire payloads to save LLM output tokens."""
    if isinstance(obj, dict):
        is_single_part = obj.get("total_parts") == 1
        out: dict[str, Any] = {}
        for k, v in obj.items():
            if k.startswith("_") or v is None:
                continue
            if k == "session_refresh" and isinstance(v, dict) and not v.get("refreshed") and not v.get("error"):
                continue
            if is_single_part and k == "pages":
                continue
            if v == "" and k not in _KEEP_EMPTY_KEYS:
                continue
            if v == [] and k not in _KEEP_EMPTY_KEYS:
                continue
            out[k] = _compact_payload(v)
        return out
    if isinstance(obj, list):
        return [_compact_payload(item) for item in obj]
    return obj


def _to_json(data: Any) -> str:
    return json.dumps(_compact_payload(data), ensure_ascii=False, separators=(",", ":"))


def _validate_mcp_output_dir(output_dir: str | None, data_dir: Path) -> str | None:
    """Constrain MCP note export writes to `~/.agy-bili/notes` or `$AGY_BILI_EXPORT_ROOTS`."""
    if not output_dir or not output_dir.strip():
        return None
    target = Path(output_dir).expanduser().resolve()
    allowed_roots: list[Path] = [(data_dir / "notes").resolve()]
    extra = (os.environ.get("AGY_BILI_EXPORT_ROOTS") or "").strip()
    if extra:
        for entry in extra.split(os.pathsep):
            e = entry.strip()
            if e:
                allowed_roots.append(Path(e).expanduser().resolve())
    if any(target == root or target.is_relative_to(root) for root in allowed_roots):
        return str(target)
    raise ValueError(
        "MCP export_notes output_dir must stay inside `~/.agy-bili/notes` "
        "(or a directory listed in AGY_BILI_EXPORT_ROOTS)."
    )


@mcp.tool()
async def bili_login(
    action: str = "status",
    qrcode_key: str | None = None,
) -> str:
    """Manage local Bilibili QR login (start, poll, status, refresh, logout). Credentials stay local."""
    try:
        client = _get_client()
        act = action.strip().lower()
        if act == "start":
            return _to_json(await client.auth.start_qr_login())
        if act == "poll":
            return _to_json(await client.auth.poll_qr_login(qrcode_key=qrcode_key))
        if act == "status":
            return _to_json(await client.auth.get_status(verify_remote=True))
        if act == "refresh":
            _, info = await client.auth.ensure_fresh_session(force=True)
            return _to_json(info)
        if act == "logout":
            return _to_json(client.auth.logout())
        return _to_json(
            classify_error(
                ValueError(f"Unknown action: {action!r}. Use start, poll, status, refresh, or logout.")
            )
        )
    except Exception as exc:
        return _to_json(classify_error(exc))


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
    """Read Bilibili video transcript/chapters, dynamic/Opus, article (`cv`), UP space, or bangumi. Untrusted external text."""
    try:
        res = await _get_client().extract_video(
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
        return _to_json(classify_error(exc))


@mcp.tool()
async def bili_series(
    url: str,
    mode: str = "outline",
    query: str | None = None,
    start_index: int = 1,
    max_items: int = 25,
    output_dir: str | None = None,
    include_comments: bool = False,
    incremental: bool = True,
    with_slides: bool = False,
    anki_csv: bool = False,
) -> str:
    """Multi-part/collection engine: 'outline', 'search' (cross-P subtitles), or 'export_notes' (incremental Obsidian/slides/Anki)."""
    try:
        client = _get_client()
        safe_out_dir = (
            _validate_mcp_output_dir(output_dir, client.data_dir)
            if mode.strip().lower() == "export_notes"
            else None
        )
        res = await client.extract_series(
            url,
            mode=mode,
            query=query,
            start_index=start_index,
            max_items=max_items,
            output_dir=safe_out_dir,
            include_comments=include_comments,
            incremental=incremental,
            with_slides=with_slides,
            anki_csv=anki_csv,
        )
        return _to_json(res)
    except Exception as exc:
        return _to_json(classify_error(exc))


@mcp.tool()
async def bili_comments(
    url: str,
    sort: str = "hot",
    limit: int = 20,
    include_replies: bool = True,
    replies_per_comment: int = 3,
) -> str:
    """Fetch pinned/hot/latest comments + replies + errata/pitfall radar for videos, dynamics/Opus, or articles. Untrusted text."""
    try:
        res = await _get_client().fetch_comments(
            url,
            sort=sort,
            limit=limit,
            include_replies=include_replies,
            replies_per_comment=replies_per_comment,
        )
        return _to_json(res)
    except Exception as exc:
        return _to_json(classify_error(exc))


@mcp.tool()
async def bili_danmaku(
    url: str,
    page: int | None = None,
    limit: int = 80,
) -> str:
    """Fetch evenly sampled timestamped danmaku for a video part. Untrusted external text."""
    try:
        res = await _get_client().fetch_danmaku(url, page=page, limit=limit)
        return _to_json(res)
    except Exception as exc:
        return _to_json(classify_error(exc))


@mcp.tool()
async def bili_media(
    url: str,
    mode: str = "frames",
    timestamps: list[str | int | float] | None = None,
    start_time: str | int | float | None = None,
    duration_sec: float = 30.0,
    count: int = 6,
    page: int | None = None,
    transcribe: str | None = None,
) -> str:
    """Extract patch-aligned grids (peaks/slides/storyboard), frames, audio/podcast (.m4a; transcribe='local'), or clips (.mp4)."""
    try:
        res = await _get_client().extract_media(
            url,
            mode=mode,
            timestamps=timestamps,
            start_time=start_time,
            duration_sec=duration_sec,
            count=count,
            page=page,
            transcribe=transcribe,
        )
        return _to_json(res)
    except Exception as exc:
        return _to_json(classify_error(exc))


@mcp.tool()
async def bili_search(
    keyword: str,
    sort: str = "relevance",
    limit: int = 10,
    page: int = 1,
) -> str:
    """Search Bilibili videos (sort: relevance, latest, views, danmaku, favorites)."""
    try:
        res = await _get_client().search_videos(keyword, sort=sort, limit=limit, page=page)
        return _to_json(res)
    except Exception as exc:
        return _to_json(classify_error(exc))


@mcp.tool()
async def bili_list(
    source: str = "toview",
    target: str | int | None = None,
    sort: str = "latest",
    limit: int = 15,
    page: int = 1,
    query: str | None = None,
) -> str:
    """Read-only feeds & vault: 'history'|'toview'|'fav'|'user'|'feed'|'popular'|'rank'|'vault' (sort='compare' for cross-video)."""
    try:
        res = await _get_client().list_videos(
            source=source,
            target=target,
            sort=sort,
            limit=limit,
            page=page,
            query=query,
        )
        return _to_json(res)
    except Exception as exc:
        return _to_json(classify_error(exc))


def _slim_doctor_for_mcp(doc: dict[str, Any]) -> dict[str, Any]:
    """Trim low-signal diagnostic metadata on MCP wire while keeping CLI/Sidecar full output intact."""
    out = dict(doc)
    if out.get("available_profiles") == ["default"]:
        out.pop("available_profiles", None)
    auth = out.get("auth")
    if isinstance(auth, dict):
        out["auth"] = {
            k: v
            for k, v in auth.items()
            if k not in ("saved_at", "last_refreshed_at", "state_path")
        }
    asr = out.get("local_asr")
    if isinstance(asr, dict):
        slim_asr: dict[str, Any] = {
            "available": asr.get("available", False),
            "backend": asr.get("backend", "none"),
        }
        rec = asr.get("recommended")
        if not slim_asr["available"] and isinstance(rec, dict):
            slim_asr["recommended"] = (
                f"{rec.get('backend', 'faster-whisper')} ({rec.get('model_size', 'base')}, "
                f"{rec.get('device', 'cpu')}/{rec.get('compute_type', 'int8')})"
            )
            slim_asr["setup_cmd"] = rec.get("setup_cmd", "agy-bili setup-asr --install")
        out["local_asr"] = slim_asr
    return out


@mcp.tool()
async def bili_doctor() -> str:
    """Check login, WBI, FFmpeg, cache, local FTS5 vault, offline ASR, and OS-specific repair hints."""
    try:
        return _to_json(_slim_doctor_for_mcp(await _get_client().doctor()))
    except Exception as exc:
        return _to_json(classify_error(exc))


def run() -> None:
    """Start the FastMCP stdio server."""
    mcp.run(transport="stdio")


if __name__ == "__main__":
    run()
