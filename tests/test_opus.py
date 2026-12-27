"""Unit tests for Bilibili dynamic/Opus and column article (`cv`) read-only parsing."""

from __future__ import annotations

from agy_bili.opus import clean_article_html, parse_opus_item
from agy_bili.url_utils import parse_post_target_sync


def test_parse_post_targets() -> None:
    p1 = parse_post_target_sync("https://www.bilibili.com/opus/102938475610293847")
    assert p1 is not None and p1.kind == "opus" and p1.post_id == "102938475610293847"

    p2 = parse_post_target_sync("https://t.bilibili.com/987654321098765432")
    assert p2 is not None and p2.kind == "opus" and p2.post_id == "987654321098765432"

    p3 = parse_post_target_sync("https://www.bilibili.com/read/cv34567890")
    assert p3 is not None and p3.kind == "article" and p3.post_id == "34567890"

    p4 = parse_post_target_sync("cv123456")
    assert p4 is not None and p4.kind == "article" and p4.post_id == "123456"

    assert parse_post_target_sync("https://www.bilibili.com/video/BV1EygA6KExn") is None


def test_parse_opus_item_with_images_video_and_repost() -> None:
    sample_item = {
        "id_str": "998877665544",
        "type": "DYNAMIC_TYPE_DRAW",
        "basic": {"comment_id_str": "33445566", "comment_type": 11},
        "modules": {
            "module_author": {"name": "开源UP主", "mid": 42, "pub_ts": 1735200000},
            "module_dynamic": {
                "desc": {"text": "补充说明：源码地址更新至v0.5.0"},
                "major": {
                    "opus": {
                        "title": "项目勘误公告",
                        "summary": {"text": "请更新配置文件中的版本号"},
                        "pics": [
                            {"url": "//i0.hdslb.com/bfs/new_dyn/demo1.png"},
                            {"url": "http://i0.hdslb.com/bfs/new_dyn/demo2.jpg"},
                        ],
                    },
                    "archive": {
                        "bvid": "BV1EygA6KExn",
                        "title": "配套教程视频",
                        "duration_text": "12:34",
                    },
                },
            },
            "module_stat": {
                "like": {"count": 120},
                "comment": {"count": 15},
                "forward": {"count": 8},
            },
        },
        "orig": {
            "id_str": "112233445566",
            "modules": {
                "module_author": {"name": "原作者"},
                "module_dynamic": {"desc": {"text": "原始动态内容"}},
            },
        },
    }

    parsed = parse_opus_item(sample_item)
    assert parsed["content_type"] == "opus"
    assert parsed["title"] == "项目勘误公告"
    assert parsed["author"] == "开源UP主"
    assert "源码地址更新至v0.5.0" in parsed["content"]
    assert "请更新配置文件" in parsed["content"]
    assert parsed["images"] == [
        "https://i0.hdslb.com/bfs/new_dyn/demo1.png",
        "https://i0.hdslb.com/bfs/new_dyn/demo2.jpg",
    ]
    assert parsed["attached_video"]["bvid"] == "BV1EygA6KExn"
    assert parsed["forwarded"]["post_id"] == "112233445566"
    assert parsed["comment_oid"] == 33445566
    assert parsed["comment_type"] == 11


def test_clean_article_html() -> None:
    html_doc = """
    <html><body>
    <script>window.__INITIAL_STATE__={"readInfo":{"content":"<h1>标题</h1><p>第一段&amp;重点</p><img data-src='//i0.hdslb.com/bfs/article/a.jpg'/><p>第二段内容</p>"}};(function(){})();</script>
    </body></html>
    """
    text, imgs, truncated = clean_article_html(html_doc, max_chars=200)
    assert truncated is False
    assert "标题" in text
    assert "第一段&重点" in text
    assert "第二段内容" in text
    assert imgs == ["https://i0.hdslb.com/bfs/article/a.jpg"]


def test_clean_article_html_modern_opus_redirect() -> None:
    html_doc = """
    <html><body>
    <script>window.__INITIAL_STATE__={"detail":{"modules":[{"module_type":"MODULE_TYPE_CONTENT","module_content":{"paragraphs":[{"text":{"nodes":[{"word":{"words":"第一段新版专栏正文"}}]}},{"pic":{"pics":[{"url":"//i0.hdslb.com/bfs/new_dyn/p1.png"}]}}]}}]}};(function(){})();</script>
    </body></html>
    """
    text, imgs, truncated = clean_article_html(html_doc, max_chars=200)
    assert truncated is False
    assert text == "第一段新版专栏正文"
    assert imgs == ["https://i0.hdslb.com/bfs/new_dyn/p1.png"]
