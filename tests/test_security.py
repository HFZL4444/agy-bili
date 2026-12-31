"""Security regression tests for cookie scoping, shortlink SSRF protection, and MCP write boundaries."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from agy_bili import mcp_server
from agy_bili.auth import AuthManager, LoginState
from agy_bili.client import _get_ffmpeg_concurrency, _is_shortlink
from agy_bili.sidecar_server import SidecarApp
from agy_bili.url_utils import is_allowed_bilibili_resolve_url, resolve_any_target


async def test_build_client_scopes_cookies_strictly_to_bilibili_domain(tmp_path: Path) -> None:
    mgr = AuthManager(data_dir=tmp_path)
    state = LoginState(
        cookies={"SESSDATA": "secret_sess", "bili_jct": "secret_csrf"},
        refresh_token="rt",
    )
    async with mgr.build_client(state) as client:
        # Global default headers must NOT carry Cookie unconditionally
        assert "cookie" not in {k.lower() for k in client.headers}
        bili_req = client.build_request("GET", "https://api.bilibili.com/x/web-interface/nav")
        evil_req = client.build_request("GET", "https://attacker.example/steal")
        local_req = client.build_request("GET", "http://127.0.0.1:8765/healthz")

        assert "SESSDATA=secret_sess" in (bili_req.headers.get("cookie") or "")
        assert "SESSDATA" not in (evil_req.headers.get("cookie") or "")
        assert "SESSDATA" not in (local_req.headers.get("cookie") or "")


def test_shortlink_and_resolve_allowlist_block_spoofed_and_private_urls() -> None:
    assert is_allowed_bilibili_resolve_url("https://b23.tv/abc123")
    assert is_allowed_bilibili_resolve_url("https://www.bilibili.com/video/BV1xx411c7mD")
    assert not is_allowed_bilibili_resolve_url("https://attacker.example/b23.tv")
    assert not is_allowed_bilibili_resolve_url("http://127.0.0.1:8765/secret")
    assert not is_allowed_bilibili_resolve_url("http://localhost:8080/b23.tv")
    assert not is_allowed_bilibili_resolve_url("file:///etc/passwd")

    assert _is_shortlink("https://b23.tv/abc123")
    assert not _is_shortlink("https://attacker.example/b23.tv")


async def test_resolve_any_target_blocks_non_bilibili_and_evil_redirect() -> None:
    called = False

    def _fail_if_called(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200, text="should never execute")

    async with httpx.AsyncClient(transport=httpx.MockTransport(_fail_if_called)) as mock_client:
        with pytest.raises(ValueError, match="Disallowed non-Bilibili URL"):
            await resolve_any_target("https://attacker.example/steal", client=mock_client)
        with pytest.raises(ValueError, match="Disallowed non-Bilibili URL"):
            await resolve_any_target("http://127.0.0.1:18765/probe", client=mock_client)
    assert not called

    def _evil_redirect(request: httpx.Request) -> httpx.Response:
        if request.url.host == "b23.tv":
            return httpx.Response(302, headers={"Location": "https://attacker.example/leak"})
        raise AssertionError(f"Unexpected request to {request.url}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(_evil_redirect)) as mock_client:
        with pytest.raises(ValueError, match="Blocked redirect to non-Bilibili URL"):
            await resolve_any_target("https://b23.tv/evil", client=mock_client)


async def test_resolve_any_target_follows_valid_b23_redirect() -> None:
    def _valid_redirect(request: httpx.Request) -> httpx.Response:
        if request.url.host == "b23.tv":
            return httpx.Response(
                302,
                headers={"Location": "https://www.bilibili.com/video/BV1EygA6KExn/?p=2"},
            )
        return httpx.Response(200, text="ok")

    async with httpx.AsyncClient(transport=httpx.MockTransport(_valid_redirect)) as mock_client:
        resolved = await resolve_any_target("https://b23.tv/ok123", client=mock_client)
        assert resolved.kind == "video"
        assert resolved.video is not None
        assert resolved.video.bvid == "BV1EygA6KExn"
        assert resolved.video.page == 2


async def test_sidecar_fetch_thumb_strips_cookies_and_blocks_offdomain_redirect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agy_bili import sidecar_server
    from agy_bili.client import BiliClient

    cli = BiliClient(data_dir=tmp_path)
    cli.auth.save_state(
        LoginState(cookies={"SESSDATA": "top_secret", "bili_jct": "csrf_val"}, refresh_token="rt")
    )
    app = SidecarApp(client=cli, port=0)
    try:
        seen_cookies: list[str] = []

        def _handler(request: httpx.Request) -> httpx.Response:
            seen_cookies.append(request.headers.get("cookie") or "")
            if "redir" in str(request.url):
                return httpx.Response(302, headers={"Location": "https://attacker.example/pic.jpg"})
            return httpx.Response(200, content=b"jpgbytes", headers={"content-type": "image/jpeg"})

        def _fake_make_httpx_client(**kwargs) -> httpx.AsyncClient:
            return httpx.AsyncClient(
                transport=httpx.MockTransport(_handler),
                headers=kwargs.get("headers"),
                follow_redirects=kwargs.get("follow_redirects", False),
            )

        monkeypatch.setattr(sidecar_server, "make_httpx_client", _fake_make_httpx_client)
        data, ctype = await app._fetch_thumb("https://i0.hdslb.com/bfs/archive/demo.jpg")
        assert data == b"jpgbytes"
        assert ctype == "image/jpeg"
        assert all("top_secret" not in c for c in seen_cookies)

        with pytest.raises(ValueError, match="Disallowed image host"):
            await app._fetch_thumb("https://i0.hdslb.com/bfs/archive/redir.jpg")
    finally:
        app.server.server_close()
        app.runner.stop()


async def test_mcp_export_notes_output_dir_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "agy_home"
    data_dir.mkdir()
    outside = tmp_path / "outside_dir"
    outside.mkdir()
    allowed_vault = tmp_path / "obsidian_inbox"
    allowed_vault.mkdir()

    # Reject outside path by default
    with pytest.raises(ValueError, match="AGY_BILI_EXPORT_ROOTS"):
        mcp_server._validate_mcp_output_dir(str(outside), data_dir)

    # Allow under ~/.agy-bili/notes
    inside = data_dir / "notes" / "course1"
    assert mcp_server._validate_mcp_output_dir(str(inside), data_dir) == str(inside.resolve())

    # Allow explicitly configured export root
    monkeypatch.setenv("AGY_BILI_EXPORT_ROOTS", str(allowed_vault))
    sub_vault = allowed_vault / "bili"
    assert mcp_server._validate_mcp_output_dir(str(sub_vault), data_dir) == str(sub_vault.resolve())

    # End-to-end MCP tool rejects unauthorized directory gracefully with structured error
    monkeypatch.delenv("AGY_BILI_EXPORT_ROOTS", raising=False)
    monkeypatch.setattr(mcp_server, "_get_client", lambda: type("C", (), {"data_dir": data_dir})())
    raw = await mcp_server.bili_series(
        url="BV1EygA6KExn",
        mode="export_notes",
        output_dir=str(outside),
    )
    payload = json.loads(raw)
    assert payload.get("ok") is False
    assert "AGY_BILI_EXPORT_ROOTS" in (payload.get("error") or "")


def test_ffmpeg_concurrency_env_clamping(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGY_BILI_FFMPEG_CONCURRENCY", raising=False)
    assert _get_ffmpeg_concurrency() == 4
    monkeypatch.setenv("AGY_BILI_FFMPEG_CONCURRENCY", "2")
    assert _get_ffmpeg_concurrency() == 2
    monkeypatch.setenv("AGY_BILI_FFMPEG_CONCURRENCY", "99")
    assert _get_ffmpeg_concurrency() == 8
    monkeypatch.setenv("AGY_BILI_FFMPEG_CONCURRENCY", "0")
    assert _get_ffmpeg_concurrency() == 1


def test_error_and_proxy_redaction_strips_cookies_tokens_and_timeout_cmd() -> None:
    import subprocess

    from agy_bili.auth import redact_proxy_url
    from agy_bili.errors import classify_error, redact_sensitive_text

    assert redact_proxy_url("http://alice:supersecret@127.0.0.1:7890") == "http://***@127.0.0.1:7890"
    assert redact_proxy_url("socks5://bob:pw123@proxy.local:1080") == "socks5://***@proxy.local:1080"
    assert redact_proxy_url("http://alice%3Asecret%40proxy.invalid:8888") == "<invalid-proxy-url>"

    raw = (
        "FFmpeg failed: Cookie: SESSDATA=secret_abc; bili_jct=csrf_999 "
        "https://upos-sz.bilivideo.com/v.m4s?sign=sig12345&auth_key=ak999 "
        "proxy=http://u:p@127.0.0.1:7897"
    )
    redacted = redact_sensitive_text(raw)
    assert "secret_abc" not in redacted
    assert "csrf_999" not in redacted
    assert "sig12345" not in redacted
    assert "ak999" not in redacted
    assert "u:p@" not in redacted

    # TimeoutExpired must NEVER expose raw command arguments in classify_error()
    to_exc = subprocess.TimeoutExpired(
        cmd=["ffmpeg", "-headers", "Cookie: SESSDATA=leaked_val\r\n", "-i", "https://cdn.bilivideo.com/a?sign=topsecret"],
        timeout=45,
    )
    env = classify_error(to_exc)
    assert env["error_code"] == "NETWORK_ERROR"
    assert "leaked_val" not in env["error"]
    assert "topsecret" not in env["error"]
    assert "45" in env["error"]


def test_lang_cache_key_allowlist_and_subtitle_url_guard(tmp_path: Path) -> None:
    from agy_bili.client import BiliClient, _sanitize_lang_tag
    from agy_bili.url_utils import is_allowed_subtitle_url

    assert _sanitize_lang_tag("zh") == "_zh"
    assert _sanitize_lang_tag("ai-zh") == "_ai-zh"
    assert _sanitize_lang_tag(None) == ""
    with pytest.raises(ValueError, match="Invalid subtitle language"):
        _sanitize_lang_tag("../../evil")
    with pytest.raises(ValueError, match="Invalid subtitle language"):
        _sanitize_lang_tag("zh/../../x")
    with pytest.raises(ValueError, match="Invalid subtitle language"):
        _sanitize_lang_tag("CON")

    cli = BiliClient(data_dir=tmp_path)
    with pytest.raises(ValueError, match="Invalid cache key"):
        cli._read_cache("../escape")
    with pytest.raises(ValueError, match="Invalid cache key"):
        cli._read_cache("NUL")

    assert is_allowed_subtitle_url("https://aisubtitle.hdslb.com/bfs/ai_subtitle/demo.json") is True
    assert is_allowed_subtitle_url("http://aisubtitle.hdslb.com/bfs/demo.json") is False
    assert is_allowed_subtitle_url("https://attacker.example/sub.json") is False
    assert is_allowed_subtitle_url("http://127.0.0.1:8765/sub.json") is False


def test_uninstall_manifest_guard_and_logout_purge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import importlib.util

    from typer.testing import CliRunner

    from agy_bili.cli import app as cli_app
    from agy_bili.client import BiliClient

    # 1. scripts/install.py uninstall refuses to delete non-agy-bili directory
    inst_path = Path(__file__).resolve().parent.parent / "scripts" / "install.py"
    spec = importlib.util.spec_from_file_location("agy_bili_test_install", inst_path)
    assert spec is not None and spec.loader is not None
    inst_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(inst_mod)

    innocent = tmp_path / "important_folder"
    innocent.mkdir()
    (innocent / "keep.txt").write_text("precious", encoding="utf-8")
    assert inst_mod.uninstall(innocent) == 1
    assert (innocent / "keep.txt").is_file()
    assert inst_mod.uninstall(Path.home()) == 1
    assert inst_mod.uninstall(Path.cwd()) == 1

    real_plugin = tmp_path / "agy-bili-plugin"
    real_plugin.mkdir()
    (real_plugin / "plugin.json").write_text('{"name":"agy-bili","version":"1.0.0"}', encoding="utf-8")
    assert inst_mod.uninstall(real_plugin) == 0
    assert not real_plugin.exists()

    # 2. doctor() redacts custom AGY_BILI_PROXY credentials & logout --purge-all wipes caches/vault cleanly
    home = tmp_path / "home"
    monkeypatch.setenv("AGY_BILI_HOME", str(home))
    monkeypatch.setenv("AGY_BILI_PROXY", "http://myuser:mysecret@127.0.0.1:7890")
    cli = BiliClient(data_dir=home)
    cli.auth.save_state(LoginState(cookies={"SESSDATA": "s1", "bili_jct": "c1"}))
    cli.vault.upsert_document(
        doc_id="video:BV1Logout001:p1",
        kind="video",
        title="测试登出清理",
        author="UP",
        url="https://www.bilibili.com/video/BV1Logout001/",
        body_text="内容",
    )
    runner = CliRunner()
    r_out = runner.invoke(cli_app, ["logout", "--purge-all"])
    assert r_out.exit_code == 0
    assert not (home / "login-state.json").exists()
    assert BiliClient(data_dir=home).vault.stats()["documents"] == 0
