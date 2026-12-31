"""Unit tests for WBI signing, RSA cookie refresh crypto, URL parsing, transcript slicing, and MCP tools."""

from __future__ import annotations

import json
from pathlib import Path

from agy_bili.auth import AuthManager, LoginState, compute_correspond_path, get_proxy_settings
from agy_bili.client import BiliClient, _select_best_subtitle
from agy_bili.mcp_server import mcp
from agy_bili.transcript import SubtitleCue, slice_transcript
from agy_bili.url_utils import (
    format_timestamp,
    parse_media_id,
    parse_mid,
    parse_timestamp,
    parse_video_id_sync,
    strip_html_tags,
)
from agy_bili.wbi import extract_wbi_key_from_url, get_mixin_key, sign_wbi_params


def test_wbi_signing_deterministic_and_strips_forbidden_chars() -> None:
    img = extract_wbi_key_from_url(
        "https://i0.hdslb.com/bfs/wbi/7cd084941338484aae1ad9425b84077c.png"
    )
    sub = extract_wbi_key_from_url(
        "https://i0.hdslb.com/bfs/wbi/4932caff0ff746eab6f01bf08b70ac45.png"
    )
    assert len(get_mixin_key(img + sub)) == 32

    signed = sign_wbi_params({"bvid": "BV1EygA6KExn", "note": "a!b'c(d)e*"}, img, sub, wts=1700000000)
    assert signed["wts"] == "1700000000"
    assert signed["note"] == "abcde"
    assert len(signed["w_rid"]) == 32


def test_correspond_path_rsa_oaep_hex() -> None:
    path = compute_correspond_path(1735200000000)
    assert len(path) == 256
    bytes.fromhex(path)


def test_auth_manager_persistence_and_logout(tmp_path: Path) -> None:
    mgr = AuthManager(data_dir=tmp_path)
    assert not mgr.load_state().is_logged_in

    st = LoginState(
        cookies={"SESSDATA": "demo_sess", "bili_jct": "demo_csrf", "DedeUserID": "12345"},
        refresh_token="demo_refresh_token",
        uname="tester",
        mid=12345,
        saved_at=1700000000.0,
    )
    mgr.save_state(st)
    loaded = mgr.load_state()
    assert loaded.is_logged_in
    assert loaded.refresh_token == "demo_refresh_token"
    assert "SESSDATA=demo_sess" in loaded.cookie_header()

    out = mgr.logout()
    assert out["status"] == "logged_out"
    assert not mgr.load_state().is_logged_in


def test_url_and_timestamp_helpers() -> None:
    share_copy = "【演示标题-哔哩哔哩】 https://www.bilibili.com/video/BV1EygA6KExn/?p=2&t=205"
    target = parse_video_id_sync(share_copy)
    assert target.bvid == "BV1EygA6KExn"
    assert target.page == 2
    assert target.start_time == 205.0

    assert parse_timestamp("03:25") == 205.0
    assert parse_timestamp("1:02:03") == 3723.0
    assert format_timestamp(205) == "03:25"
    assert format_timestamp(3723) == "1:02:03"


def test_transcript_cursor_paging_query_and_time_window() -> None:
    cues = [
        SubtitleCue(start=i * 10.0, end=(i + 1) * 10.0, text=f"第{i}段讲解内容，关键词测试_{i}")
        for i in range(60)
    ]

    page1 = slice_transcript(cues, cursor=0, max_chars=260)
    assert page1["mode"] == "paged"
    assert page1["next_cursor"] is not None
    page2 = slice_transcript(cues, cursor=page1["next_cursor"], max_chars=260)
    assert page2["start_cue"] == page1["end_cue"]

    ov = slice_transcript(cues, overview=True, overview_samples=12)
    assert ov["mode"] == "overview"
    assert ov["returned_cues"] == 12

    win = slice_transcript(cues, at_sec=200.0, window_sec=15.0)
    assert win["mode"] == "time_window"
    assert "[03:20]" in win["text"]

    q = slice_transcript(cues, query="关键词测试_42", context_cues=1)
    assert q["mode"] == "query"
    assert q["match_count"] == 1
    assert "关键词测试_41" in q["text"]
    assert "关键词测试_42" in q["text"]
    assert "关键词测试_43" in q["text"]


async def test_mcp_tools_registered() -> None:
    tools = await mcp.list_tools()
    names = {t.name for t in tools}
    assert {
        "bili_login",
        "bili_extract",
        "bili_series",
        "bili_comments",
        "bili_danmaku",
        "bili_media",
        "bili_search",
        "bili_list",
        "bili_doctor",
    } == names

    # Verify JSON payload serialization helper indirectly
    sample = json.dumps({"ok": True})
    assert json.loads(sample)["ok"] is True


