"""Unit tests for v0.7.0: structured error envelopes, illustrated study pack, Anki CSV, incremental series sync, and favorites export."""

from __future__ import annotations

import csv
import json
import threading
import urllib.request
from pathlib import Path

from agy_bili.client import BiliClient
from agy_bili.errors import classify_error
from agy_bili.sidecar_server import SidecarApp
from agy_bili.study_pack import (
    extract_anki_cards_from_bundle,
    render_study_markdown_sections,
    write_anki_csv,
)


def test_structured_error_classifier_codes_and_retryability() -> None:
    e_auth = classify_error(RuntimeError("Account not logged in (-101)"))
    assert e_auth["ok"] is False
    assert e_auth["error_code"] == "AUTH_REQUIRED"
    assert e_auth["retryable"] is False
    assert "bili_login" in e_auth["repair_hint"]

    e_412 = classify_error(RuntimeError("HTTP 412 Precondition Failed from Bilibili"))
    assert e_412["error_code"] == "BILI_412"
    assert e_412["retryable"] is True

    e_ff = classify_error(RuntimeError("FFmpeg not found on PATH"))
    assert e_ff["error_code"] == "FFMPEG_MISSING"
    assert e_ff["retryable"] is False

    e_url = classify_error(ValueError("Could not parse Bilibili URL"))
    assert e_url["error_code"] == "INVALID_URL"
    assert e_url["retryable"] is False


async def test_mcp_tool_returns_structured_error_envelope() -> None:
    from agy_bili.mcp_server import bili_login

    raw = await bili_login(action="bogus_action")
    data = json.loads(raw)
    assert data["ok"] is False
    assert data["error_code"] == "INVALID_URL"
    assert data["retryable"] is False
    assert "error" in data and "repair_hint" in data


def test_study_markdown_and_anki_csv_export(tmp_path: Path) -> None:
    bundle = {
        "bvid": "BV1Study0001",
        "title": "行政法核心专题精讲",
        "part": 1,
        "total_parts": 1,
        "uploader": "法考讲师",
        "url": "https://www.bilibili.com/video/BV1Study0001/?p=1",
        "ai_summary": {
            "summary": "讲解行政许可设定权与听证程序。",
            "outline": [
                {
                    "title": "行政许可设定权",
                    "time": "02:10",
                    "points": [{"time": "02:30", "content": "法律、行政法规与地方性法规的设定边界"}],
                }
            ],
        },
        "chapters": [
            {"from": 120.0, "to": 300.0, "time": "02:00", "title": "设定权限划分"},
        ],
        "cues": [
            {"start": 130.0, "end": 136.0, "text": "法律可以设定各类行政许可。"},
            {"start": 150.0, "end": 156.0, "text": "尚未制定法律的，行政法规可以设定行政许可。"},
        ],
    }

    sections = render_study_markdown_sections(
        bundle=bundle,
        slides_rel_path="assets/BV1Study0001_p1_slides.jpg",
        slides_meta={"width": 1280, "height": 480, "timestamps": ["00:30", "02:10"]},
        peaks=[{"rank": 1, "seconds": 130.0, "time": "02:10", "danmaku_count": 42, "sample_danmaku": ["重点", "记笔记"]}],
    )
    rendered = "\n".join(sections)
    assert "![PPT板书去重拼图](assets/BV1Study0001_p1_slides.jpg)" in rendered
    assert "t=130" in rendered and "42条弹幕" in rendered

    cards = extract_anki_cards_from_bundle(bundle, slides_rel_path="assets/BV1Study0001_p1_slides.jpg")
    assert len(cards) >= 2
    assert "t=130" in cards[0]["back"]

    csv_path = tmp_path / "anki.csv"
    info = write_anki_csv(cards, csv_path)
    assert info["card_count"] == len(cards)
    with csv_path.open("r", encoding="utf-8-sig", newline="") as fh:
        rows = list(csv.reader(fh))
    assert rows[0] == ["Front", "Back", "Tags"]
    assert len(rows) == len(cards) + 1


