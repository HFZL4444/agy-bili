#!/usr/bin/env python3
"""Automated local release benchmark & efficiency gate for agy-bili.

Measures and enforces budgets across three pillars after every local version build:
  1. Token / Quota efficiency (AGENTS.md, SKILL.md, MCP JSON Schema, live wire payloads)
  2. Memory footprint (idle MCP server RSS, video/vault peak heap, 12-frame slides peak heap)
  3. Read & processing speed (cold import, simulated concurrent cold fetch vs warm cache,
     2000-cue slicing, SQLite FTS5 vault query, 12-frame dHash + 32px contact sheet,
     plus optional --live Bilibili read check).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import subprocess
import sys
import tempfile
import time
import tracemalloc
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

HISTORY_FILE = Path.home() / ".agy-bili" / "bench-history.jsonl"

# Hard regression budgets (tune tighter as we optimize)
BUDGETS: dict[str, float] = {
    "agents_rule_bytes": 500,
    "mcp_desc_bytes": 1200,
    "mcp_schema_bytes": 7200,
    "idle_rss_mb": 115.0,
    "video_vault_peak_mb": 16.0,
    "slides_peak_mb": 35.0,
    "warm_cache_ms": 120.0,
    "hot_mem_cache_ms": 15.0,
    "asr_cache_hit_ms": 15.0,
    "timeline_align_ms": 10.0,
    "transcript_slice_ms": 30.0,
    "vault_search_ms": 120.0,
    "vault_compare_ms": 60.0,
    "vault_archive_roundtrip_ms": 350.0,
    "errata_radar_ms": 15.0,
    "slides_grid_ms": 1500.0,
    "cursor_followup_ratio": 0.30,  # cursor>0 metadata / cursor==0 metadata
}


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def estimate_tokens(text: str) -> int:
    """Conservative mixed CJK/ASCII token estimate (CJK ~1.35 chars/tok, ASCII ~3.8 chars/tok)."""
    if not text:
        return 0
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff" or "\u3000" <= ch <= "\u303f")
    other = len(text) - cjk
    return max(1, int(math.ceil(cjk / 1.35 + other / 3.8)))


def _measure_idle_mcp_subprocess() -> dict[str, float]:
    """Spawn a clean Python process to measure cold import latency and idle RSS."""
    probe = r"""
import ctypes, json, os, sys, time
t0 = time.perf_counter()
import agy_bili.mcp_server as m  # noqa: F401
import_ms = (time.perf_counter() - t0) * 1000.0
rss_mb = 0.0
if sys.platform == "win32":
    class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("cb", ctypes.c_ulong),
            ("PageFaultCount", ctypes.c_ulong),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
        ]
    pmc = PROCESS_MEMORY_COUNTERS()
    pmc.cb = ctypes.sizeof(pmc)
    k32 = ctypes.windll.kernel32
    k32.GetCurrentProcess.restype = ctypes.c_void_p
    psapi = ctypes.windll.psapi
    psapi.GetProcessMemoryInfo.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong]
    psapi.GetProcessMemoryInfo.restype = ctypes.c_bool
    h = k32.GetCurrentProcess()
    if psapi.GetProcessMemoryInfo(h, ctypes.byref(pmc), pmc.cb):
        rss_mb = pmc.WorkingSetSize / (1024 * 1024)
else:
    import resource
    ru = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    rss_mb = (ru / (1024 * 1024)) if sys.platform == "darwin" else (ru / 1024.0)
