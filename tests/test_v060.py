"""Unit tests for v0.6.0: patch-aligned media_grid, SQLite FTS5 vault, URL guards, space/bangumi parsing, and ASR probe."""

from __future__ import annotations

import json
import threading
import urllib.request
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

from agy_bili.asr_fallback import detect_local_asr
from agy_bili.client import BiliClient
from agy_bili.media_grid import (
    SheetTile,
    align_patch,
    build_contact_sheet,
    compute_dhash,
    hamming_distance,
    is_dark_or_blank,
    select_distinct_slide_tiles,
    validate_media_stream_url,
)
from agy_bili.sidecar_server import SidecarApp
from agy_bili.url_utils import parse_bangumi_target_sync, parse_space_target_sync
from agy_bili.vault import KnowledgeVault


def _make_slide(seed: int, *, dark: bool = False) -> Image.Image:
    if dark:
        return Image.new("RGB", (320, 180), (4, 4, 6))
    img = Image.new("RGB", (320, 180), (240, 244, 248))
    draw = ImageDraw.Draw(img)
    # Draw distinct geometric blocks so different seeds yield distinct perceptual dHashes
    if seed % 4 == 0:
        draw.rectangle([10, 10, 160, 170], fill=(20, 40, 90))
        draw.rectangle([180, 90, 310, 170], fill=(220, 60, 80))
    elif seed % 4 == 1:
        draw.rectangle([0, 0, 320, 80], fill=(30, 120, 80))
        draw.ellipse([180, 90, 300, 170], fill=(40, 40, 40))
    elif seed % 4 == 2:
        draw.polygon([(10, 170), (160, 15), (310, 170)], fill=(180, 90, 20))
    else:
        draw.rectangle([150, 10, 310, 170], fill=(100, 30, 150))
        draw.rectangle([10, 10, 130, 70], fill=(10, 10, 10))
    return img


def test_ffmpeg_stream_url_security_guard() -> None:
    assert validate_media_stream_url(
        "https://upos-sz-mirrorcos.bilivideo.com/upgcxcode/12/34/demo.m4s?e=1"
    ).startswith("https://")
    assert validate_media_stream_url(
        "https://cn-bj-fx-01-02.bilivideo.cn/upgcxcode/12/34/demo.m4s"
    ).startswith("https://")

    for bad in (
        "file:///etc/passwd",
        "http://127.0.0.1:8080/secret.mp4",
        "http://192.168.1.1/admin",
        "http://169.254.169.254/latest/meta-data/",
        "https://localhost/test.mp4",
        "-i /etc/passwd",
        "https://evil.example.com/payload.txt",
        "concat:a.mp4|b.mp4",
    ):
        with pytest.raises(ValueError):
            validate_media_stream_url(bad)


def test_media_grid_dedup_and_patch_aligned_sheets(tmp_path: Path) -> None:
    assert align_patch(710, 32) % 32 == 0
    assert is_dark_or_blank(_make_slide(0, dark=True)) is True
    assert is_dark_or_blank(_make_slide(0, dark=False)) is False

    im_a = _make_slide(0)
    im_b = _make_slide(1)
    assert hamming_distance(compute_dhash(im_a), compute_dhash(im_a)) == 0
    assert hamming_distance(compute_dhash(im_a), compute_dhash(im_b)) >= 6

    # Feed dark frame + duplicate slides + distinct slides
    candidates = [
        SheetTile(seconds=1.0, label="00:01", image=_make_slide(0, dark=True)),
        SheetTile(seconds=5.0, label="00:05", image=_make_slide(0)),
        SheetTile(seconds=10.0, label="00:10", image=_make_slide(0)),  # dup
        SheetTile(seconds=20.0, label="00:20", image=_make_slide(1)),
        SheetTile(seconds=30.0, label="00:30", image=_make_slide(2)),
        SheetTile(seconds=40.0, label="00:40", image=_make_slide(3)),
    ]
    picked = select_distinct_slide_tiles(candidates, target_count=4)
    assert len(picked) == 4
    assert all(p.seconds != 1.0 for p in picked)

    # Test uniform sheet (slides / storyboard)
    u_out = tmp_path / "uniform.jpg"
    u_info = build_contact_sheet(picked, u_out, layout="uniform")
    assert u_info["patch_aligned"] is True
    assert u_info["width"] % 32 == 0 and u_info["height"] % 32 == 0
    assert u_out.is_file() and u_info["bytes"] > 1000

    # Test weighted sheet (peaks: Top-1/Top-2 hero + compact bottom row)
    for i, t in enumerate(picked):
        t.priority = float(10 - i)
        t.accent = i < 2
    w_out = tmp_path / "weighted.jpg"
    w_info = build_contact_sheet(picked, w_out, layout="weighted")
    assert w_info["patch_aligned"] is True
    assert w_info["grid"].startswith("weighted(2+")
    assert w_info["width"] % 32 == 0 and w_info["height"] % 32 == 0
    assert w_out.is_file()