async def test_incremental_series_sync_manifest_and_anki(tmp_path: Path, monkeypatch) -> None:
    import agy_bili.series as series_mod

    client = BiliClient(data_dir=tmp_path)
    out_dir = tmp_path / "course_out"
    export_calls: list[tuple[str, int]] = []

    outline_items = [
        {"index": 1, "bvid": "BV1Inc000001", "page": 1, "cid": 101, "title": "第一讲 导论", "duration": "10:00", "url": "https://www.bilibili.com/video/BV1Inc000001/?p=1"},
        {"index": 2, "bvid": "BV1Inc000001", "page": 2, "cid": 102, "title": "第二讲 原则", "duration": "12:00", "url": "https://www.bilibili.com/video/BV1Inc000001/?p=2"},
    ]

    async def _fake_outline(_cli, _url, *, prefer_season=True):
        return {
            "kind": "multipart",
            "series_id": "BV1Inc000001",
            "title": "增量同步测试课",
            "total_items": len(outline_items),
            "total_duration": "22:00",
            "items": list(outline_items),
        }

    async def _fake_export_info(bvid, *, page=None, **kwargs):
        p = int(page or 1)
        export_calls.append((bvid, p))
        bundle = {
            "bvid": bvid,
            "part": p,
            "total_parts": len(outline_items),
            "part_title": f"第{p}讲",
            "title": "增量同步测试课",
            "cid": 100 + p,
            "uploader": "tester",
            "url": f"https://www.bilibili.com/video/{bvid}/?p={p}",
            "cues": [{"start": 10.0, "end": 15.0, "text": f"第{p}讲核心知识点"}],
            "ai_summary": None,
            "chapters": [],
        }
        return {
            "bvid": bvid,
            "part": p,
            "title": f"第{p}讲",
            "filename": f"{bvid}_p{p}.md",
            "markdown": f"# 第{p}讲\n内容",
            "slides_rel": None,
            "peaks_count": 0,
            "_bundle": bundle,
        }

    async def _fake_fetch_bundle(bvid, *, page=None, **kwargs):
        p = int(page or 1)
        return {
            "bvid": bvid,
            "part": p,
            "total_parts": len(outline_items),
            "part_title": f"第{p}讲",
            "title": "增量同步测试课",
            "cid": 100 + p,
            "uploader": "tester",
            "url": f"https://www.bilibili.com/video/{bvid}/?p={p}",
            "cues": [{"start": 10.0, "end": 15.0, "text": f"第{p}讲核心知识点"}],
        }

    monkeypatch.setattr(series_mod, "fetch_series_outline", _fake_outline)
    monkeypatch.setattr(client, "export_markdown_note_info", _fake_export_info)
    monkeypatch.setattr(client, "fetch_video_bundle", _fake_fetch_bundle)

    # First run: exports 2 parts + manifest + Anki CSV
    r1 = await client.export_series_notes(
        "BV1Inc000001", output_dir=out_dir, incremental=True, anki_csv=True
    )
    assert r1["exported_count"] == 2
    assert r1["skipped_existing"] == 0
    assert Path(r1["manifest_file"]).is_file()
    assert Path(r1["anki_csv_path"]).is_file()
    assert r1["anki_card_count"] >= 2

    # Course adds Part 3 -> second incremental run skips P1 & P2 and only exports P3!
    outline_items.append(
        {"index": 3, "bvid": "BV1Inc000001", "page": 3, "cid": 103, "title": "第三讲 实务", "duration": "15:00", "url": "https://www.bilibili.com/video/BV1Inc000001/?p=3"}
    )
    export_calls.clear()
    r2 = await client.export_series_notes(
        "BV1Inc000001", output_dir=out_dir, incremental=True, anki_csv=True
    )
    assert r2["exported_count"] == 1
    assert r2["skipped_existing"] == 2
    assert r2["synced_total"] == 3
    assert export_calls == [("BV1Inc000001", 3)]
    idx_text = Path(r2["index_file"]).read_text(encoding="utf-8")
    assert "01_第一讲" in idx_text and "03_第三讲" in idx_text


