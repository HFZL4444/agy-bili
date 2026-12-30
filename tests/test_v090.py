"""Unit tests for v0.9.0: errata radar 2.0, anti-zero-recall FTS5 + semantic RRF, cross-video vault compare, vault schema migration, read-only feed/popular/rank, and long-video token-saving tips."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from agy_bili.cli import app as cli_app
from agy_bili.client import BiliClient, _extract_video_tags, _resolve_rank_rid
from agy_bili.errata import classify_comment_signals, extract_comment_radar, render_errata_markdown
from agy_bili.vault import KnowledgeVault, fuse_rrf


def test_errata_radar_classification_and_markdown() -> None:
    kind, kinds, ts = classify_comment_signals("勘误一下 12:35 这里新法已修订，旧口诀不要用了")
    assert kind == "errata"
    assert "errata" in kinds and "pitfall" in kinds and "timestamp" in kinds
    assert ts == ["12:35"]

    none_kind, _, _ = classify_comment_signals("哈哈哈太可爱了支持UP")
    assert none_kind is None

    pinned = [
        {"rpid": 1, "author": "UP主", "likes": 88, "time": "2026-12-30", "content": "置顶勘误：03:20 口误说反了，以字幕为准"}
    ]
    comments = [
        {"rpid": 2, "author": "路人", "likes": 5, "time": "2026-12-30", "content": "打卡签到"},
        {
            "rpid": 3,
            "author": "课代表",
            "likes": 210,
            "time": "2026-12-30",
            "content": "省流课代表总结：01:00 概念，08:15 避坑提示这步在3.12会报错",
            "top_replies": [
                {"rpid": 4, "author": "追更党", "likes": 20, "time": "2026-12-30", "content": "感谢避坑，旧版脚本确实已失效跑不通"}
            ],
        },
    ]
    radar = extract_comment_radar(pinned, comments, max_items=5)
    assert len(radar) == 3
    assert radar[0]["kind"] == "errata"
    md = "\n".join(render_errata_markdown(radar))
    assert "社区勘误与课代表避坑卡" in md
    assert "`03:20`" in md


def test_vault_schema_migration_relaxed_recall_compare_and_rrf(tmp_path: Path) -> None:
    # Simulate a legacy pre-v0.9.0 vault.db without `tags` column or `doc_vectors` table
    db_file = tmp_path / "vault.db"
    conn = sqlite3.connect(str(db_file))
    conn.executescript(
        """
        CREATE TABLE documents (
            doc_id TEXT PRIMARY KEY,
            kind TEXT NOT NULL,
            title TEXT NOT NULL,
            author TEXT NOT NULL DEFAULT '',
            url TEXT NOT NULL DEFAULT '',
            pubdate TEXT NOT NULL DEFAULT '',
            duration TEXT NOT NULL DEFAULT '',
            body_text TEXT NOT NULL DEFAULT '',
            updated_at REAL NOT NULL
        );
        CREATE VIRTUAL TABLE documents_fts USING fts5(
            doc_id UNINDEXED, title_tok, author_tok, body_tok, tokenize='unicode61'
        );
        """
    )
    conn.close()

    vault = KnowledgeVault(tmp_path)
    vault.upsert_document(
        doc_id="video:BV1Law000001:p1",
        kind="video",
        title="李佳行政法精讲：行政行为无效与撤销",
        author="李佳老师",
        url="https://www.bilibili.com/video/BV1Law000001/?p=1",
        pubdate="2026-11-01 10:00",
        duration="45:00",
        tags=["知识", "行政法", "法考"],
        body_text="[05:12] 重大且明显违法导致行政行为无效，自始没有法律效力。\n[12:40] 一般违法情形属于可撤销行政行为。",
    )
    vault.upsert_document(
        doc_id="video:BV1Law000002:p1",
        kind="video",
        title="卞老师行政法课堂：撤销判决与确认无效对比",
        author="卞修全",
        url="https://www.bilibili.com/video/BV1Law000002/?p=1",
        pubdate="2026-12-01 10:00",
        duration="50:00",
        tags=["知识", "行政法"],
        body_text="[08:30] 行政行为撤销后原则上溯及既往，而确认无效不受起诉期限限制。",
    )

    # Conversational long query containing extra words not verbatim in subtitles must still recall via relaxed BM25
    res = vault.search("行政行为无效和撤销到底有什么核心区别", limit=5)
    assert res["returned_count"] == 2
    assert any(h["time"] == "05:12" for h in res["results"][0]["hits"] + res["results"][1]["hits"])

    # Cross-video viewpoint comparison groups both authors with clickable ?t= jump links
    cmp_res = vault.compare("行政行为无效 撤销", limit=5)
    assert cmp_res["source"] == "vault_compare"
    assert cmp_res["matched_videos"] == 2
    assert cmp_res["distinct_authors"] == 2
    assert any("?p=1&t=" in pt["jump_url"] for e in cmp_res["entries"] for pt in e["points"])

    # Browse facets
    br = vault.browse(kind="video")
    assert br["facets"]["kinds"]["video"] == 2
    assert len(br["facets"]["authors"]) == 2

    # Optional vector storage + RRF fusion
    vault.upsert_vector("video:BV1Law000001:p1", "test-embed", [1.0, 0.0])
    vault.upsert_vector("video:BV1Law000002:p1", "test-embed", [0.0, 1.0])
    assert vault.stats()["vectors"] == 2
    hybrid = vault.search("行政行为", limit=5, semantic=True, query_vector=[0.0, 1.0])
    assert hybrid["match_mode"] == "hybrid_rrf"
    assert fuse_rrf(["a", "b"], ["b", "c"])[0] == "b"


def test_video_tags_and_rank_rid_resolution() -> None:
    tags = _extract_video_tags(
        {"tname_v2": "科学科普", "tname": "知识", "dynamic": "分享 #行政法# 和 #开源插件# 以及 #知识#"}
    )
    assert tags == ["科学科普", "知识", "行政法", "开源插件"]
    assert _resolve_rank_rid(None) == 0
    assert _resolve_rank_rid("知识") == 36
    assert _resolve_rank_rid("tech") == 188
    assert _resolve_rank_rid("36") == 36
    with pytest.raises(ValueError):
        _resolve_rank_rid("unknown_cat_xyz")


@pytest.mark.asyncio
async def test_long_video_token_saving_tip_and_readonly_feeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cli = BiliClient(data_dir=tmp_path)
    long_cues = [{"start": float(i * 10), "end": float(i * 10 + 8), "text": f"长课知识点第{i}段讲解内容" * 4} for i in range(250)]
    bundle: dict[str, Any] = {
        "content_type": "video",
        "bvid": "BV1Long00001",
        "aid": 77,
        "cid": 88,
        "url": "https://www.bilibili.com/video/BV1Long00001/?p=1",
        "title": "45分钟长课",
        "uploader": "Prof",
        "uploader_mid": 1,
        "pubdate": "2026-12-30 10:00",
        "duration_sec": 2700,
        "duration_text": "45:00",
        "part": 1,
        "total_parts": 1,
        "part_title": "P1",
        "pages": [],
        "ugc_season": None,
        "tags": ["知识"],
        "desc": "",
        "stats": {},
        "chapters": [],
        "ai_summary": None,
        "subtitle_source": "zh (中文)",
        "subtitle_tracks": ["zh (中文)"],
        "subtitle_note": "",
        "cues": long_cues,
        "logged_in": True,
        "session_refresh": {"checked": True, "refreshed": False},
    }
    cli._write_cache("video_BV1Long00001_p1", bundle)

    full_res = await cli.extract_video("BV1Long00001", max_chars=2000)
    assert "token_saving_tip" in full_res

    ov_res = await cli.extract_video("BV1Long00001", overview=True, max_chars=2000)
    assert "token_saving_tip" not in ov_res

    # Mock HTTP responses for feed / popular / rank
    class _FakeResp:
        def __init__(self, payload: dict[str, Any]) -> None:
            self._p = payload

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, Any]:
            return self._p

    class _FakeClient:
        async def __aenter__(self) -> _FakeClient:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def get(self, url: str, params: dict[str, Any] | None = None) -> _FakeResp:
            if "web-dynamic/v1/feed/all" in url:
                return _FakeResp(
                    {
                        "code": 0,
                        "data": {
                            "items": [
                                {
                                    "modules": {
                                        "module_author": {"name": "硬核UP", "mid": 42, "pub_ts": 1798500000},
                                        "module_dynamic": {
                                            "major": {
                                                "archive": {
                                                    "bvid": "BV1Feed00001",
                                                    "title": "关注动态新投稿",
                                                    "cover": "//i0.hdslb.com/a.jpg",
                                                    "duration_text": "12:34",
                                                    "stat": {"play": "1.2万"},
                                                }
                                            }
                                        },
                                    }
                                }
                            ]
                        },
                    }
                )
            if "web-interface/popular" in url:
                return _FakeResp(
                    {
                        "code": 0,
                        "data": {
                            "list": [
                                {
                                    "bvid": "BV1Pop000001",
                                    "title": "热门好视频",
                                    "owner": {"name": "热门UP"},
                                    "pic": "//i0.hdslb.com/p.jpg",
                                    "duration": 300,
                                    "pubdate": 1798500000,
                                    "stat": {"view": 99999},
                                    "tname": "科技",
                                    "rcmd_reason": {"content": "很多人点赞"},
                                }
                            ]
                        },
                    }
                )
            raise AssertionError(f"Unexpected URL: {url}")

    async def fake_wbi_get(_c: Any, url: str, params: dict[str, Any]) -> dict[str, Any]:
        assert "ranking/v2" in url and params["rid"] == 36
        return {
            "code": 0,
            "data": {
                "list": [
                    {
                        "bvid": "BV1Rank00001",
                        "title": "知识区榜首",
                        "owner": {"name": "科普UP"},
                        "pic": "//i0.hdslb.com/r.jpg",
                        "duration": 600,
                        "pubdate": 1798500000,
                        "stat": {"view": 500000},
                        "tname": "知识",
                    }
                ]
            },
        }

    class _FakeState:
        is_logged_in = True
        mid = 123

    async def fake_session() -> tuple[Any, dict[str, Any]]:
        return _FakeState(), {"checked": True, "refreshed": False}

    async def fake_authed(_state: Any, timeout: float = 20.0) -> _FakeClient:
        return _FakeClient()

    monkeypatch.setattr(cli.auth, "ensure_fresh_session", fake_session)
    monkeypatch.setattr(cli, "_build_authed_client", fake_authed)
    monkeypatch.setattr(cli, "_wbi_get", fake_wbi_get)

    feed_res = await cli.list_videos(source="feed", limit=5)
    assert feed_res["source"] == "feed" and feed_res["videos"][0]["bvid"] == "BV1Feed00001"

    pop_res = await cli.list_videos(source="popular", limit=5)
    assert pop_res["source"] == "popular" and pop_res["videos"][0]["reason"] == "很多人点赞"

    rank_res = await cli.list_videos(source="rank", target="知识", limit=5)
    assert rank_res["source"] == "rank" and rank_res["rid"] == 36 and rank_res["videos"][0]["rank"] == 1


def test_cli_vault_compare(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGY_BILI_HOME", str(tmp_path))
    monkeypatch.delenv("AGY_BILI_PROFILE", raising=False)
    v = KnowledgeVault(tmp_path)
    v.upsert_document(
        doc_id="video:BV1Cli000001:p1",
        kind="video",
        title="Python性能优化实战",
        author="Author1",
        url="https://www.bilibili.com/video/BV1Cli000001/",
        body_text="[02:10] 使用延迟导入降低Python冷启动内存。",
    )
    runner = CliRunner()
    res = runner.invoke(cli_app, ["vault", "Python冷启动优化", "--compare"])
    assert res.exit_code == 0
    data = json.loads(res.stdout)
    assert data["source"] == "vault_compare"
    assert data["matched_videos"] == 1
