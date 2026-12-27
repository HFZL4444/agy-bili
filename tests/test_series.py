"""Unit tests for multi-part video, collection/season, cross-P search, and batch Obsidian export."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from agy_bili.client import BiliClient
from agy_bili.series import (
    _match_cues_for_query,
    export_series_notes,
    extract_season_from_view,
    sanitize_filename,
    search_series_transcripts,
)
from agy_bili.url_utils import parse_series_target_sync


def test_parse_series_and_collection_urls() -> None:
    s1 = parse_series_target_sync("https://space.bilibili.com/12345/channel/collectiondetail?sid=6789")
    assert s1 is not None and s1.kind == "season" and s1.mid == 12345 and s1.season_id == 6789

    s2 = parse_series_target_sync("https://space.bilibili.com/12345/lists/6789?type=season")
    assert s2 is not None and s2.kind == "season" and s2.season_id == 6789

    s3 = parse_series_target_sync("https://space.bilibili.com/12345/channel/seriesdetail?sid=999")
    assert s3 is not None and s3.kind == "series" and s3.series_id == 999

    s4 = parse_series_target_sync("https://space.bilibili.com/12345/lists/999?type=series")
    assert s4 is not None and s4.kind == "series" and s4.series_id == 999

    s5 = parse_series_target_sync("https://www.bilibili.com/video/BV1EygA6KExn/?p=3")
    assert s5 is not None and s5.kind == "multipart" and s5.bvid == "BV1EygA6KExn" and s5.page == 3


def test_extract_season_from_view_and_filename_sanitize() -> None:
    view_data = {
        "owner": {"mid": 1001},
        "ugc_season": {
            "id": 555,
            "title": "行政法专题精讲",
            "intro": "2026精讲",
            "sections": [
                {
                    "title": "第一章",
                    "episodes": [
                        {"bvid": "BV1aaaaaaaa1", "aid": 1, "cid": 11, "title": "01 行政法基本原则", "arc": {"duration": 600}},
                        {"bvid": "BV1aaaaaaaa2", "aid": 2, "cid": 22, "title": "02 信赖保护原则", "arc": {"duration": 900}},
                    ],
                }
            ],
        },
    }
    season = extract_season_from_view(view_data)
    assert season is not None
    assert season["season_id"] == 555
    assert season["total_items"] == 2
    assert season["total_duration"] == "25:00"
    assert season["items"][1]["bvid"] == "BV1aaaaaaaa2"
    assert sanitize_filename("第1讲: 行政/许可?*<>|") == "第1讲_ 行政_许可"


def test_match_cues_for_query() -> None:
    cues = [
        {"start": 10.0, "end": 15.0, "text": "今天我们讲行政法基本原则"},
        {"start": 15.0, "end": 22.0, "text": "核心考点之一是信赖保护原则"},
        {"start": 22.0, "end": 30.0, "text": "注意区分撤回和撤销的补偿标准"},
    ]
    cnt, hits = _match_cues_for_query(cues, "信赖保护", context_cues=1)
    assert cnt == 1
    assert len(hits) == 1
    assert hits[0]["time"] == "00:15"
    assert "撤回和撤销" in hits[0]["snippet"]


async def test_search_series_and_batch_obsidian_export(tmp_path: Path, monkeypatch) -> None:
    client = BiliClient(data_dir=tmp_path)

    fake_outline = {
        "kind": "multipart",
        "series_id": "BV1course1234",
        "bvid": "BV1course1234",
        "title": "行政法期末冲刺",
        "total_items": 2,
        "total_duration_sec": 1200,
        "total_duration": "20:00",
        "items": [
            {"index": 1, "bvid": "BV1course1234", "page": 1, "title": "P1 绪论", "duration_sec": 600, "duration": "10:00", "url": "https://www.bilibili.com/video/BV1course1234/?p=1"},
            {"index": 2, "bvid": "BV1course1234", "page": 2, "title": "P2 行政行为", "duration_sec": 600, "duration": "10:00", "url": "https://www.bilibili.com/video/BV1course1234/?p=2"},
        ],
    }

    async def _fake_outline(_cli: Any, _url: str, **_kw: Any) -> dict[str, Any]:
        return fake_outline

    async def _fake_bundle(_url: str, *, page: int | None = None, **_kw: Any) -> dict[str, Any]:
        p = page or 1
        cues = (
            [{"start": 12.0, "end": 18.0, "text": "开篇导论说明课程结构"}]
            if p == 1
            else [{"start": 65.0, "end": 72.0, "text": "具体行政行为的公定力与确定力"}]
        )
        return {
            "bvid": "BV1course1234",
            "title": "行政法期末冲刺",
            "part": p,
            "total_parts": 2,
            "part_title": f"P{p}",
            "uploader": "法学院讲师",
            "pubdate": "2026-12-01 10:00",
            "duration_text": "10:00",
            "url": f"https://www.bilibili.com/video/BV1course1234/?p={p}",
            "subtitle_source": "ai-zh",
            "desc": "",
            "chapters": [],
            "ai_summary": None,
            "cues": cues,
        }

    monkeypatch.setattr("agy_bili.series.fetch_series_outline", _fake_outline)
    monkeypatch.setattr(client, "fetch_video_bundle", _fake_bundle)

    sr = await search_series_transcripts(client, "BV1course1234", "公定力")
    assert sr["scanned_count"] == 2
    assert sr["matched_items"] == 1
    assert sr["results"][0]["page"] == 2
    assert sr["results"][0]["hits"][0]["time"] == "01:05"

    out_dir = tmp_path / "obsidian_out"
    exp = await export_series_notes(client, "BV1course1234", output_dir=out_dir)
    assert exp["exported_count"] == 2
    idx_file = Path(exp["index_file"])
    assert idx_file.is_file()
    idx_text = idx_file.read_text(encoding="utf-8")
    assert "[[01_P1 绪论]]" in idx_text
    assert "[[02_P2 行政行为]]" in idx_text
    assert (out_dir / "02_P2 行政行为.md").is_file()