print(json.dumps({"import_ms": round(import_ms, 2), "idle_rss_mb": round(rss_mb, 2)}))
"""
    env = dict(os.environ)
    env["PYTHONPATH"] = str(SRC_DIR)
    proc = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        timeout=30,
        env=env,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        raise RuntimeError(f"Idle RSS subprocess probe failed: {proc.stderr.strip()}")
    return json.loads(proc.stdout.strip().splitlines()[-1])


async def _bench_schema_and_static() -> dict[str, Any]:
    from agy_bili.mcp_server import mcp

    agents_text = (REPO_ROOT / "rules" / "AGENTS.md").read_text(encoding="utf-8")
    skill_text = (REPO_ROOT / "skills" / "agy-bili" / "SKILL.md").read_text(encoding="utf-8")

    tools = await mcp.list_tools()
    schema_dicts = [
        t.model_dump(exclude_none=True) if hasattr(t, "model_dump") else {
            "name": t.name,
            "description": t.description or "",
            "inputSchema": getattr(t, "inputSchema", None) or getattr(t, "parameters", None) or {},
        }
        for t in tools
    ]
    schema_json = json.dumps(schema_dicts, ensure_ascii=False, separators=(",", ":"))
    desc_text = "".join(t.description or "" for t in tools)
    names_text = ",".join(t.name for t in tools)

    return {
        "tool_count": len(tools),
        "agents_rule_bytes": len(agents_text.encode("utf-8")),
        "agents_rule_tokens": estimate_tokens(agents_text),
        "skill_bytes": len(skill_text.encode("utf-8")),
        "skill_tokens": estimate_tokens(skill_text),
        "mcp_desc_bytes": len(desc_text.encode("utf-8")),
        "mcp_desc_tokens": estimate_tokens(desc_text),
        "mcp_schema_bytes": len(schema_json.encode("utf-8")),
        "mcp_schema_tokens": estimate_tokens(schema_json),
        "idle_context_tokens_lazy": estimate_tokens(agents_text) + estimate_tokens(names_text),
    }


def _make_synthetic_bundle(cue_count: int = 2000) -> dict[str, Any]:
    cues = [
        {
            "start": float(i * 3),
            "end": float(i * 3 + 2.8),
            "text": f"第{i}段知识点讲解：行政许可的设定权限与程序正当性原则分析，考点编号K{i % 40}。",
        }
        for i in range(cue_count)
    ]
    return {
        "content_type": "video",
        "bvid": "BV1Bench0001",
        "aid": 999999,
        "cid": 888888,
        "url": "https://www.bilibili.com/video/BV1Bench0001/?p=1",
        "title": "【法考系统精讲】行政法核心专题全解析（含重点法条与真题对比）",
        "uploader": "BenchmarkLecturer",
        "uploader_mid": 123456,
        "pubdate": "2026-12-01 10:00",
        "duration_sec": cue_count * 3,
        "duration_text": "1:40:00",
        "part": 1,
        "total_parts": 20,
        "part_title": "第一讲 行政许可与行政处罚",
        "pages": [
            {"page": idx + 1, "part": f"第{idx + 1}讲 专题精讲", "duration": "45:00"}
            for idx in range(20)
        ],
        "ugc_season": None,
        "desc": "这是一套面向法考与期末复习的完整课程简介，包含配套讲义目录与重点法条提示。" * 4,
        "stats": {
            "view": 128000,
            "like": 9500,
            "coin": 4200,
            "favorite": 16000,
            "share": 1800,
            "reply": 620,
            "danmaku": 3400,
        },
        "chapters": [
            {"from": i * 600.0, "to": (i + 1) * 600.0, "time": f"{i * 10:02d}:00", "title": f"第{i + 1}章"}
            for i in range(6)
        ],
        "ai_summary": {
            "summary": "系统梳理行政法基本原则、行政许可设定权及程序审查要点。",
            "outline": [
                {
                    "title": "一、行政许可的设定权",
                    "time": "05:00",
                    "points": [{"time": "06:15", "content": "法律、行政法规与地方性法规的权限划分"}],
                }
            ],
        },
        "subtitle_source": "ai-zh (中文（自动生成）)",
        "subtitle_tracks": ["ai-zh (中文（自动生成）)"],
        "subtitle_note": "",
        "cues": cues,
        "logged_in": True,
        "session_refresh": {"checked": True, "refreshed": False},
    }


async def _bench_video_vault_and_wire() -> dict[str, Any]:
    from agy_bili.client import BiliClient, _select_best_subtitle
    from agy_bili.mcp_server import _to_json
    from agy_bili.study_pack import align_slides_with_transcript
    from agy_bili.transcript import SubtitleCue, slice_transcript

    # Regression guard: human-uploaded 'zh' must strictly outrank 'ai-zh'
    best_sub = _select_best_subtitle(
        [{"lan": "ai-zh", "lan_doc": "中文（自动生成）"}, {"lan": "zh", "lan_doc": "中文"}]
    )
    if not best_sub or best_sub.get("lan") != "zh":
        raise RuntimeError(f"Subtitle priority regression: expected 'zh', got {best_sub!r}")

    bundle = _make_synthetic_bundle(2000)

    with tempfile.TemporaryDirectory(prefix="agy_bili_bench_") as td:
        tmp = Path(td)
        cli = BiliClient(data_dir=tmp)

        # Write cache so warm disk cache read path is exercised realistically
        cli._write_cache("video_BV1Bench0001_p1", bundle)
        cli._mem_cache.clear()

        # 1. Measure warm disk cache read vs hot in-memory follow-up read
        t0 = time.perf_counter()
        res_p0 = await cli.extract_video("BV1Bench0001", cursor=0, max_chars=4500)
        warm_cache_ms = (time.perf_counter() - t0) * 1000.0

        next_cursor = int((res_p0.get("transcript") or {}).get("next_cursor") or 50)
        th0 = time.perf_counter()
        res_p1 = await cli.extract_video("BV1Bench0001", cursor=next_cursor, max_chars=4500)
        hot_mem_cache_ms = (time.perf_counter() - th0) * 1000.0
        res_ov = await cli.extract_video("BV1Bench0001", overview=True, max_chars=4500)

        # 1b. Measure permanent local ASR cache zero-FFmpeg hit latency & timeline alignment
        cli._write_asr_cache(
            "BV1Bench0001",
            1,
            backend="faster-whisper (base)",
            language="zh",
            cues=bundle["cues"][:60],
        )
        ta0 = time.perf_counter()
        asr_res = await cli.extract_media("BV1Bench0001", mode="audio", transcribe="local")
        asr_cache_hit_ms = (time.perf_counter() - ta0) * 1000.0
        if not asr_res.get("asr_cache_hit"):
            raise RuntimeError("Expected instant asr_cache_hit=True on cached local ASR video.")

        ttl0 = time.perf_counter()
        aligned = align_slides_with_transcript(
            [float(i * 600) for i in range(9)], bundle["cues"], max_excerpt_chars=60
        )
        timeline_align_ms = (time.perf_counter() - ttl0) * 1000.0
        if len(aligned) != 9:
            raise RuntimeError(f"Unexpected timeline alignment count: {len(aligned)}")

        # 2. Measure 2000-cue transcript slicing + query
        cues = [SubtitleCue(start=c["start"], end=c["end"], text=c["text"]) for c in bundle["cues"]]
        ts0 = time.perf_counter()
        slice_transcript(cues, query="考点编号K19", context_cues=1)
        transcript_slice_ms = (time.perf_counter() - ts0) * 1000.0

        # 3. Measure SQLite FTS5 vault index + CJK/EN hybrid search
        tv0 = time.perf_counter()
        cli.vault.index_video_bundle(bundle)
        vault_index_ms = (time.perf_counter() - tv0) * 1000.0

        tq0 = time.perf_counter()
        vault_res = cli.vault.search("行政许可 考点编号K19", limit=8)
        vault_search_ms = (time.perf_counter() - tq0) * 1000.0

        # 3b. Measure conversational relaxed recall & cross-video compare + errata radar
        tc0 = time.perf_counter()
        cmp_res = cli.vault.compare("行政许可设定权限与程序正当性有什么区别", limit=6)
        vault_compare_ms = (time.perf_counter() - tc0) * 1000.0
        if not cmp_res.get("entries"):
            raise RuntimeError("Relaxed cross-video compare returned 0 entries on matching vault.")

        from agy_bili.errata import extract_comment_radar

        fake_comments = [
            {"rpid": i, "author": f"u{i}", "likes": i * 3, "time": "2026-12-30", "content": f"普通水评第{i}条"}
            for i in range(40)
        ] + [
            {"rpid": 901, "author": "课代表", "likes": 120, "time": "2026-12-30", "content": "课代表省流总结：05:10 行政许可设定权，12:30 勘误：2026年新法已修订！"},
            {"rpid": 902, "author": "避坑侠", "likes": 45, "time": "2026-12-30", "content": "避坑提醒：第3步接口已失效，运行报错请改用新版参数。"},
        ]
        te0 = time.perf_counter()
        radar_hits = extract_comment_radar([], fake_comments, max_items=6)
        errata_radar_ms = (time.perf_counter() - te0) * 1000.0
        if len(radar_hits) < 2:
            raise RuntimeError(f"Expected >=2 errata radar hits, got {len(radar_hits)}")

        # 3c. Measure v1.0 portable vault ZIP export + clean import roundtrip
        dst_cli = BiliClient(data_dir=tmp / "restored_node")
        tzip0 = time.perf_counter()
        zip_path = tmp / "portable_backup.zip"
        exp_info = cli.export_vault_archive(zip_path, fmt="zip")
        imp_info = dst_cli.import_vault_archive(Path(exp_info["path"]))
        vault_archive_roundtrip_ms = (time.perf_counter() - tzip0) * 1000.0
        if imp_info["imported_documents"] < 1 or imp_info["imported_asr_files"] < 1:
            raise RuntimeError(f"Unexpected vault roundtrip counts: {imp_info!r}")

        # 4. Measure peak Python heap memory separately via tracemalloc
        tracemalloc.start()
        await cli.extract_video("BV1Bench0001", cursor=0, max_chars=4500)
        cli.vault.index_video_bundle(bundle)
        cli.vault.search("行政许可 考点编号K19", limit=8)
        _, peak_bytes = tracemalloc.get_traced_memory()
        tracemalloc.stop()

    wire_p0 = _to_json(res_p0)
    wire_p1 = _to_json(res_p1)
    wire_ov = _to_json(res_ov)
    wire_vault = _to_json(vault_res)

    pretty_p0 = json.dumps(res_p0, ensure_ascii=False, indent=2)
    pretty_p0_bytes = len(pretty_p0.encode("utf-8"))
    wire_p0_bytes = len(wire_p0.encode("utf-8"))
    wire_p1_bytes = len(wire_p1.encode("utf-8"))
    wire_ov_bytes = len(wire_ov.encode("utf-8"))
    wire_vault_bytes = len(wire_vault.encode("utf-8"))

    # Measure cursor>0 metadata ratio (excluding transcript body so comparison is apples-to-apples)
    p0_meta = {k: v for k, v in json.loads(wire_p0).items() if k != "transcript"}
    p1_meta = {k: v for k, v in json.loads(wire_p1).items() if k != "transcript"}
    p0_meta_bytes = max(1, len(json.dumps(p0_meta, ensure_ascii=False, separators=(",", ":")).encode("utf-8")))
    p1_meta_bytes = len(json.dumps(p1_meta, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))

    return {
        "warm_cache_ms": round(warm_cache_ms, 2),
        "hot_mem_cache_ms": round(hot_mem_cache_ms, 2),
        "asr_cache_hit_ms": round(asr_cache_hit_ms, 2),
        "timeline_align_ms": round(timeline_align_ms, 2),
        "transcript_slice_ms": round(transcript_slice_ms, 2),
        "vault_index_ms": round(vault_index_ms, 2),
        "vault_search_ms": round(vault_search_ms, 2),
        "vault_compare_ms": round(vault_compare_ms, 2),
        "vault_archive_roundtrip_ms": round(vault_archive_roundtrip_ms, 2),
        "errata_radar_ms": round(errata_radar_ms, 2),
        "video_vault_peak_mb": round(peak_bytes / (1024 * 1024), 2),
        "wire_p0_bytes": wire_p0_bytes,
        "wire_p0_tokens": estimate_tokens(wire_p0),
        "wire_p0_compact_savings_pct": round((1.0 - wire_p0_bytes / max(1, pretty_p0_bytes)) * 100.0, 1),
        "wire_p1_bytes": wire_p1_bytes,
        "wire_p1_tokens": estimate_tokens(wire_p1),
        "p0_meta_bytes": p0_meta_bytes,
        "p1_meta_bytes": p1_meta_bytes,
        "cursor_followup_ratio": round(p1_meta_bytes / p0_meta_bytes, 3),
        "wire_ov_bytes": wire_ov_bytes,
        "wire_ov_tokens": estimate_tokens(wire_ov),
        "wire_vault_bytes": wire_vault_bytes,
        "wire_vault_tokens": estimate_tokens(wire_vault),
    }


def _bench_slides_grid() -> dict[str, Any]:
    from PIL import Image, ImageDraw

    from agy_bili.media_grid import SheetTile, build_contact_sheet, select_distinct_slide_tiles

    with tempfile.TemporaryDirectory(prefix="agy_bili_slides_") as td:
        out_jpg = Path(td) / "slides_bench.jpg"
        tracemalloc.start()
        t0 = time.perf_counter()

        tiles: list[SheetTile] = []
        try:
            for i in range(12):
                im = Image.new("RGB", (640, 360), (245, 247, 250))
                dr = ImageDraw.Draw(im)
                # Alternate distinct slides + near-duplicate frames
                slide_id = i // 2
                dr.rectangle([20 + slide_id * 35, 30, 580, 110 + slide_id * 28], fill=(30 + slide_id * 30, 64, 140))
                dr.rectangle([40, 150, 220 + slide_id * 55, 320], fill=(210, 80 + slide_id * 22, 95))
                tiles.append(SheetTile(seconds=float(i * 25), label=f"{i:02d}:00", image=im))

            picked = select_distinct_slide_tiles(tiles, target_count=6)
            info = build_contact_sheet(picked, out_jpg, layout="uniform")
        finally:
            for t in tiles:
                try:
                    t.image.close()
                except Exception:
                    pass

        slides_grid_ms = (time.perf_counter() - t0) * 1000.0
        _, peak_bytes = tracemalloc.get_traced_memory()
        tracemalloc.stop()

    return {
        "slides_grid_ms": round(slides_grid_ms, 2),
        "slides_peak_mb": round(peak_bytes / (1024 * 1024), 2),
        "slides_jpg_kb": round(info["bytes"] / 1024.0, 1),
        "slides_dims": f"{info['width']}x{info['height']}",
        "slides_patch_aligned": bool(info["patch_aligned"]),
    }


async def _bench_live_bilibili(bvid: str) -> dict[str, Any]:
    from agy_bili.client import BiliClient
    from agy_bili.mcp_server import _to_json

    with tempfile.TemporaryDirectory(prefix="agy_bili_live_") as td:
        # Share real login state if present, keep cache/vault isolated in temp dir
        cli = BiliClient(data_dir=Path(td))
        real_state = Path.home() / ".agy-bili" / "login-state.json"
        if real_state.is_file():
            (Path(td) / "login-state.json").write_bytes(real_state.read_bytes())

        t0 = time.perf_counter()
        cold = await cli.extract_video(bvid, overview=True, refresh_cache=True)
        cold_ms = (time.perf_counter() - t0) * 1000.0

        t1 = time.perf_counter()
        await cli.extract_video(bvid, overview=True, refresh_cache=False)
        warm_ms = (time.perf_counter() - t1) * 1000.0

        wire = _to_json(cold)
        return {
            "live_bvid": cold.get("bvid", bvid),
            "live_title": str(cold.get("title") or "")[:36],
            "live_cold_ms": round(cold_ms, 1),
            "live_warm_ms": round(warm_ms, 1),
            "live_wire_bytes": len(wire.encode("utf-8")),
            "live_wire_tokens": estimate_tokens(wire),
            "live_logged_in": bool(cold.get("logged_in")),
        }


def _load_previous_record() -> dict[str, Any] | None:
    if not HISTORY_FILE.is_file():
        return None
    lines = [ln.strip() for ln in HISTORY_FILE.read_text(encoding="utf-8").splitlines() if ln.strip()]
    if not lines:
        return None
    try:
        return json.loads(lines[-1])
    except Exception:
        return None


def _fmt_delta(curr: float, prev: float | None, unit: str = "", lower_is_better: bool = True) -> str:
    if prev is None:
        return ""
    diff = curr - prev
    if abs(diff) < 1e-6:
        return " (same)"
    sign = "+" if diff > 0 else ""
    tag = "BETTER" if (diff < 0 if lower_is_better else diff > 0) else "REGR"
    return f" ({sign}{diff:.2f}{unit} {tag})"


def main() -> int:
    _configure_stdio()
    parser = argparse.ArgumentParser(description="Run agy-bili token/memory/latency release self-check.")
    parser.add_argument("--live", nargs="?", const="BV1GJ411x7h7", default=None, help="Also benchmark live Bilibili fetch for BVID.")
    parser.add_argument("--record", action="store_true", help="Append snapshot to .bench-history.jsonl.")
    parser.add_argument("--strict", action="store_true", help="Exit non-zero if any budget threshold is exceeded.")
    parser.add_argument("--json", action="store_true", help="Print machine-readable JSON only.")
    args = parser.parse_args()

    from agy_bili import __version__

    sub = _measure_idle_mcp_subprocess()
    static_m = asyncio.run(_bench_schema_and_static())
    wire_m = asyncio.run(_bench_video_vault_and_wire())
    slides_m = _bench_slides_grid()

    metrics: dict[str, Any] = {
        "version": __version__,
        "timestamp": int(time.time()),
        **sub,
        **static_m,
        **wire_m,
        **slides_m,
    }
    if args.live:
        metrics.update(asyncio.run(_bench_live_bilibili(args.live)))

    prev = _load_previous_record()

    violations: list[str] = []
    for key, limit in BUDGETS.items():
        val = metrics.get(key)
        if isinstance(val, (int, float)) and val > limit:
            violations.append(f"{key}={val} > budget {limit}")

    if args.record:
        HISTORY_FILE.parent.mkdir(parents=True, exist_ok=True)
        with HISTORY_FILE.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(metrics, ensure_ascii=False) + "\n")

    if args.json:
        print(json.dumps({"metrics": metrics, "violations": violations}, ensure_ascii=False, indent=2))
        return 1 if (args.strict and violations) else 0

    def _p(k: str) -> float | None:
        return prev.get(k) if isinstance(prev, dict) and isinstance(prev.get(k), (int, float)) else None

    print(f"=== agy-bili v{__version__} Release Self-Check (Token / Memory / Latency) ===")
    print("\n[1] Token & Quota Efficiency")
    print(f"  rules/AGENTS.md      : {metrics['agents_rule_bytes']}B (~{metrics['agents_rule_tokens']} tok){_fmt_delta(metrics['agents_rule_bytes'], _p('agents_rule_bytes'), 'B')}")
    print(f"  MCP tools ({metrics['tool_count']}) desc  : {metrics['mcp_desc_bytes']}B (~{metrics['mcp_desc_tokens']} tok){_fmt_delta(metrics['mcp_desc_bytes'], _p('mcp_desc_bytes'), 'B')}")
    print(f"  MCP full JSON schema : {metrics['mcp_schema_bytes']}B (~{metrics['mcp_schema_tokens']} tok){_fmt_delta(metrics['mcp_schema_bytes'], _p('mcp_schema_bytes'), 'B')}")
    print(f"  Lazy idle context    : ~{metrics['idle_context_tokens_lazy']} tok/turn")
    print(f"  SKILL.md (on-demand) : {metrics['skill_bytes']}B (~{metrics['skill_tokens']} tok)")
    print(f"  bili_extract(p0)     : {metrics['wire_p0_bytes']}B (~{metrics['wire_p0_tokens']} tok), compact saves {metrics['wire_p0_compact_savings_pct']}% vs pretty JSON")
    print(f"  bili_extract(p1 meta): {metrics['p1_meta_bytes']}B vs p0 meta {metrics['p0_meta_bytes']}B (ratio={metrics['cursor_followup_ratio']})")
    print(f"  bili_extract(ov)     : {metrics['wire_ov_bytes']}B (~{metrics['wire_ov_tokens']} tok)")
    print(f"  vault.search wire    : {metrics['wire_vault_bytes']}B (~{metrics['wire_vault_tokens']} tok)")

    print("\n[2] Memory Footprint")
    print(f"  Idle MCP server RSS  : {metrics['idle_rss_mb']} MB (budget <= {BUDGETS['idle_rss_mb']} MB){_fmt_delta(metrics['idle_rss_mb'], _p('idle_rss_mb'), 'MB')}")
    print(f"  2000-cue+Vault peak  : {metrics['video_vault_peak_mb']} MB (budget <= {BUDGETS['video_vault_peak_mb']} MB){_fmt_delta(metrics['video_vault_peak_mb'], _p('video_vault_peak_mb'), 'MB')}")
    print(f"  12-frame slides peak : {metrics['slides_peak_mb']} MB (budget <= {BUDGETS['slides_peak_mb']} MB){_fmt_delta(metrics['slides_peak_mb'], _p('slides_peak_mb'), 'MB')}")

    print("\n[3] Read & Processing Latency")
    print(f"  MCP cold import      : {metrics['import_ms']} ms{_fmt_delta(metrics['import_ms'], _p('import_ms'), 'ms')}")
    print(f"  Warm disk cache read : {metrics['warm_cache_ms']} ms (budget <= {BUDGETS['warm_cache_ms']} ms){_fmt_delta(metrics['warm_cache_ms'], _p('warm_cache_ms'), 'ms')}")
    print(f"  Hot memory page read : {metrics['hot_mem_cache_ms']} ms (budget <= {BUDGETS['hot_mem_cache_ms']} ms)")
    print(f"  Local ASR cache hit  : {metrics['asr_cache_hit_ms']} ms (budget <= {BUDGETS['asr_cache_hit_ms']} ms)")
    print(f"  Slide×Cue alignment  : {metrics['timeline_align_ms']} ms (budget <= {BUDGETS['timeline_align_ms']} ms)")
    print(f"  2000-cue query slice : {metrics['transcript_slice_ms']} ms (budget <= {BUDGETS['transcript_slice_ms']} ms)")
    print(f"  Vault FTS5 index     : {metrics['vault_index_ms']} ms | CJK+EN search: {metrics['vault_search_ms']} ms (budget <= {BUDGETS['vault_search_ms']} ms)")
    print(f"  Vault cross-compare  : {metrics['vault_compare_ms']} ms (budget <= {BUDGETS['vault_compare_ms']} ms) | Errata radar: {metrics['errata_radar_ms']} ms")
    print(f"  Vault ZIP roundtrip  : {metrics['vault_archive_roundtrip_ms']} ms (budget <= {BUDGETS['vault_archive_roundtrip_ms']} ms)")
    print(f"  12-frame slides grid : {metrics['slides_grid_ms']} ms -> {metrics['slides_dims']} ({metrics['slides_jpg_kb']} KB, aligned={metrics['slides_patch_aligned']})")

    if args.live:
        print("\n[4] Live Bilibili Check")
        print(f"  Target               : {metrics['live_bvid']} ({metrics['live_title']})")
        print(f"  Cold fetch / Warm    : {metrics['live_cold_ms']} ms / {metrics['live_warm_ms']} ms (logged_in={metrics['live_logged_in']})")
        print(f"  Overview wire size   : {metrics['live_wire_bytes']}B (~{metrics['live_wire_tokens']} tok)")

    if violations:
        print("\n[WARN] Budget violations detected:")
        for v in violations:
            print(f"  - {v}")
        return 1 if args.strict else 0

    print("\n[PASS] All token, memory, and latency self-check budgets passed!")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