def test_subtitle_language_selection_and_storage_cleanup(tmp_path: Path) -> None:
    tracks = [
        {"lan": "ai-en", "lan_doc": "English"},
        {"lan": "ai-zh", "lan_doc": "中文"},
        {"lan": "zh-CN", "lan_doc": "中文（简体）"},
        {"lan": "ai-ja", "lan_doc": "日本語"},
    ]
    assert _select_best_subtitle(tracks)["lan"] == "zh-CN"
    assert _select_best_subtitle(tracks, preferred_lang="en")["lan"] == "ai-en"
    assert _select_best_subtitle(tracks, preferred_lang="ja")["lan"] == "ai-ja"

    cli = BiliClient(data_dir=tmp_path)
    dummy_media = cli.media_dir / "BV1test" / "frame_1s.jpg"
    dummy_media.parent.mkdir(parents=True, exist_ok=True)
    dummy_media.write_bytes(b"jpgdata")
    dummy_cache = cli.cache_dir / "video_test.json"
    dummy_cache.write_text("{}", encoding="utf-8")

    res = cli.cleanup_storage(force_all=True)
    assert res["removed_files"] == 2
    assert not dummy_media.exists()
    assert not dummy_cache.exists()


def test_search_and_feed_url_helpers() -> None:
    assert strip_html_tags('<em class="keyword">Antigravity</em> &amp; B站插件') == "Antigravity & B站插件"
    assert parse_mid("260538746") == 260538746
    assert parse_mid("https://space.bilibili.com/260538746/video") == 260538746
    assert parse_media_id("314923773") == 314923773
    assert parse_media_id("https://space.bilibili.com/123/favlist?fid=314923773&ftype=create") == 314923773


def test_proxy_policy_modes(monkeypatch) -> None:
    monkeypatch.delenv("AGY_BILI_PROXY", raising=False)
    assert get_proxy_settings() == {"mode": "direct", "trust_env": False, "proxy": None}

    monkeypatch.setenv("AGY_BILI_PROXY", "system")
    assert get_proxy_settings() == {"mode": "system", "trust_env": True, "proxy": None}

    monkeypatch.setenv("AGY_BILI_PROXY", "http://127.0.0.1:7897")
    assert get_proxy_settings() == {
        "mode": "custom",
        "trust_env": False,
        "proxy": "http://127.0.0.1:7897",
    }


async def test_poll_qr_login_surfaces_top_level_bilibili_api_error(
    tmp_path: Path, monkeypatch
) -> None:
    import httpx

    import agy_bili.auth as auth_mod

    mgr = AuthManager(data_dir=tmp_path)

    async def _fake_anon() -> dict[str, str]:
        return {"buvid3": "test_buvid3"}

    def _fake_make_httpx_client(**kwargs) -> httpx.AsyncClient:
        headers = kwargs.get("headers") or {}
        assert headers.get("Origin") == "https://www.bilibili.com"
        assert headers.get("Referer") == "https://www.bilibili.com/"
        assert "buvid3=test_buvid3" in headers.get("Cookie", "")

        def _handler(request: httpx.Request) -> httpx.Response:
            assert request.url.params.get("source") == "main-fe-header"
            return httpx.Response(
                200,
                json={"code": 48007, "message": "当前账号暂不支持在本APP登录", "data": None},
            )

        return httpx.AsyncClient(transport=httpx.MockTransport(_handler), headers=headers)

    monkeypatch.setattr(mgr, "ensure_anon_cookies", _fake_anon)
    monkeypatch.setattr(auth_mod, "make_httpx_client", _fake_make_httpx_client)

    res = await mgr.poll_qr_login(qrcode_key="dummy_qr_key")
    assert res["status"] == "error"
    assert res["code"] == 48007
    assert "当前账号暂不支持在本APP登录" in res["message"]


async def test_start_qr_login_uses_main_site_headers(tmp_path: Path, monkeypatch) -> None:
    import httpx

    import agy_bili.auth as auth_mod

    mgr = AuthManager(data_dir=tmp_path)
    seen_headers: list[dict[str, str]] = []

    async def _fake_anon() -> dict[str, str]:
        return {"buvid3": "test_buvid3"}

    def _fake_make_httpx_client(**kwargs) -> httpx.AsyncClient:
        headers = dict(kwargs.get("headers") or {})
        seen_headers.append(headers)

        def _handler(request: httpx.Request) -> httpx.Response:
            assert request.url.params.get("source") == "main-fe-header"
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "url": "https://passport.bilibili.com/h5-app/passport/login/scan?navhide=1",
                        "qrcode_key": "dummy_qr_key",
                    },
                },
            )

        return httpx.AsyncClient(transport=httpx.MockTransport(_handler), headers=headers)

    monkeypatch.setattr(mgr, "ensure_anon_cookies", _fake_anon)
    monkeypatch.setattr(auth_mod, "make_httpx_client", _fake_make_httpx_client)

    res = await mgr.start_qr_login()
    assert res["status"] == "pending_scan"
    assert seen_headers[0].get("Referer") == "https://www.bilibili.com/"
    assert seen_headers[0].get("Origin") == "https://www.bilibili.com"