def test_knowledge_vault_fts5_cjk_english_and_clear(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AGY_BILI_VAULT", "1")
    vault = KnowledgeVault(tmp_path)
    vault.index_video_bundle(
        {
            "bvid": "BV1law123456",
            "part": 2,
            "total_parts": 10,
            "part_title": "行政许可的撤回与撤销",
            "title": "2026行政法冲刺课",
            "uploader": "李佳老师",
            "pubdate": "2026-12-01 09:00",
            "duration_text": "45:00",
            "url": "https://www.bilibili.com/video/BV1law123456/?p=2",
            "desc": "重点辨析信赖保护原则",
            "cues": [
                {"start": 125.0, "end": 131.0, "text": "合法行政行为基于信赖保护原则撤回应当给予补偿"},
                {"start": 240.0, "end": 248.0, "text": "Antigravity MCP plugin workflow demo"},
            ],
        }
    )
    vault.index_fav_items(
        "法考精华",
        [{"bvid": "BV1fav999999", "title": "刑法总论因果关系总结", "uploader": "法考讲师", "duration": "30:00"}],
    )

    stats = vault.stats()
    assert stats["documents"] == 2

    res_cn = vault.search("信赖保护")
    assert res_cn["returned_count"] == 1
    assert res_cn["results"][0]["hits"][0]["time"] == "02:05"

    res_en = vault.search("Antigravity")
    assert res_en["returned_count"] == 1
    assert "MCP plugin" in res_en["results"][0]["hits"][0]["snippet"]

    res_fav = vault.search("因果关系")
    assert res_fav["returned_count"] == 1
    assert res_fav["results"][0]["kind"] == "fav"

    cleared = vault.clear()
    assert cleared["removed_documents"] == 2
    assert vault.stats()["documents"] == 0


def test_space_and_bangumi_url_parsers() -> None:
    bg1 = parse_bangumi_target_sync("https://www.bilibili.com/bangumi/play/ep123456")
    assert bg1 is not None and bg1.kind == "ep" and bg1.target_id == 123456

    bg2 = parse_bangumi_target_sync("https://www.bilibili.com/bangumi/play/ss28228")
    assert bg2 is not None and bg2.kind == "ss" and bg2.target_id == 28228

    sp1 = parse_space_target_sync("https://space.bilibili.com/208259")
    assert sp1 is not None and sp1.mid == 208259

    sp2 = parse_space_target_sync("https://space.bilibili.com/208259/video")
    assert sp2 is not None and sp2.mid == 208259

    # Lists & favlists should NOT be misclassified as plain space home
    assert parse_space_target_sync("https://space.bilibili.com/208259/lists/123?type=season") is None
    assert parse_space_target_sync("https://space.bilibili.com/208259/favlist?fid=999") is None


def test_local_asr_probe_and_sidecar_vault_endpoints(tmp_path: Path) -> None:
    asr = detect_local_asr()
    assert "available" in asr and "backend" in asr

    client = BiliClient(data_dir=tmp_path)
    client.vault.index_post(
        {
            "content_type": "opus",
            "post_id": "777888",
            "title": "配置勘误公告",
            "author": "画风之灵",
            "url": "https://www.bilibili.com/opus/777888",
            "content": "记得升级到agy-bili v0.6.0体验本地知识库",
        }
    )

    app = SidecarApp(client=client, port=0, side_token="vault-token")
    thread = threading.Thread(target=app.server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
    thread.start()
    try:
        req = urllib.request.Request(
            f"{app.origin}/api/vault?query=v0.6.0",
            headers={"X-Sidecar-Token": "vault-token"},
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            assert data["ok"] is True
            assert data["returned_count"] == 1
            assert data["results"][0]["kind"] == "opus"

        req_clr = urllib.request.Request(
            f"{app.origin}/api/vault/clear",
            data=b"{}",
            headers={"Content-Type": "application/json", "X-Sidecar-Token": "vault-token"},
            method="POST",
        )
        with urllib.request.urlopen(req_clr, timeout=5) as resp:
            clr = json.loads(resp.read().decode("utf-8"))
            assert clr["ok"] is True and clr["removed_documents"] == 1
    finally:
        app.close()
        thread.join(timeout=2.0)


async def test_compact_mcp_wire_json_and_slim_followup_page(tmp_path: Path) -> None:
    from agy_bili.mcp_server import _to_json

    client = BiliClient(data_dir=tmp_path)
    cues = [
        {"start": float(i * 5), "end": float(i * 5 + 4), "text": f"第{i}段课程内容测试，用于验证分页省流与紧凑载荷。"}
        for i in range(120)
    ]
    bundle = {
        "content_type": "video",
        "bvid": "BV1Slim00001",
        "aid": 1001,
        "cid": 2002,
        "url": "https://www.bilibili.com/video/BV1Slim00001/?p=1",
        "title": "分页省流测试课程",
        "uploader": "tester",
        "uploader_mid": 1,
        "pubdate": "2026-12-28 12:00",
        "duration_sec": 600,
        "duration_text": "10:00",
        "part": 1,
        "total_parts": 1,
        "part_title": "分页省流测试课程",
        "pages": [{"page": 1, "part": "分页省流测试课程", "duration": "10:00"}],
        "ugc_season": None,
        "desc": "较长的课程简介内容" * 20,
        "stats": {"view": 100, "like": 10, "coin": 5, "favorite": 8, "share": 1, "reply": 2, "danmaku": 3},
        "chapters": [],
        "ai_summary": None,
        "subtitle_source": "ai-zh",
        "subtitle_tracks": ["ai-zh"],
        "subtitle_note": "",
        "cues": cues,
        "logged_in": True,
        "session_refresh": {"checked": True, "refreshed": False},
    }
    client._write_cache("video_BV1Slim00001_p1", bundle)

    p0 = await client.extract_video("BV1Slim00001", cursor=0, max_chars=400)
    wire_p0 = _to_json(p0)
    parsed_p0 = json.loads(wire_p0)
    assert "\n" not in wire_p0
    assert "ugc_season" not in parsed_p0
    assert "session_refresh" not in parsed_p0
    assert "pages" not in parsed_p0  # single-part redundant array pruned

    next_cur = int(p0["transcript"]["next_cursor"])
    p1 = await client.extract_video("BV1Slim00001", cursor=next_cur, max_chars=400)
    assert p1.get("metadata_omitted") == "cursor>0"
    assert "desc" not in p1 and "stats" not in p1
    assert p1["transcript"]["start_cue"] == next_cur
