"""Command-line interface for agy-bili."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import time
from pathlib import Path
from typing import Annotated

import typer

from agy_bili import __version__
from agy_bili.asr_fallback import run_asr_setup
from agy_bili.auth import set_cli_profile_override
from agy_bili.client import BiliClient
from agy_bili.mcp_server import run as run_mcp

logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

app = typer.Typer(
    name="agy-bili",
    help="agy-bili: Transcript-first Bilibili reader CLI & Antigravity MCP plugin.",
    add_completion=True,
    no_args_is_help=True,
)


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(f"agy-bili v{__version__}")
        raise typer.Exit()


@app.callback()
def main(
    version: Annotated[
        bool | None,
        typer.Option("--version", "-V", callback=_version_callback, is_eager=True, help="Show version."),
    ] = None,
    profile: Annotated[
        str | None,
        typer.Option(
            "--profile",
            "-P",
            help="Isolated read-only profile name (e.g. 'study'; also via AGY_BILI_PROFILE).",
        ),
    ] = None,
) -> None:
    """agy-bili CLI entrypoint."""
    try:
        set_cli_profile_override(profile)
    except ValueError as exc:
        typer.secho(str(exc), fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2) from exc


@app.command("login")
def login_cmd(
    open_image: Annotated[bool, typer.Option("--open/--no-open", help="Open the QR PNG automatically.")] = True,
    timeout_sec: Annotated[int, typer.Option("--timeout", help="Max seconds to wait for phone scan.")] = 180,
) -> None:
    """Sign in once via Bilibili mobile QR scan (saves persistent local session with auto-refresh)."""
    client = BiliClient()

    async def _flow() -> None:
        started = await client.auth.start_qr_login()
        typer.echo(started["qr_ascii"])
        qr_path = started["qr_image_path"]
        typer.secho(f"\nQR image saved to: {qr_path}", fg=typer.colors.CYAN)
        typer.echo("Scan with the Bilibili mobile app and tap Confirm...")

        if open_image and sys.platform == "win32":
            try:
                os.startfile(qr_path)  # type: ignore[attr-defined]
            except OSError:
                pass

        deadline = time.time() + timeout_sec
        last_status = ""
        while time.time() < deadline:
            res = await client.auth.poll_qr_login(qrcode_key=started["qrcode_key"])
            st = res.get("status", "")
            if st != last_status:
                typer.echo(f"  [{st}] {res.get('message', '')}")
                last_status = st
            if st == "logged_in":
                typer.secho(
                    f"Signed in as {res.get('uname') or res.get('mid')} "
                    f"(auto-refresh token: {res.get('has_refresh_token')}).",
                    fg=typer.colors.GREEN,
                )
                return
            if st in ("expired", "error"):
                raise typer.Exit(code=1)
            await asyncio.sleep(2.0)

        typer.secho("Login timed out before confirmation.", fg=typer.colors.RED)
        raise typer.Exit(code=1)

    asyncio.run(_flow())


@app.command("status")
def status_cmd() -> None:
    """Show local login status and verify remote session validity."""
    client = BiliClient()
    res = asyncio.run(client.auth.get_status(verify_remote=True))
    typer.echo(json.dumps(res, ensure_ascii=False, indent=2))


@app.command("logout")
def logout_cmd(
    purge_cache: Annotated[
        bool,
        typer.Option("--purge-cache", help="Also delete local video/media/ASR caches for this profile."),
    ] = False,
    purge_all: Annotated[
        bool,
        typer.Option("--purge-all", help="Also clear local caches AND the offline SQLite FTS5 vault.db."),
    ] = False,
) -> None:
    """Remove local Bilibili session credentials (and optionally local caches/vault)."""
    client = BiliClient()
    res = client.auth.logout()
    if purge_cache or purge_all:
        res["cleaned_cache"] = client.cleanup_storage(force_all=True)
        asr_removed = 0
        if client.asr_cache_dir.is_dir():
            for p in client.asr_cache_dir.iterdir():
                if p.is_file():
                    p.unlink()
                    asr_removed += 1
        res["removed_asr_cache_files"] = asr_removed
    if purge_all:
        res["cleared_vault"] = client.vault.clear()
    typer.echo(json.dumps(res, ensure_ascii=False, indent=2))


@app.command("extract")
def extract_cmd(
    url: Annotated[str, typer.Argument(help="Bilibili video URL, b23.tv link, or BV ID.")],
    page: Annotated[int | None, typer.Option("--page", "-p", help="Part number (1-based).")] = None,
    lang: Annotated[str | None, typer.Option("--lang", "-l", help="Preferred subtitle language (e.g. zh, en, ja).")] = None,
    overview: Annotated[bool, typer.Option("--overview", help="Sample an overview of long subtitles.")] = False,
    cursor: Annotated[int, typer.Option("--cursor", help="Starting cue cursor for paging.")] = 0,
    at_time: Annotated[str | None, typer.Option("--at", help="Center timestamp (seconds or MM:SS).")] = None,
    query: Annotated[str | None, typer.Option("--query", "-q", help="Search keyword in transcript.")] = None,
    refresh: Annotated[bool, typer.Option("--refresh", help="Bypass local video cache.")] = False,
) -> None:
    """Extract metadata, chapters, and bounded subtitle transcript."""
    client = BiliClient()
    res = asyncio.run(
        client.extract_video(
            url,
            page=page,
            lang=lang,
            overview=overview,
            cursor=cursor,
            at_time=at_time,
            query=query,
            refresh_cache=refresh,
        )
    )
    typer.echo(json.dumps(res, ensure_ascii=False, indent=2))


@app.command("comments")
def comments_cmd(
    url: Annotated[str, typer.Argument(help="Bilibili video URL, b23.tv link, or BV ID.")],
    sort: Annotated[str, typer.Option("--sort", "-s", help="hot or latest.")] = "hot",
    limit: Annotated[int, typer.Option("--limit", "-n", help="Max comments (1-50).")] = 20,
) -> None:
    """Fetch pinned, hot, or latest comments and nested replies."""
    client = BiliClient()
    res = asyncio.run(client.fetch_comments(url, sort=sort, limit=limit))
    typer.echo(json.dumps(res, ensure_ascii=False, indent=2))


@app.command("media")
def media_cmd(
    url: Annotated[str, typer.Argument(help="Bilibili video URL, b23.tv link, or BV ID.")],
    mode: Annotated[str, typer.Option("--mode", "-m", help="frames, storyboard, peaks, slides, audio, podcast, or clip.")] = "frames",
    at: Annotated[list[str] | None, typer.Option("--at", help="Timestamp(s) for frames or start time.")] = None,
    duration: Annotated[float, typer.Option("--duration", "-d", help="Segment length in seconds.")] = 30.0,
    count: Annotated[int, typer.Option("--count", "-c", help="Frame count for storyboard/peaks/slides grid (2-9).")] = 6,
    page: Annotated[int | None, typer.Option("--page", "-p", help="Part number (1-based).")] = None,
    transcribe: Annotated[str | None, typer.Option("--transcribe", help="Optional 'local' offline ASR for audio mode.")] = None,
) -> None:
    """Extract keyframes, patch-aligned slides/peaks/storyboard grids, audio (.m4a), or clips (.mp4)."""
    client = BiliClient()
    start_t = at[0] if at else None
    res = asyncio.run(
        client.extract_media(
            url,
            mode=mode,
            timestamps=at,
            start_time=start_t,
            duration_sec=duration,
            count=count,
            page=page,
            transcribe=transcribe,
        )
    )
    typer.echo(json.dumps(res, ensure_ascii=False, indent=2))


@app.command("search")
def search_cmd(
    keyword: Annotated[str, typer.Argument(help="Search keyword.")],
    sort: Annotated[str, typer.Option("--sort", "-s", help="relevance, latest, views, danmaku, or favorites.")] = "relevance",
    limit: Annotated[int, typer.Option("--limit", "-n", help="Max results (1-30).")] = 10,
    page: Annotated[int, typer.Option("--page", "-p", help="Page number (1-based).")] = 1,
) -> None:
    """Search Bilibili videos by keyword."""
    client = BiliClient()
    res = asyncio.run(client.search_videos(keyword, sort=sort, limit=limit, page=page))
    typer.echo(json.dumps(res, ensure_ascii=False, indent=2))


@app.command("list")
def list_cmd(
    source: Annotated[str, typer.Argument(help="history, toview, fav, user, feed, popular, rank, or vault.")] = "toview",
    target: Annotated[str | None, typer.Option("--target", "-t", help="UP UID/URL (user/feed), folder media_id (fav), or category/rid (rank).")] = None,
    query: Annotated[str | None, typer.Option("--query", "-q", help="Search query when source=vault.")] = None,
    sort: Annotated[str, typer.Option("--sort", "-s", help="latest/views/favorites (user), or compare/semantic (vault).")] = "latest",
    limit: Annotated[int, typer.Option("--limit", "-n", help="Max videos/results (1-30).")] = 15,
    page: Annotated[int, typer.Option("--page", "-p", help="Page number (1-based).")] = 1,
) -> None:
    """List Watch History, Watch Later, Favorites, Following Feed, Popular/Rank, UP uploads, or search/compare local FTS5 vault."""
    client = BiliClient()
    res = asyncio.run(
        client.list_videos(source=source, target=target, sort=sort, limit=limit, page=page, query=query)
    )
    typer.echo(json.dumps(res, ensure_ascii=False, indent=2))


@app.command("vault")
def vault_cmd(
    query: Annotated[str | None, typer.Argument(help="Search keyword across locally indexed videos/posts.")] = None,
    limit: Annotated[int, typer.Option("--limit", "-n", help="Max results (1-20).")] = 8,
    compare: Annotated[bool, typer.Option("--compare", "-c", help="Group matching snippets across multiple videos/UPs for viewpoint comparison.")] = False,
    semantic: Annotated[bool, typer.Option("--semantic", help="Blend optional local embeddings (fastembed/Ollama) via RRF if installed.")] = False,
    export_path: Annotated[Path | None, typer.Option("--export", help="Export portable vault + ASR cache to .zip, .json, or Markdown folder (zero credentials).")] = None,
    import_path: Annotated[Path | None, typer.Option("--import", help="Import & merge a portable vault .zip or .json archive.")] = None,
    fmt: Annotated[str, typer.Option("--format", "-f", help="Export format when --export is set: auto, zip, json, or md.")] = "auto",
    stats: Annotated[bool, typer.Option("--stats", help="Show local vault database stats.")] = False,
    clear: Annotated[bool, typer.Option("--clear", help="Delete all indexed records from vault.db.")] = False,
) -> None:
    """Search, compare across videos, export/import portable backups, inspect, or clear the local SQLite FTS5 knowledge vault."""
    client = BiliClient()
    if export_path is not None:
        res = client.export_vault_archive(export_path, fmt=fmt)
        typer.secho(
            f"Exported {res['documents']} vault docs + {res['asr_files']} ASR transcripts ({res['format']}) -> {res['path']}",
            fg=typer.colors.GREEN,
            err=True,
        )
        typer.echo(json.dumps(res, ensure_ascii=False, indent=2))
        return
    if import_path is not None:
        res = client.import_vault_archive(import_path)
        typer.secho(
            f"Imported {res['imported_documents']} docs + {res['imported_asr_files']} ASR files (total={res['total_indexed']}).",
            fg=typer.colors.GREEN,
            err=True,
        )
        typer.echo(json.dumps(res, ensure_ascii=False, indent=2))
        return
    if clear:
        typer.echo(json.dumps(client.vault.clear(), ensure_ascii=False, indent=2))
        return
    if stats and not query:
        typer.echo(json.dumps(client.vault.stats(), ensure_ascii=False, indent=2))
        return
    if compare:
        if not query or not query.strip():
            typer.secho("--compare requires a search query.", fg=typer.colors.RED, err=True)
            raise typer.Exit(code=2)
        typer.echo(
            json.dumps(
                client.vault.compare(query, limit=limit, semantic=semantic),
                ensure_ascii=False,
                indent=2,
            )
        )
        return
    typer.echo(
        json.dumps(
            client.vault.search(query, limit=limit, semantic=semantic),
            ensure_ascii=False,
            indent=2,
        )
    )


@app.command("series")
def series_cmd(
    url: Annotated[str, typer.Argument(help="Multi-part video URL/BV, collection, or series URL.")],
    query: Annotated[str | None, typer.Option("--query", "-q", help="Search keyword across all parts/episodes.")] = None,
    start: Annotated[int, typer.Option("--start", help="1-based starting episode index.")] = 1,
    max_items: Annotated[int, typer.Option("--max", "-m", help="Max episodes to scan (1-30).")] = 25,
) -> None:
    """List multi-part/collection episodes or search transcripts across parts."""
    client = BiliClient()
    mode = "search" if query else "outline"
    res = asyncio.run(
        client.extract_series(
            url,
            mode=mode,
            query=query,
            start_index=start,
            max_items=max_items,
        )
    )
    typer.echo(json.dumps(res, ensure_ascii=False, indent=2))


@app.command("note")
def note_cmd(
    url: Annotated[str, typer.Argument(help="Bilibili video, dynamic/Opus, article, or collection URL.")],
    output: Annotated[Path | None, typer.Option("--output", "-o", help="Write Markdown note (or folder for --all-parts) to this path.")] = None,
    page: Annotated[int | None, typer.Option("--page", "-p", help="Part number (1-based).")] = None,
    all_parts: Annotated[bool, typer.Option("--all-parts", help="Batch-export a multi-part video or collection into an Obsidian-linked folder.")] = False,
    start: Annotated[int, typer.Option("--start", help="1-based starting index when --all-parts is set.")] = 1,
    max_items: Annotated[int, typer.Option("--max", "-m", help="Max episodes when --all-parts is set (1-30).")] = 25,
    comments: Annotated[bool, typer.Option("--comments/--no-comments", help="Include hot & latest comments.")] = True,
    with_slides: Annotated[bool, typer.Option("--with-slides", help="Embed deduplicated PPT/board slides sheet into Markdown notes.")] = False,
    with_peaks: Annotated[bool, typer.Option("--with-peaks", help="Embed danmaku highlight timestamps into Markdown notes.")] = False,
    anki_csv: Annotated[bool, typer.Option("--anki-csv", help="Also generate Anki-importable flashcards CSV.")] = False,
    incremental: Annotated[bool, typer.Option("--incremental/--no-incremental", help="Skip unchanged parts tracked in manifest.json (--all-parts).")] = True,
) -> None:
    """Export an Obsidian/Notion-ready Markdown study pack (optionally with PPT slides, danmaku peaks, and Anki CSV)."""
    client = BiliClient()
    if all_parts:
        res = asyncio.run(
            client.export_series_notes(
                url,
                output_dir=output,
                start_index=start,
                max_items=max_items,
                include_comments=comments,
                incremental=incremental,
                with_slides=with_slides,
                with_peaks=with_peaks,
                anki_csv=anki_csv,
            )
        )
        typer.secho(
            f"Synced {res['synced_total']}/{res['total_items']} notes "
            f"(new={res['exported_count']}, skipped={res['skipped_existing']}) -> {res['output_dir']}",
            fg=typer.colors.GREEN,
        )
        typer.echo(json.dumps(res, ensure_ascii=False, indent=2))
        return

    out_dir = output.parent if output else None
    info = asyncio.run(
        client.export_markdown_note_info(
            url,
            page=page,
            include_comments=comments,
            with_slides=with_slides,
            with_peaks=with_peaks,
            anki_csv=anki_csv,
            output_dir=out_dir,
        )
    )
    md = str(info["markdown"])
    if output:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(md, encoding="utf-8")
        typer.secho(f"Exported Markdown note -> {output}", fg=typer.colors.GREEN)
        if info.get("anki_csv_path"):
            typer.secho(
                f"Exported Anki CSV ({info['anki_card_count']} cards) -> {info['anki_csv_path']}",
                fg=typer.colors.CYAN,
            )
    else:
        typer.echo(md)


@app.command("export-fav")
def export_fav_cmd(
    target: Annotated[str, typer.Argument(help="Favorites folder media_id or Bilibili favlist URL.")],
    fmt: Annotated[str, typer.Option("--format", "-f", help="Export format: md, csv, or json.")] = "md",
    output: Annotated[Path | None, typer.Option("--output", "-o", help="Destination file path.")] = None,
    max_items: Annotated[int, typer.Option("--max", "-m", help="Max videos to export (1-500).")] = 200,
) -> None:
    """Read-only export of a Bilibili Favorites folder to Obsidian Markdown, CSV, or JSON."""
    client = BiliClient()
    res = asyncio.run(
        client.export_favorites(target, fmt=fmt, output_path=output, max_items=max_items)
    )
    typer.secho(
        f"Exported {res['exported_count']}/{res['total_count']} favorites ({res['format']}) -> {res['path']}",
        fg=typer.colors.GREEN,
    )
    typer.echo(json.dumps({k: v for k, v in res.items() if k != "preview"}, ensure_ascii=False, indent=2))


@app.command("doctor")
def doctor_cmd() -> None:
    """Run health checks on login state, WBI/Passport egress, proxy/TUN, FFmpeg, ASR, and cache."""
    client = BiliClient()
    res = asyncio.run(client.doctor())
    typer.echo(json.dumps(res, ensure_ascii=False, indent=2))


@app.command("setup-asr")
def setup_asr_cmd(
    install: Annotated[
        bool,
        typer.Option("--install", help="Install optional local `faster-whisper` into the current Python environment."),
    ] = False,
    model: Annotated[
        str | None,
        typer.Option("--model", "-m", help="Optional preferred Whisper model size (tiny, base, small, medium)."),
    ] = None,
    as_json: Annotated[
        bool,
        typer.Option("--json", help="Print machine-readable JSON only."),
    ] = False,
) -> None:
    """Detect local hardware (CUDA/Apple Silicon/CPU) and optionally set up zero-cloud offline ASR."""
    res = run_asr_setup(install=install, model_size=model)
    if as_json:
        typer.echo(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        hw = res.get("hardware") or {}
        rec = res.get("recommended") or {}
        typer.secho(
            f"Hardware: {hw.get('platform')} / {hw.get('machine')} · "
            f"{hw.get('cpu_count')} CPU · {hw.get('ram_gb') or '?'}GB RAM · "
            f"accel={hw.get('accelerator')}"
            + (f" ({hw.get('gpu_name')})" if hw.get("gpu_name") else ""),
            fg=typer.colors.CYAN,
        )
        typer.echo(f"ASR Ready: {res.get('ready')} (backend={res.get('backend')})")
        typer.echo(
            f"Recommended: {rec.get('backend')} model={rec.get('model_size')} "
            f"({rec.get('device')}/{rec.get('compute_type')}) — {rec.get('reason')}"
        )
        for step in res.get("next_steps") or []:
            typer.echo(f"  - {step}")
        if not res.get("ok", True):
            typer.secho(str(res.get("error") or "ASR setup failed."), fg=typer.colors.RED, err=True)
            raise typer.Exit(code=1)


@app.command("clean")
def clean_cmd(
    all_files: Annotated[bool, typer.Option("--all", help="Delete all cached metadata and extracted media files (keeps login-state.json).")] = False,
) -> None:
    """Clean expired (or all) local metadata cache and extracted FFmpeg media files."""
    client = BiliClient()
    res = client.cleanup_storage(force_all=all_files)
    typer.echo(json.dumps(res, ensure_ascii=False, indent=2))


@app.command("mcp")
def mcp_cmd() -> None:
    """Start the FastMCP stdio server."""
    run_mcp()


@app.command("ui")
def ui_cmd(
    port: Annotated[int, typer.Option("--port", "-p", help="Localhost port to bind (default 8765).")] = 8765,
    open_browser: Annotated[bool, typer.Option("--open/--no-open", help="Open the local UI in your default browser.")] = True,
) -> None:
    """Launch the local read-only AGY Bili visual workbench on 127.0.0.1."""
    import webbrowser

    from agy_bili.sidecar_server import SidecarApp

    srv = SidecarApp(port=port)
    url = f"{srv.origin}/?token={srv.generated_token}"
    typer.echo(f"AGY Bili Workbench listening at {url}")
    if open_browser:
        webbrowser.open(url)
    srv.serve_forever()