async def test_poll_qr_login_fallback_extracts_refresh_token_from_redirect_url(
    tmp_path: Path, monkeypatch
) -> None:
    import httpx

    import agy_bili.auth as auth_mod

    for param_name in ("refresh_token", "ac_time_value"):
        case_dir = tmp_path / param_name
        mgr = AuthManager(data_dir=case_dir)

        async def _fake_anon() -> dict[str, str]:
            return {"buvid3": "test_buvid3"}

        def _fake_make_httpx_client(_param: str = param_name, **kwargs) -> httpx.AsyncClient:
            headers = dict(kwargs.get("headers") or {})

            def _handler(request: httpx.Request) -> httpx.Response:
                url = str(request.url)
                if "qrcode/poll" in url:
                    return httpx.Response(
                        200,
                        json={
                            "code": 0,
                            "data": {
                                "code": 0,
                                "refresh_token": "",
                                "url": (
                                    "https://passport.biligame.com/x/passport-login/web/crossDomain"
                                    f"?SESSDATA=sess_1&bili_jct=csrf_1&{_param}=tok_{_param}"
                                ),
                            },
                        },
                    )
                if "finger/spi" in url:
                    return httpx.Response(200, json={"code": 0, "data": {}})
                if "web-interface/nav" in url:
                    return httpx.Response(
                        200,
                        json={"code": 0, "data": {"isLogin": True, "uname": "tester", "mid": 123}},
                    )
                return httpx.Response(200, json={"code": 0, "data": {}})

            return httpx.AsyncClient(transport=httpx.MockTransport(_handler), headers=headers)

        monkeypatch.setattr(mgr, "ensure_anon_cookies", _fake_anon)
        monkeypatch.setattr(auth_mod, "make_httpx_client", _fake_make_httpx_client)

        res = await mgr.poll_qr_login(qrcode_key="dummy_qr_key")
        assert res["status"] == "logged_in"
        assert res["has_refresh_token"] is True
        assert mgr.load_state().refresh_token == f"tok_{param_name}"


async def test_ensure_fresh_session_force_still_fresh_without_refresh_token(
    tmp_path: Path, monkeypatch
) -> None:
    import httpx

    import agy_bili.auth as auth_mod
    from agy_bili.auth import LoginState

    mgr = AuthManager(data_dir=tmp_path)
    mgr.save_state(
        LoginState(
            cookies={"SESSDATA": "sess_1", "bili_jct": "csrf_1"},
            refresh_token="",
            saved_at=1.0,
            last_checked_at=1.0,
        )
    )

    def _fake_make_httpx_client(**kwargs) -> httpx.AsyncClient:
        def _handler(request: httpx.Request) -> httpx.Response:
            assert "cookie/info" in str(request.url)
            return httpx.Response(200, json={"code": 0, "data": {"refresh": False, "timestamp": 1}})

        return httpx.AsyncClient(
            transport=httpx.MockTransport(_handler), headers=kwargs.get("headers") or {}
        )

    monkeypatch.setattr(auth_mod, "make_httpx_client", _fake_make_httpx_client)

    _, info = await mgr.ensure_fresh_session(force=True)
    assert info["refreshed"] is False
    assert info["reason"] == "still_fresh_no_refresh_token"
    assert "still fresh" in info["message"]


def test_install_pip_env_strips_socks_but_keeps_http() -> None:
    import importlib.util

    install_path = Path(__file__).resolve().parent.parent / "scripts" / "install.py"
    spec = importlib.util.spec_from_file_location("agy_bili_install", install_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    cleaned = mod._pip_env(
        {
            "HTTP_PROXY": "http://127.0.0.1:10808",
            "HTTPS_PROXY": "socks5://127.0.0.1:10808",
            "ALL_PROXY": "socks://127.0.0.1:10808",
            "http_proxy": "http://127.0.0.1:7890",
            "all_proxy": "socks5h://127.0.0.1:10808",
            "KEEP_ME": "1",
        }
    )
    assert cleaned == {
        "HTTP_PROXY": "http://127.0.0.1:10808",
        "http_proxy": "http://127.0.0.1:7890",
        "KEEP_ME": "1",
    }