async def test_export_favorites_md_csv_json_and_sidecar_endpoint(tmp_path: Path, monkeypatch) -> None:
    client = BiliClient(data_dir=tmp_path)

    async def _fake_list_videos(*, source="toview", target=None, limit=15, page=1, **kwargs):
        assert source == "fav"
        return {
            "source": "fav",
            "media_id": 314923773,
            "folder_title": "法学必看收藏",
            "total_count": 2,
            "page": page,
            "returned_count": 2,
            "videos": [
                {"bvid": "BV1Fav000001", "title": "民法典精讲", "uploader": "老师A", "duration": "45:00", "views": 12000, "fav_time": "2026-12-20", "url": "https://www.bilibili.com/video/BV1Fav000001/"},
                {"bvid": "BV1Fav000002", "title": "行政法专题", "uploader": "老师B", "duration": "32:10", "views": 8800, "fav_time": "2026-12-21", "url": "https://www.bilibili.com/video/BV1Fav000002/"},
            ],
        }

    monkeypatch.setattr(client, "list_videos", _fake_list_videos)

    res_md = await client.export_favorites("314923773", fmt="md", output_path=tmp_path / "fav.md")
    assert res_md["exported_count"] == 2
    assert "民法典精讲" in (tmp_path / "fav.md").read_text(encoding="utf-8")

    res_csv = await client.export_favorites("314923773", fmt="csv", output_path=tmp_path / "fav.csv")
    assert res_csv["exported_count"] == 2
    with (tmp_path / "fav.csv").open("r", encoding="utf-8-sig", newline="") as fh:
        rows = list(csv.reader(fh))
    assert rows[0][1] == "BVID" and len(rows) == 3

    res_json = await client.export_favorites("314923773", fmt="json", output_path=tmp_path / "fav.json")
    assert json.loads((tmp_path / "fav.json").read_text(encoding="utf-8"))["exported_count"] == 2
    assert res_json["format"] == "json"

    # Also verify Sidecar /api/export-fav endpoint
    app = SidecarApp(client=client, port=0, side_token="fav-tok")
    thread = threading.Thread(target=app.server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
    thread.start()
    try:
        req = urllib.request.Request(
            f"{app.origin}/api/export-fav",
            data=json.dumps({"target": "314923773", "format": "md"}).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-Sidecar-Token": "fav-tok"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
            assert payload["ok"] is True
            assert payload["exported_count"] == 2
    finally:
        app.close()
        thread.join(timeout=2.0)


def test_sidecar_clipboard_endpoint_and_html_bridge(tmp_path: Path, monkeypatch) -> None:
    import agy_bili.sidecar_server as sidecar_mod

    captured: list[str] = []

    def _fake_copy(text: str) -> tuple[bool, str]:
        captured.append(text)
        return True, "mock_os"

    monkeypatch.setattr(sidecar_mod, "_copy_to_os_clipboard", _fake_copy)

    client = BiliClient(data_dir=tmp_path)
    app = SidecarApp(client=client, port=0, side_token="clip-tok")
    thread = threading.Thread(target=app.server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
    thread.start()
    try:
        req = urllib.request.Request(
            f"{app.origin}/api/clipboard",
            data=json.dumps({"text": "用agy-bili总结这个视频"}).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-Sidecar-Token": "clip-tok"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
            assert payload["ok"] is True
            assert payload["copied"] is True
            assert payload["backend"] == "mock_os"
        assert captured == ["用agy-bili总结这个视频"]
    finally:
        app.close()
        thread.join(timeout=2.0)

    html = (Path(__file__).resolve().parent.parent / "sidecars" / "bili_pane" / "index.html").read_text(encoding="utf-8")
    assert "async function copyToClipboard" in html
    assert "/api/clipboard" in html
