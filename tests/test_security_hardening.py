"""Offline security regression tests for redaction, URL allowlisting, uninstall guard, and cache keys."""

from __future__ import annotations

import importlib.util
import json
import stat
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import unquote

import httpx
import pytest

import agy_bili.mcp_server as mcp_server_mod
from agy_bili.auth import LoginState, detect_system_proxy_env
from agy_bili.client import BiliClient, _normalize_subtitle_lang
from agy_bili.errors import (
    INVALID_PROXY_URL_PLACEHOLDER,
    classify_error,
    format_safe_proxy_url,
    redact_proxy_url,
    redact_sensitive_text,
)
from agy_bili.mcp_server import (
    _slim_doctor_for_mcp,
    _to_json,
    bili_doctor,
    bili_extract,
    bili_login,
)
from agy_bili.series import fetch_series_outline
from agy_bili.url_utils import (
    ALLOWED_RESOLVE_DOMAINS,
    ALLOWED_SUBTITLE_DOMAINS,
    fetch_checked_bilibili_url,
    resolve_any_target,
    validate_bilibili_url,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_install_module() -> Any:
    spec = importlib.util.spec_from_file_location(
        "agy_bili_install_script", REPO_ROOT / "scripts" / "install.py"
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _save_fake_login(cli: BiliClient, *, last_checked_at: float = 0.0) -> LoginState:
    st = LoginState(
        cookies={
            "SESSDATA": "sess_secret_token_xyz",
            "bili_jct": "jct_csrf_secret_987",
            "DedeUserID": "424242",
        },
        refresh_token="refresh_secret_token_abc",
        uname="tester",
        mid=424242,
        last_checked_at=last_checked_at,
    )
    cli.auth.save_state(st)
    return st


# ---------------------------------------------------------------------------
# 1. B1: Proxy URL reconstruction, status/refresh errors, and legacy cache
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw_url", "expected_safe", "expected_masked"),
    [
        ("http://alice:ZZSECRET@127.0.0.1:7897", "http://127.0.0.1:7897", "http://***@127.0.0.1:7897"),
        ("socks5h://bob:p@ss@10.0.0.2:1080", "socks5h://10.0.0.2:1080", "socks5h://***@10.0.0.2:1080"),
        ("http://proxy.invalid:8888/?token=ZZSECRET#frag", "http://proxy.invalid:8888", "http://proxy.invalid:8888"),
        ("http://[::1]:7897/path?x=ZZSECRET", "http://[::1]:7897", "http://[::1]:7897"),
        ("http://alice:ZZSECRET/raw@proxy.invalid:8888", INVALID_PROXY_URL_PLACEHOLDER, INVALID_PROXY_URL_PLACEHOLDER),
        ("http://alice:ZZSECRET?raw@proxy.invalid:8888", INVALID_PROXY_URL_PLACEHOLDER, INVALID_PROXY_URL_PLACEHOLDER),
        ("http://alice:ZZSECRET#raw@proxy.invalid:8888", INVALID_PROXY_URL_PLACEHOLDER, INVALID_PROXY_URL_PLACEHOLDER),
        ("http://alice:8888/raw@proxy.invalid:8888", INVALID_PROXY_URL_PLACEHOLDER, INVALID_PROXY_URL_PLACEHOLDER),
        ("http://alice:my ZZSECRET@proxy.invalid:8888", INVALID_PROXY_URL_PLACEHOLDER, INVALID_PROXY_URL_PLACEHOLDER),
        ("custom://alice:ZZSECRET@proxy.invalid:8888", INVALID_PROXY_URL_PLACEHOLDER, INVALID_PROXY_URL_PLACEHOLDER),
        ("http%3A%2F%2Falice%3AZZSECRET%40proxy.invalid%3A8888", INVALID_PROXY_URL_PLACEHOLDER, INVALID_PROXY_URL_PLACEHOLDER),
        ("http://alice%3Azzsecret%40proxy.invalid:8888", INVALID_PROXY_URL_PLACEHOLDER, INVALID_PROXY_URL_PLACEHOLDER),
    ],
)
def test_proxy_url_reconstruction_blocks_credentials_and_malformed_inputs(
    raw_url: str,
    expected_safe: str,
    expected_masked: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    safe = format_safe_proxy_url(raw_url)
    masked = redact_proxy_url(raw_url)
    assert safe == expected_safe
    assert masked == expected_masked
    for out in (safe, masked):
        low = out.lower()
        decoded = unquote(low)
        for token in ("zzsecret", "alice"):
            assert token not in low
            assert token not in decoded

    for env_key in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "https_proxy", "http_proxy", "all_proxy"):
        monkeypatch.delenv(env_key, raising=False)
    monkeypatch.setenv("HTTPS_PROXY", raw_url)
    env_dict = detect_system_proxy_env()
    assert env_dict
    assert env_dict["HTTPS_PROXY"] == expected_masked
    env_found = json.dumps(env_dict)
    env_low = env_found.lower()
    env_decoded = unquote(env_low)
    for token in ("zzsecret", "alice"):
        assert token not in env_low
        assert token not in env_decoded


@pytest.mark.asyncio
async def test_b1_malformed_proxy_and_proxy_error_never_leak_through_mcp_or_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGY_BILI_HOME", str(tmp_path))
    monkeypatch.setattr("agy_bili.asr_fallback.detect_local_asr", lambda **_kw: {"available": False, "backend": "none"})

    # Scenario A: Malformed AGY_BILI_PROXY triggering real httpx InvalidURL("Invalid port: 'TEST'")
    # Keeps REAL get_status() and ensure_fresh_session() logic!
    monkeypatch.setenv("AGY_BILI_PROXY", "http://alice:TEST/raw@proxy.test:8888")
    cli = BiliClient(data_dir=tmp_path)
    _save_fake_login(cli, last_checked_at=0.0)
    monkeypatch.setattr(mcp_server_mod, "_client", cli)

    doc_wire = await bili_doctor()
    status_wire = await bili_login(action="status")
    refresh_wire = await bili_login(action="refresh")

    for payload in (doc_wire, status_wire, refresh_wire):
        assert "TEST" not in payload
        assert "alice" not in payload
    assert json.loads(doc_wire)["proxy_url"] == INVALID_PROXY_URL_PLACEHOLDER
    assert json.loads(status_wire)["remote_error"] == "Invalid URL or proxy configuration"
    assert json.loads(refresh_wire)["error"] == "Invalid URL or proxy configuration"

    # Scenario B: Transport / client factory raises httpx.ProxyError embedding credentials
    monkeypatch.setenv("AGY_BILI_PROXY", "http://alice:TEST@proxy.test:8888/?token=TEST")

    def raise_proxy_error(*_args: Any, **_kwargs: Any) -> Any:
        raise httpx.ProxyError("Proxy connect failed to http://alice:TEST@proxy.test:8888/?token=TEST")

    monkeypatch.setattr(cli.auth, "build_client", raise_proxy_error)

    doc_wire_b = await bili_doctor()
    status_wire_b = await bili_login(action="status")
    refresh_wire_b = await bili_login(action="refresh")

    for payload in (doc_wire_b, status_wire_b, refresh_wire_b):
        assert "TEST" not in payload
        assert "alice" not in payload
    assert json.loads(doc_wire_b)["proxy_url"] == "http://proxy.test:8888"
    assert json.loads(status_wire_b)["remote_error"] == "Proxy connection error"
    assert json.loads(refresh_wire_b)["error"] == "Proxy connection error"

    # Scenario C: Legacy cache JSON on disk containing raw leaked error fields is sanitized on read & MCP wire
    legacy_cache = cli.cache_dir / "video_BV1Legacy0001_p1.json"
    legacy_cache.write_text(
        json.dumps(
            {
                "_cached_at": time.time(),
                "data": {
                    "bvid": "BV1Legacy0001",
                    "logged_in": True,
                    "session_refresh": {
                        "refreshed": False,
                        "reason": "exception",
                        "error": "Invalid port: 'TEST'",
                    },
                    "comments_warning": "ProxyError via http://alice:TEST@proxy.test:8888",
                    "subtitle_note": "Subtitle fetch warning: https://aisubtitle.hdslb.com/a.json?token=TEST",
                },
            }
        ),
        encoding="utf-8",
    )
    loaded = cli._read_cache("video_BV1Legacy0001_p1")
    assert loaded is not None
    loaded_json = json.dumps(loaded)
    mcp_json = _to_json(loaded)
    assert "TEST" not in loaded_json and "alice" not in loaded_json
    assert "TEST" not in mcp_json and "alice" not in mcp_json

    slim_doc = _slim_doctor_for_mcp(
        {
            "proxy_url": "http://alice:TEST/raw@proxy.test:8888",
            "auth": {"logged_in": True, "remote_error": "Invalid port: 'TEST'"},
        }
    )
    assert slim_doc["proxy_url"] == INVALID_PROXY_URL_PLACEHOLDER
    assert "TEST" not in _to_json(slim_doc)

    # Scenario D (R3 1.1): Encoded userinfo+separator treated as hostname by urlsplit
    monkeypatch.setenv("AGY_BILI_PROXY", "http://alice%3Azzsecret%40proxy.invalid:8888")
    doc_encoded = await bili_doctor()
    doc_encoded_low = doc_encoded.lower()
    assert json.loads(doc_encoded)["proxy_url"] == INVALID_PROXY_URL_PLACEHOLDER
    for tok in ("zzsecret", "alice"):
        assert tok not in doc_encoded_low
        assert tok not in unquote(doc_encoded_low)

    # Scenario E (R3 1.2): Legacy URL-less `Subtitle fetch warning:` across disk read + 2nd memory hit
    for idx, legacy_warning in enumerate(
        (
            "Subtitle fetch warning: Invalid port: 'zzsecret'",
            "Subtitle fetch warning: Cookie: foo=zzsecret",
            "Subtitle fetch warning: SESSDATA=zzsecret",
            "Subtitle fetch warning: socks5h://alice:zzsecret@proxy.invalid:1080",
            "No anonymous subtitles returned. SESSDATA=zzsecret",
        )
    ):
        bvid = f"BV1LegWarn0{idx}"
        cache_file = cli.cache_dir / f"video_{bvid}_p1.json"
        cache_file.write_text(
            json.dumps(
                {
                    "_cached_at": time.time(),
                    "data": {
                        "content_type": "video",
                        "bvid": bvid,
                        "aid": 100 + idx,
                        "cid": 200 + idx,
                        "title": "Legacy Cache",
                        "duration_sec": 30,
                        "cues": [],
                        "logged_in": True,
                        "subtitle_note": legacy_warning,
                    },
                }
            ),
            encoding="utf-8",
        )
        cli._mem_cache.clear()
        wire_disk = await bili_extract(bvid)
        wire_mem = await bili_extract(bvid)
        for wire in (wire_disk, wire_mem):
            low = wire.lower()
            assert "zzsecret" not in low
            assert "alice" not in low
            assert json.loads(wire)["subtitle_note"] == "Subtitle fetch failed"

    # Scenario F (R3 1.2): Refresh API non-zero business code echoing refresh_token=TEST
    def refresh_api_handler(request: httpx.Request) -> httpx.Response:
        if "/cookie/info" in request.url.path:
            return httpx.Response(200, json={"code": 0, "data": {"refresh": True, "timestamp": 1700000000000}})
        if "/correspond/1/" in request.url.path:
            return httpx.Response(200, text='<div id="1-name">corr_csrf_123</div>')
        if "/cookie/refresh" in request.url.path:
            return httpx.Response(
                200, json={"code": 86095, "message": "bad refresh_token=TEST from upstream"}
            )
        return httpx.Response(404)

    monkeypatch.setattr(
        cli.auth,
        "build_client",
        lambda *_a, **_kw: httpx.AsyncClient(transport=httpx.MockTransport(refresh_api_handler)),
    )
    refresh_err_wire = await bili_login(action="refresh")
    refresh_err_obj = json.loads(refresh_err_wire)
    assert refresh_err_obj["reason"] == "refresh_api_error"
    assert refresh_err_obj["code"] == 86095
    assert "TEST" not in refresh_err_wire
    assert "refresh_token" not in refresh_err_wire

    # Cache write/read shares the same sanitization for refresh_api_error
    cli._write_cache(
        "video_BV1RefCache01_p1",
        {
            "bvid": "BV1RefCache01",
            "session_refresh": {
                "refreshed": False,
                "reason": "refresh_api_error",
                "code": 86095,
                "message": "echo refresh_token=TEST",
            },
        },
    )
    raw_written = (cli.cache_dir / "video_BV1RefCache01_p1.json").read_text(encoding="utf-8")
    assert "TEST" not in raw_written and "refresh_token" not in raw_written
    assert "TEST" not in json.dumps(cli._read_cache("video_BV1RefCache01_p1"))

    # Scenario G (Final polish): Non-integer refresh error `code` (string/bool) must not leak
    def refresh_str_code_handler(request: httpx.Request) -> httpx.Response:
        if "/cookie/info" in request.url.path:
            return httpx.Response(200, json={"code": 0, "data": {"refresh": True, "timestamp": 1700000000000}})
        if "/correspond/1/" in request.url.path:
            return httpx.Response(200, text='<div id="1-name">corr_csrf_123</div>')
        if "/cookie/refresh" in request.url.path:
            return httpx.Response(
                200, json={"code": "refresh_token=TEST", "message": "raw=TEST"}
            )
        return httpx.Response(404)

    monkeypatch.setattr(
        cli.auth,
        "build_client",
        lambda *_a, **_kw: httpx.AsyncClient(transport=httpx.MockTransport(refresh_str_code_handler)),
    )
    str_code_wire = await bili_login(action="refresh")
    str_code_obj = json.loads(str_code_wire)
    assert str_code_obj["reason"] == "refresh_api_error"
    assert "code" not in str_code_obj
    assert str_code_obj["message"] == "Cookie refresh failed."
    assert "TEST" not in str_code_wire and "refresh_token" not in str_code_wire

    cli._write_cache(
        "video_BV1RefStr01_p1",
        {
            "bvid": "BV1RefStr01",
            "session_refresh": {
                "refreshed": False,
                "reason": "refresh_api_error",
                "code": "refresh_token=TEST",
                "message": "raw=TEST",
            },
        },
    )
    raw_str_written = (cli.cache_dir / "video_BV1RefStr01_p1.json").read_text(encoding="utf-8")
    assert "TEST" not in raw_str_written and "refresh_token" not in raw_str_written
    cli._mem_cache.clear()
    disk_str = cli._read_cache("video_BV1RefStr01_p1")
    mem_str = cli._read_cache("video_BV1RefStr01_p1")
    for obj in (disk_str, mem_str):
        assert obj is not None
        assert "code" not in obj["session_refresh"]
        assert "TEST" not in json.dumps(obj) and "refresh_token" not in json.dumps(obj)


# ---------------------------------------------------------------------------
# 2. B2: FFmpeg failure summaries, clean __context__, and redactor edge cases
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "sample",
    [
        'CoOKie: "foo=TEST"',
        'Authorization: "Bearer TEST"',
        "{'Cookie': 'foo=TEST', 'Accept': '*/*'}",
        '{"Authorization": "Bearer TEST"}',
        "-headers Cookie: foo=TEST",
        "-headers X-Custom: TEST -i file",
        "ffmpeg -headers X-Custom: TEST\n  X-Fold: TEST2 -i file",
        "Cookie: a=1\n    b=TEST\r\n\tc=TEST2\nNext: ok",
        "SESSDATA=left,TEST",
        "https://cdn.invalid/stream?sign=abc)TEST",
        "https://cdn.invalid/stream?unknown_key=TEST&other=1",
        "http://alice:TEST/raw@proxy.test:8888",
        "http://alice:TEST?xx@proxy.test:8888",
        "http://alice%3ATEST%40proxy.test:8888",
    ],
)
def test_redact_sensitive_text_covers_b2_edge_cases(sample: str) -> None:
    redacted = redact_sensitive_text(sample)
    assert "TEST" not in redacted
    wire = _to_json(classify_error(RuntimeError(sample)))
    assert "TEST" not in wire


def test_classify_error_timeout_http404_and_redirect_limit() -> None:
    timeout_exc = subprocess.TimeoutExpired(
        cmd=[
            "ffmpeg",
            "-headers",
            "Referer: https://www.bilibili.com/\r\nCookie: SESSDATA=sess_secret_token_xyz; bili_jct=jct_csrf_secret_987\r\n",
            "-i",
            "https://upos-sz.bilivideo.com/v.m4s?sign=sig_secret_123",
            "out.jpg",
        ],
        timeout=45,
    )
    env = classify_error(timeout_exc)
    assert env["error_code"] == "NETWORK_ERROR"
    assert env["retryable"] is True
    for secret in ("Cookie", "SESSDATA", "sess_secret_token_xyz", "bili_jct", "-headers", "sig_secret_123"):
        assert secret not in env["error"]

    # HTTP 404 (both httpx HTTPStatusError and FFmpeg category=HTTP 404) must classify as NOT_FOUND
    req = httpx.Request("GET", "https://api.bilibili.com/x/web-interface/view?bvid=BV1Missing001")
    err_404 = httpx.HTTPStatusError("404", request=req, response=httpx.Response(404, request=req))
    env_404 = classify_error(err_404)
    assert env_404["error_code"] == "NOT_FOUND"
    assert env_404["retryable"] is False

    ff_404 = classify_error(
        RuntimeError("FFmpeg frame capture failed at 5.0s (exit=1, category=HTTP 404).")
    )
    assert ff_404["error_code"] == "NOT_FOUND"

    # Too many redirects must NOT be misclassified as RATE_LIMITED
    redir_env = classify_error(ValueError("Too many redirects while fetching Bilibili URL."))
    assert redir_env["error_code"] == "INVALID_URL"
    assert redir_env["retryable"] is False


@pytest.mark.asyncio
async def test_ffmpeg_failures_hide_stderr_and_drop_exception_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGY_BILI_HOME", str(tmp_path))
    monkeypatch.setenv("AGY_BILI_PROXY", "http://alice:proxy_pw_999@127.0.0.1:7890")
    cli = BiliClient(data_dir=tmp_path)
    st = _save_fake_login(cli)

    async def fake_bundle(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {"bvid": "BV1SecTest01", "cid": 123456, "part": 1, "duration_sec": 60}

    async def fake_fresh(*_args: Any, **_kwargs: Any) -> tuple[LoginState, dict[str, Any]]:
        return st, {"checked": False, "refreshed": False}

    async def fake_streams(*_args: Any, **_kwargs: Any) -> tuple[str, str]:
        return (
            "https://upos-sz-mirrorcos.bilivideo.com/upgcxcode/1/2/3.m4s?sign=sig_secret_abc&mid=424242",
            "https://upos-sz-mirrorcos.bilivideo.com/upgcxcode/1/2/4.m4s?sign=sig_secret_def&mid=424242",
        )

    monkeypatch.setattr(cli, "fetch_video_bundle", fake_bundle)
    monkeypatch.setattr(cli.auth, "ensure_fresh_session", fake_fresh)
    monkeypatch.setattr(cli, "_get_play_streams", fake_streams)
    monkeypatch.setattr("agy_bili.client._find_ffmpeg", lambda: "ffmpeg")

    seen_cmds: list[list[str]] = []

    # Case 1: TimeoutExpired -> no raw cmd in message, and __context__ is None
    def raise_timeout(cmd: list[str], **_kwargs: Any) -> Any:
        seen_cmds.append(list(cmd))
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=45)

    monkeypatch.setattr("agy_bili.client.subprocess.run", raise_timeout)
    for mode, extra in (
        ("frames", {"timestamps": [5.0]}),
        ("storyboard", {"count": 2}),
    ):
        with pytest.raises(RuntimeError) as exc_info:
            await cli.extract_media("BV1SecTest01", mode=mode, **extra)
        assert exc_info.value.__context__ is None
        assert exc_info.value.__cause__ is None
        wire = _to_json(classify_error(exc_info.value))
        for secret in ("Cookie", "SESSDATA", "sess_secret_token_xyz", "bili_jct", "-headers", "sig_secret_abc", "proxy_pw_999"):
            assert secret not in str(exc_info.value)
            assert secret not in wire
        assert "timed out" in str(exc_info.value).lower()
    assert seen_cmds and "-headers" in seen_cmds[0]

    # Case 2: Non-zero exit with hostile B2 stderr across frames, audio fallback, and clip
    hostile_stderr = (
        "[https @ 0x1] HTTP error 403 Forbidden for "
        "https://cdn.invalid/stream?sign=abc)TEST&unknown_tok=TEST\n"
        'CoOKie: "foo=TEST"\n'
        "{'Cookie': 'foo=TEST'}\n"
        "-headers Cookie: foo=TEST\n"
        "  folded=TEST\n"
        "SESSDATA=left,TEST\n"
        "via http://alice:proxy_pw_999@127.0.0.1:7890"
    )
    audio_calls = 0

    def fail_proc(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal audio_calls
        seen_cmds.append(list(cmd))
        if "-vn" in cmd and "-c:a" in cmd:
            audio_calls += 1
        return subprocess.CompletedProcess(cmd, returncode=1, stdout="", stderr=hostile_stderr)

    monkeypatch.setattr("agy_bili.client.subprocess.run", fail_proc)
    for mode, extra in (
        ("frames", {"timestamps": [5.0]}),
        ("audio", {}),
        ("clip", {"start_time": 0, "duration_sec": 5}),
    ):
        with pytest.raises(RuntimeError) as fail_info:
            await cli.extract_media("BV1SecTest01", mode=mode, **extra)
        msg = str(fail_info.value)
        wire = _to_json(classify_error(fail_info.value))
        assert "exit=1" in msg and "HTTP 403" in msg
        for secret in ("TEST", "Cookie", "SESSDATA", "proxy_pw_999", "alice", "cdn.invalid", "-headers"):
            assert secret not in msg
            assert secret not in wire
    # Audio mode tried stream copy then fallback re-encode
    assert audio_calls == 2

    # Case 3: OSError start failure with sensitive string in OS message -> only errno, __context__ is None
    def raise_os_error(cmd: list[str], **_kwargs: Any) -> Any:
        raise OSError(2, "Failed starting with SESSDATA=TEST")

    monkeypatch.setattr("agy_bili.client.subprocess.run", raise_os_error)
    with pytest.raises(RuntimeError) as os_info:
        await cli.extract_media("BV1SecTest01", mode="frames", timestamps=[5.0])
    assert os_info.value.__context__ is None
    assert "errno=2" in str(os_info.value)
    assert "TEST" not in str(os_info.value) and "SESSDATA" not in str(os_info.value)


# ---------------------------------------------------------------------------
# 3. S1/S3/S5: URL validation, zero auth calls, hop-by-hop anonymity, subtitles
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_url",
    [
        "https://evil.example.com/steal",
        "https://evil.example.com/b23.tv/abc123",
        "https://b23.tv.evil.com/abc123",
        "https://b23.tv../abc123",
        "https://notbilibili.com/video/x",
        "http://127.0.0.1:8080/internal",
        "http://[::1]:8080/internal",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.1/admin",
        "http://localhost/admin",
        "https://user:pass@b23.tv/abc123",
        "http://b23.tv:8080/abc123",
        "https://b23.tv:80/abc123",
        "https://b23.tv\\@evil.example.com/abc",
        "file:///etc/passwd",
        "ftp://b23.tv/abc123",
    ],
)
@pytest.mark.asyncio
async def test_disallowed_urls_rejected_with_zero_auth_or_network_calls(
    tmp_path: Path, bad_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGY_BILI_HOME", str(tmp_path))
    cli = BiliClient(data_dir=tmp_path)
    _save_fake_login(cli)

    counters = {"http": 0, "fresh": 0, "authed_client": 0}

    def fail_make_client(*_args: Any, **_kwargs: Any) -> Any:
        counters["http"] += 1
        raise AssertionError("HTTP client must not be created for disallowed URLs")

    async def count_fresh(*_args: Any, **_kwargs: Any) -> Any:
        counters["fresh"] += 1
        raise AssertionError("ensure_fresh_session must not be called for disallowed URLs")

    def count_authed(*_args: Any, **_kwargs: Any) -> Any:
        counters["authed_client"] += 1
        raise AssertionError("build_client must not be called for disallowed URLs")

    monkeypatch.setattr("agy_bili.url_utils.make_httpx_client", fail_make_client)
    monkeypatch.setattr(cli.auth, "ensure_fresh_session", count_fresh)
    monkeypatch.setattr(cli.auth, "build_client", count_authed)

    with pytest.raises(ValueError):
        validate_bilibili_url(bad_url, allowed_domains=ALLOWED_RESOLVE_DOMAINS)
    with pytest.raises(ValueError):
        await resolve_any_target(bad_url)
    with pytest.raises(ValueError):
        await cli.extract_video(bad_url)
    with pytest.raises(ValueError):
        await cli.fetch_comments(bad_url)
    with pytest.raises(ValueError):
        await fetch_series_outline(cli, bad_url)

    assert counters == {"http": 0, "fresh": 0, "authed_client": 0}


@pytest.mark.asyncio
async def test_s1_s3_hop_by_hop_anonymity_downgrade_limit_and_empty_location(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGY_BILI_HOME", str(tmp_path))
    cli = BiliClient(data_dir=tmp_path)
    st = _save_fake_login(cli)

    seen_requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append(request)
        u = str(request.url)
        if u == "https://b23.tv/hop1":
            # Sets a cookie on hop 1; hop 2 must NOT send it back
            return httpx.Response(
                302,
                headers={
                    "Location": "https://b23.tv/hop2",
                    "Set-Cookie": "sample=TEST; Path=/",
                },
            )
        if u == "https://b23.tv/hop2":
            return httpx.Response(
                302, headers={"Location": "https://www.bilibili.com/video/BV1GJ411x7h7"}
            )
        if u == "https://b23.tv/downgrade":
            return httpx.Response(
                302, headers={"Location": "http://www.bilibili.com/video/BV1GJ411x7h7"}
            )
        if u == "https://b23.tv/emptyloc":
            return httpx.Response(302, headers={"Location": "   "})
        if u == "https://b23.tv/noloc":
            return httpx.Response(302)
        if u.startswith("https://b23.tv/chain/"):
            idx = int(u.rsplit("/", 1)[-1])
            if idx < 6:
                return httpx.Response(302, headers={"Location": f"https://b23.tv/chain/{idx + 1}"})
            # 6th redirect points to a valid video URL; must still fail max_redirects=5!
            return httpx.Response(
                302, headers={"Location": "https://www.bilibili.com/video/BV1GJ411x7h7"}
            )
        return httpx.Response(404)

    def make_mock_client(*, headers: dict[str, str] | None = None, **kwargs: Any) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
            headers=headers,
            follow_redirects=bool(kwargs.get("follow_redirects", False)),
        )

    monkeypatch.setattr("agy_bili.url_utils.make_httpx_client", make_mock_client)

    # 1. Public entry point extract_video on logged-in client with multi-hop Set-Cookie
    async def fake_bundle(url_or_id: str, **_kw: Any) -> dict[str, Any]:
        return {
            "bvid": "BV1GJ411x7h7",
            "title": "Demo",
            "duration_sec": 30,
            "cues": [],
            "url": url_or_id,
        }

    monkeypatch.setattr(cli, "fetch_video_bundle", fake_bundle)
    res = await cli.extract_video("https://b23.tv/hop1")
    assert res["bvid"] == "BV1GJ411x7h7"
    assert [str(r.url) for r in seen_requests] == ["https://b23.tv/hop1", "https://b23.tv/hop2"]
    for req in seen_requests:
        hdrs = {k.lower(): v for k, v in req.headers.items()}
        assert "cookie" not in hdrs
        assert "authorization" not in hdrs
        assert "TEST" not in str(req.headers)

    # 2. Explicit client carrying Authorization or Cookie headers must be ignored/stripped
    seen_requests.clear()
    auth_header_client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        headers={"Authorization": "Bearer SECRET_AUTH", "Cookie": st.cookie_header()},
    )
    try:
        resolved = await resolve_any_target("https://b23.tv/hop1", client=auth_header_client)
        assert resolved.video and resolved.video.bvid == "BV1GJ411x7h7"
        for req in seen_requests:
            hdrs = {k.lower(): v for k, v in req.headers.items()}
            assert "cookie" not in hdrs
            assert "authorization" not in hdrs
    finally:
        await auth_header_client.aclose()

    # 3. HTTPS -> HTTP downgrade must be blocked
    with pytest.raises(ValueError, match="downgrade"):
        await resolve_any_target("https://b23.tv/downgrade")

    # 4. Missing or whitespace-only Location must raise explicitly
    with pytest.raises(ValueError, match="missing Location"):
        await resolve_any_target("https://b23.tv/emptyloc")
    with pytest.raises(ValueError, match="missing Location"):
        await resolve_any_target("https://b23.tv/noloc")
    with pytest.raises(ValueError, match="missing Location"):
        await fetch_checked_bilibili_url(
            "https://b23.tv/emptyloc", allowed_domains=ALLOWED_RESOLVE_DOMAINS
        )

    # 5. Redirect cap enforced consistently even when 6th Location is a direct video URL
    seen_requests.clear()
    with pytest.raises(ValueError, match="Too many redirects"):
        await resolve_any_target("https://b23.tv/chain/1")
    assert len(seen_requests) == 6


@pytest.mark.asyncio
async def test_s5_subtitle_errors_redacted_and_transient_failure_not_cached(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGY_BILI_HOME", str(tmp_path))
    cli = BiliClient(data_dir=tmp_path)
    st = _save_fake_login(cli, last_checked_at=time.time())

    async def fake_fresh(*_args: Any, **_kwargs: Any) -> tuple[LoginState, dict[str, Any]]:
        return st, {"checked": False, "refreshed": False}

    async def fake_wbi_keys(*_args: Any, **_kwargs: Any) -> tuple[str, str]:
        return ("a" * 32, "b" * 32)

    monkeypatch.setattr(cli.auth, "ensure_fresh_session", fake_fresh)
    monkeypatch.setattr(cli.wbi, "get_keys", fake_wbi_keys)

    def make_authed_transport(subtitle_url: str) -> httpx.MockTransport:
        def _handle(request: httpx.Request) -> httpx.Response:
            if "/x/web-interface/view" in request.url.path and "conclusion" not in request.url.path:
                return httpx.Response(
                    200,
                    json={
                        "code": 0,
                        "data": {
                            "bvid": "BV1SubTest01",
                            "aid": 1001,
                            "cid": 2002,
                            "title": "Subtitle Test",
                            "duration": 30,
                            "owner": {"name": "UP", "mid": 99},
                            "pages": [{"cid": 2002, "part": "P1", "duration": 30}],
                        },
                    },
                )
            if "/x/player/wbi/v2" in request.url.path:
                return httpx.Response(
                    200,
                    json={
                        "code": 0,
                        "data": {
                            "subtitle": {
                                "subtitles": [
                                    {"lan": "zh", "lan_doc": "中文", "subtitle_url": subtitle_url}
                                ]
                            }
                        },
                    },
                )
            return httpx.Response(200, json={"code": -1})

        return httpx.MockTransport(_handle)

    anon_requests: list[httpx.Request] = []
    phase = {"fail_403": True}

    def anon_handler(request: httpx.Request) -> httpx.Response:
        anon_requests.append(request)
        if phase["fail_403"]:
            return httpx.Response(403, request=request)
        if str(request.url).startswith("https://aisubtitle.hdslb.com/"):
            return httpx.Response(
                302,
                headers={
                    "Location": "https://i0.hdslb.com/bfs/subtitle/ok.json",
                    "Set-Cookie": "sub_ck=TEST; Path=/",
                },
            )
        return httpx.Response(
            200, json={"body": [{"from": 0.0, "to": 2.0, "content": "recovered subtitle"}]}
        )

    monkeypatch.setattr(
        "agy_bili.url_utils.make_httpx_client",
        lambda *, headers=None, **kw: httpx.AsyncClient(
            transport=httpx.MockTransport(anon_handler),
            headers=headers,
            follow_redirects=bool(kw.get("follow_redirects", False)),
        ),
    )

    # 1. Transient HTTP 403 on valid subtitle URL with unknown query key:
    #    - subtitle_note must contain ONLY category/status/safe host (no query / TEST)
    #    - must NOT write empty subtitles to cache, allowing retry recovery!
    monkeypatch.setattr(
        cli.auth,
        "build_client",
        lambda state=None, **_kw: httpx.AsyncClient(
            transport=make_authed_transport(
                "//aisubtitle.hdslb.com/bfs/subtitle/a.json?unknown_sig=TEST&k=1"
            ),
            headers={"Cookie": st.cookie_header()},
        ),
    )
    bundle_403 = await cli.fetch_video_bundle("BV1SubTest01")
    assert bundle_403["cues"] == []
    assert "HTTP 403" in bundle_403["subtitle_note"]
    assert "aisubtitle.hdslb.com" in bundle_403["subtitle_note"]
    assert "TEST" not in bundle_403["subtitle_note"]
    assert "?" not in bundle_403["subtitle_note"]
    assert cli._read_cache("video_BV1SubTest01_p1") is None

    # 2. Retry without refresh_cache recovers once CDN returns 302 -> 200 (and sends zero cookies on both hops)
    phase["fail_403"] = False
    anon_requests.clear()
    bundle_ok = await cli.fetch_video_bundle("BV1SubTest01")
    assert len(bundle_ok["cues"]) == 1
    assert bundle_ok["cues"][0]["text"] == "recovered subtitle"
    assert len(anon_requests) == 2
    for req in anon_requests:
        assert "cookie" not in {k.lower() for k in req.headers}
    assert cli._read_cache("video_BV1SubTest01_p1") is not None

    # 3. Disallowed subtitle_url is blocked with zero anonymous requests and safe note
    anon_requests.clear()
    monkeypatch.setattr(
        cli.auth,
        "build_client",
        lambda state=None, **_kw: httpx.AsyncClient(
            transport=make_authed_transport("https://evil.example.com/sub.json?secret=TEST"),
            headers={"Cookie": st.cookie_header()},
        ),
    )
    bundle_evil = await cli.fetch_video_bundle("BV1SubTest01", refresh_cache=True)
    assert bundle_evil["cues"] == []
    assert "disallowed subtitle URL" in bundle_evil["subtitle_note"]
    assert "TEST" not in bundle_evil["subtitle_note"]
    assert "evil.example.com" not in bundle_evil["subtitle_note"]
    assert anon_requests == []
    assert validate_bilibili_url(
        "https://aisubtitle.hdslb.com/bfs/subtitle/ok.json",
        allowed_domains=ALLOWED_SUBTITLE_DOMAINS,
    )

    # 4. S5: Player HTTP 200 non-zero business code (-352), subtitle non-zero business code,
    #    missing body, and non-JSON response must NOT write cache or overwrite vault index.
    vault_calls: list[str] = []
    monkeypatch.setattr(cli.vault, "index_video_bundle", lambda b: vault_calls.append(str(b.get("bvid"))))

    def make_player_err_transport(p2_json: dict[str, Any]) -> httpx.MockTransport:
        def _handle(request: httpx.Request) -> httpx.Response:
            if "/x/web-interface/view" in request.url.path and "conclusion" not in request.url.path:
                return httpx.Response(
                    200,
                    json={
                        "code": 0,
                        "data": {
                            "bvid": "BV1SubFail02",
                            "aid": 1002,
                            "cid": 2003,
                            "title": "S5 Fail Test",
                            "duration": 30,
                            "owner": {"name": "UP", "mid": 99},
                            "pages": [{"cid": 2003, "part": "P1", "duration": 30}],
                        },
                    },
                )
            if "/x/player/wbi/v2" in request.url.path:
                return httpx.Response(200, json=p2_json)
            return httpx.Response(200, json={"code": -1})

        return httpx.MockTransport(_handle)

    # 4a. Player API HTTP 200 with code=-352
    monkeypatch.setattr(
        cli.auth,
        "build_client",
        lambda state=None, **_kw: httpx.AsyncClient(
            transport=make_player_err_transport({"code": -352, "message": "risk"}),
            headers={"Cookie": st.cookie_header()},
        ),
    )
    b_p2_err = await cli.fetch_video_bundle("BV1SubFail02")
    assert b_p2_err["cues"] == []
    assert "code=-352" in b_p2_err["subtitle_note"]
    assert cli._read_cache("video_BV1SubFail02_p1") is None
    assert vault_calls == []

    # 4b. Subtitle HTTP 200 JSON with non-zero code (no body) -> not cached, not indexed
    p2_valid = {
        "code": 0,
        "data": {
            "subtitle": {
                "subtitles": [
                    {
                        "lan": "zh",
                        "lan_doc": "中文",
                        "subtitle_url": "//aisubtitle.hdslb.com/bfs/subtitle/err.json",
                    }
                ]
            }
        },
    }
    monkeypatch.setattr(
        cli.auth,
        "build_client",
        lambda state=None, **_kw: httpx.AsyncClient(
            transport=make_player_err_transport(p2_valid),
            headers={"Cookie": st.cookie_header()},
        ),
    )
    monkeypatch.setattr(
        "agy_bili.url_utils.make_httpx_client",
        lambda *, headers=None, **kw: httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda _r: httpx.Response(200, json={"code": -400, "message": "bad"})
            ),
            headers=headers,
            follow_redirects=False,
        ),
    )
    b_sub_code = await cli.fetch_video_bundle("BV1SubFail02")
    assert "code=-400" in b_sub_code["subtitle_note"]
    assert cli._read_cache("video_BV1SubFail02_p1") is None
    assert vault_calls == []

    # 4c. Subtitle HTTP 200 non-JSON body -> distinct invalid JSON note (NOT "disallowed subtitle URL")
    monkeypatch.setattr(
        "agy_bili.url_utils.make_httpx_client",
        lambda *, headers=None, **kw: httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _r: httpx.Response(200, text="<html>not json</html>")),
            headers=headers,
            follow_redirects=False,
        ),
    )
    b_bad_json = await cli.fetch_video_bundle("BV1SubFail02")
    assert "invalid subtitle JSON" in b_bad_json["subtitle_note"]
    assert "disallowed subtitle URL" not in b_bad_json["subtitle_note"]
    assert cli._read_cache("video_BV1SubFail02_p1") is None
    assert vault_calls == []


# ---------------------------------------------------------------------------
# 4. B3/S4: scripts/install.py uninstall guards (rmtree spy + edge cases)
# ---------------------------------------------------------------------------


def test_uninstall_blocks_source_cwd_home_root_links_and_handles_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_mod = _load_install_module()
    removed: list[Path] = []

    def spy_rmtree(p: Path, *_args: Any, **_kwargs: Any) -> None:
        removed.append(Path(p))

    monkeypatch.setattr(install_mod.shutil, "rmtree", spy_rmtree)

    # 1. Real source repository root must be rejected
    assert install_mod.uninstall(REPO_ROOT) == 1
    assert removed == []

    # 2. Fake source worktree with .git
    fake_git_repo = tmp_path / "fake_git_repo"
    fake_git_repo.mkdir()
    (fake_git_repo / "plugin.json").write_text(json.dumps({"name": "agy-bili"}), encoding="utf-8")
    (fake_git_repo / ".git").mkdir()
    assert install_mod.uninstall(fake_git_repo) == 1

    # 3. Bare source checkout (pyproject.toml + src/agy_bili, no installed mcp_config.json)
    bare_src = tmp_path / "bare_src"
    (bare_src / "src" / "agy_bili").mkdir(parents=True)
    (bare_src / "plugin.json").write_text(json.dumps({"name": "agy-bili"}), encoding="utf-8")
    (bare_src / "pyproject.toml").write_text("[project]\nname='agy-bili'\n", encoding="utf-8")
    assert install_mod.uninstall(bare_src) == 1

    # 4. Current working directory and its ancestor (even with valid plugin.json)
    cwd_parent = tmp_path / "cwd_parent"
    cwd_child = cwd_parent / "nested"
    cwd_child.mkdir(parents=True)
    (cwd_parent / "plugin.json").write_text(json.dumps({"name": "agy-bili"}), encoding="utf-8")
    (cwd_child / "plugin.json").write_text(json.dumps({"name": "agy-bili"}), encoding="utf-8")
    monkeypatch.chdir(cwd_child)
    assert install_mod.uninstall(cwd_child) == 1
    assert install_mod.uninstall(cwd_parent) == 1

    # 5. User home directory (even with valid plugin.json)
    fake_home = tmp_path / "fake_home"
    fake_home.mkdir()
    (fake_home / "plugin.json").write_text(json.dumps({"name": "agy-bili"}), encoding="utf-8")
    monkeypatch.setattr(Path, "home", staticmethod(lambda: fake_home))
    assert install_mod.uninstall(fake_home) == 1

    # 6. Filesystem root
    assert install_mod.uninstall(Path(tmp_path.anchor)) == 1

    # 7. Non-dict JSON plugin.json (list), broken JSON, wrong plugin name, and generic dir
    list_json_dir = tmp_path / "list_json"
    list_json_dir.mkdir()
    (list_json_dir / "plugin.json").write_text(json.dumps(["agy-bili"]), encoding="utf-8")
    assert install_mod.uninstall(list_json_dir) == 1

    broken_json_dir = tmp_path / "broken_json"
    broken_json_dir.mkdir()
    (broken_json_dir / "plugin.json").write_text("{not-json", encoding="utf-8")
    assert install_mod.uninstall(broken_json_dir) == 1

    other_plugin_dir = tmp_path / "other_plugin"
    other_plugin_dir.mkdir()
    (other_plugin_dir / "plugin.json").write_text(json.dumps({"name": "other-plugin"}), encoding="utf-8")
    assert install_mod.uninstall(other_plugin_dir) == 1

    generic_dir = tmp_path / "generic_dir"
    generic_dir.mkdir()
    (generic_dir / "keep.txt").write_text("keep", encoding="utf-8")
    assert install_mod.uninstall(generic_dir) == 1

    # 8. Symlinked plugin.json (simulate via _is_reparse_link / is_symlink)
    sym_manifest_dir = tmp_path / "sym_manifest"
    sym_manifest_dir.mkdir()
    manifest_path = sym_manifest_dir / "plugin.json"
    manifest_path.write_text(json.dumps({"name": "agy-bili"}), encoding="utf-8")
    orig_is_symlink = Path.is_symlink
    monkeypatch.setattr(
        Path,
        "is_symlink",
        lambda self: True if self == manifest_path else orig_is_symlink(self),
    )
    assert install_mod.uninstall(sym_manifest_dir) == 1
    monkeypatch.setattr(Path, "is_symlink", orig_is_symlink)

    # 9. Python 3.10/3.11 Windows reparse point fallback via os.lstat(FILE_ATTRIBUTE_REPARSE_POINT)
    junction_dir = tmp_path / "junction_plugin"
    junction_dir.mkdir()
    (junction_dir / "plugin.json").write_text(json.dumps({"name": "agy-bili"}), encoding="utf-8")
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
    monkeypatch.setattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", reparse_flag, raising=False)
    monkeypatch.setattr(Path, "is_junction", lambda _self: False, raising=False)
    orig_lstat = install_mod.os.lstat
    monkeypatch.setattr(
        install_mod.os,
        "lstat",
        lambda p: SimpleNamespace(st_file_attributes=reparse_flag)
        if Path(p) == junction_dir
        else orig_lstat(p),
    )
    assert install_mod.uninstall(junction_dir) == 1
    monkeypatch.setattr(install_mod.os, "lstat", orig_lstat)

    # 9b. R3 1.3: lstat raising PermissionError on target or manifest must refuse (return 1, 0 rmtree calls)
    perm_dir = tmp_path / "perm_check_plugin"
    perm_dir.mkdir()
    perm_manifest = perm_dir / "plugin.json"
    perm_manifest.write_text(json.dumps({"name": "agy-bili"}), encoding="utf-8")

    def deny_target_lstat(p: Any) -> Any:
        if Path(p) == perm_dir:
            raise PermissionError("lstat denied on target")
        return orig_lstat(p)

    monkeypatch.setattr(install_mod.os, "lstat", deny_target_lstat)
    assert install_mod.uninstall(perm_dir) == 1

    def deny_manifest_lstat(p: Any) -> Any:
        if Path(p) == perm_manifest:
            raise PermissionError("lstat denied on manifest")
        return orig_lstat(p)

    monkeypatch.setattr(install_mod.os, "lstat", deny_manifest_lstat)
    assert install_mod.uninstall(perm_dir) == 1
    monkeypatch.setattr(install_mod.os, "lstat", orig_lstat)

    # 9c. Final polish: grandparent lstat PermissionError / reparse point, NotADirectoryError,
    #     and symlinked .agy-bili-installed even when valid legacy mcp_config.json is present.
    gp_root = tmp_path / "gp_ancestor"
    gp_parent = gp_root / "parent_dir"
    gp_target = gp_parent / "agy_bili_inst"
    (gp_target / "src" / "agy_bili").mkdir(parents=True)
    (gp_target / "plugin.json").write_text(json.dumps({"name": "agy-bili"}), encoding="utf-8")
    (gp_target / "pyproject.toml").write_text("[project]\nname='agy-bili'\n", encoding="utf-8")
    (gp_target / "mcp_config.json").write_text(
        json.dumps({"mcpServers": {"agy-bili": {"command": "python", "args": ["-m", "agy_bili.mcp_server"]}}}),
        encoding="utf-8",
    )

    def deny_gp_lstat(p: Any) -> Any:
        if Path(p) == gp_root:
            raise PermissionError("lstat denied on grandparent")
        return orig_lstat(p)

    monkeypatch.setattr(install_mod.os, "lstat", deny_gp_lstat)
    assert install_mod.uninstall(gp_target) == 1

    def reparse_gp_lstat(p: Any) -> Any:
        if Path(p) == gp_root:
            return SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=reparse_flag)
        return orig_lstat(p)

    monkeypatch.setattr(install_mod.os, "lstat", reparse_gp_lstat)
    assert install_mod.uninstall(gp_target) == 1
    monkeypatch.setattr(install_mod.os, "lstat", orig_lstat)

    # NotADirectoryError (both real file ancestor on Windows/POSIX and explicit ENOTDIR) must fail with exit code 1
    not_a_dir_file = tmp_path / "plain_file.txt"
    not_a_dir_file.write_text("file", encoding="utf-8")
    assert install_mod.uninstall(not_a_dir_file / "child") == 1

    def raise_not_a_dir(p: Any) -> Any:
        if Path(p) == gp_target:
            raise NotADirectoryError("not a directory")
        return orig_lstat(p)

    monkeypatch.setattr(install_mod.os, "lstat", raise_not_a_dir)
    assert install_mod.uninstall(gp_target) == 1
    monkeypatch.setattr(install_mod.os, "lstat", orig_lstat)

    # Symlinked/reparse .agy-bili-installed must refuse directly without falling back to mcp_config.json
    sym_marker = gp_target / ".agy-bili-installed"
    sym_marker.write_text("agy-bili\n", encoding="utf-8")

    def reparse_marker_lstat(p: Any) -> Any:
        if Path(p) == sym_marker:
            return SimpleNamespace(st_mode=stat.S_IFREG, st_file_attributes=reparse_flag)
        return orig_lstat(p)

    monkeypatch.setattr(install_mod.os, "lstat", reparse_marker_lstat)
    assert install_mod.uninstall(gp_target) == 1
    monkeypatch.setattr(install_mod.os, "lstat", orig_lstat)

    assert removed == []

    # 10. Valid installed plugin directory (even containing copied pyproject.toml + src/agy_bili)
    installed_dir = tmp_path / "installed_agy_bili"
    (installed_dir / "src" / "agy_bili").mkdir(parents=True)
    (installed_dir / "plugin.json").write_text(json.dumps({"name": "agy-bili"}), encoding="utf-8")
    (installed_dir / "pyproject.toml").write_text("[project]\nname='agy-bili'\n", encoding="utf-8")
    (installed_dir / "mcp_config.json").write_text(
        json.dumps({"mcpServers": {"agy-bili": {"command": "python", "args": ["-m", "agy_bili.mcp_server"]}}}),
        encoding="utf-8",
    )
    assert install_mod.uninstall(installed_dir) == 0
    assert removed == [installed_dir]

    # 11. Permission / OSError from rmtree is caught and returns exit code 1 cleanly
    def fail_rmtree(_p: Path, *_args: Any, **_kwargs: Any) -> None:
        raise PermissionError("Access denied")

    monkeypatch.setattr(install_mod.shutil, "rmtree", fail_rmtree)
    assert install_mod.uninstall(installed_dir) == 1

    # 12. Non-existent target still returns 0
    assert install_mod.uninstall(tmp_path / "nonexistent") == 0


# ---------------------------------------------------------------------------
# 5. lang validation & cache key containment (fullmatch, device names, escape)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_lang",
    [
        "../escaped",
        "..\\escaped",
        "zh/../../evil",
        "zh\\..\\evil",
        "..",
        "/etc/passwd",
        "a/b",
        "a\\b",
        "zh.json",
        "zh\x00en",
        "zh\n",
        "a" * 33,
    ],
)
@pytest.mark.asyncio
async def test_invalid_lang_rejected_without_cache_escape(
    tmp_path: Path, bad_lang: str
) -> None:
    cli = BiliClient(data_dir=tmp_path)

    with pytest.raises(ValueError, match="Invalid subtitle language code"):
        _normalize_subtitle_lang(bad_lang)

    with pytest.raises(ValueError, match="Invalid subtitle language code"):
        await cli.fetch_video_bundle("BV1GJ411x7h7", lang=bad_lang)

    assert not (tmp_path / "escaped.json").exists()
    assert list(cli.cache_dir.glob("*.json")) == []


def test_valid_lang_boundary_device_names_and_resolved_parent_escape(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cli = BiliClient(data_dir=tmp_path)
    assert _normalize_subtitle_lang("zh") == "zh"
    assert _normalize_subtitle_lang("  AI-ZH ") == "ai-zh"
    assert _normalize_subtitle_lang("a" * 32) == "a" * 32
    assert _normalize_subtitle_lang(None) == ""
    assert _normalize_subtitle_lang("   ") == ""

    for bad_key in ("../outside", "sub/key", "valid\n", "CON", "nul", "COM1", "LPT9", "con.bak"):
        with pytest.raises(ValueError, match="Unsafe cache key"):
            cli._write_cache(bad_key, {"bad": True})
        with pytest.raises(ValueError, match="Unsafe cache key"):
            cli._read_cache(bad_key)

    # Simulate a syntactically valid key whose resolved path escapes cache_dir (e.g. symlink target)
    orig_resolve = Path.resolve
    escape_target = (tmp_path / "escaped_file.json").resolve()

    def fake_resolve(self: Path, strict: bool = False) -> Path:
        if self.name == "video_BV1Escape01_p1.json":
            return escape_target
        return orig_resolve(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", fake_resolve)
    with pytest.raises(ValueError, match="escapes cache directory"):
        cli._cache_file_path("video_BV1Escape01_p1")


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_zero_code", [False, 0.0, "0"])
async def test_refresh_rejects_non_int_zero_codes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_zero_code: Any
) -> None:
    from agy_bili.auth import AuthManager, LoginState

    auth = AuthManager(data_dir=tmp_path)
    state = LoginState(
        cookies={"SESSDATA": "s", "bili_jct": "j"},
        refresh_token="rt_old",
        mid=123,
    )
    auth.save_state(state)
    confirm_calls = 0

    def _handle(request: httpx.Request) -> httpx.Response:
        nonlocal confirm_calls
        if "cookie/info" in request.url.path:
            return httpx.Response(
                200,
                json={"code": 0, "data": {"refresh": True, "timestamp": 1700000000000}},
            )
        if "/correspond/1/" in request.url.path:
            return httpx.Response(200, text='<div id="1-name">csrf_ok</div>')
        if "cookie/refresh" in request.url.path:
            return httpx.Response(200, json={"code": bad_zero_code, "message": "refresh_token=TEST"})
        if "confirm/refresh" in request.url.path:
            confirm_calls += 1
            return httpx.Response(200, json={"code": 0})
        return httpx.Response(200, json={"code": 0, "data": {"isLogin": True}})

    monkeypatch.setattr(
        auth,
        "build_client",
        lambda *_a, **_kw: httpx.AsyncClient(transport=httpx.MockTransport(_handle)),
    )

    _, info = await auth.ensure_fresh_session(force=True)
    assert info["refreshed"] is False
    assert info["reason"] == "refresh_api_error"
    assert "code" not in info
    assert info["message"] == "Cookie refresh failed."
    assert "TEST" not in json.dumps(info, ensure_ascii=False)
    assert confirm_calls == 0


def test_subtitle_failed_note_rejects_free_text() -> None:
    from agy_bili.errors import sanitize_subtitle_note

    assert sanitize_subtitle_note("Subtitle fetch failed: Bearer TEST") == "Subtitle fetch failed"
    assert sanitize_subtitle_note("Subtitle fetch failed: Cookie=secret") == "Subtitle fetch failed"
    assert (
        sanitize_subtitle_note("Subtitle fetch failed: HTTP 403 (aisubtitle.hdslb.com)")
        == "Subtitle fetch failed: HTTP 403 (aisubtitle.hdslb.com)"
    )
    assert (
        sanitize_subtitle_note("Subtitle fetch failed: player API error (code=-352)")
        == "Subtitle fetch failed: player API error (code=-352)"
    )


def test_uninstall_checks_root_anchor_component(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import importlib.util
    import os
    import shutil

    script_path = Path(__file__).resolve().parent.parent / "scripts" / "install.py"
    spec = importlib.util.spec_from_file_location("agy_bili_install_root_test", script_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    target = tmp_path / "plugins" / "agy-bili"
    target.mkdir(parents=True)
    (target / "plugin.json").write_text(json.dumps({"name": "agy-bili"}), encoding="utf-8")
    (target / ".agy-bili-installed").write_text("agy-bili\n", encoding="utf-8")

    root_anchor = Path(target.resolve().parts[0])
    removed: list[Path] = []
    monkeypatch.setattr(shutil, "rmtree", lambda p: removed.append(Path(p)))
    orig_lstat = os.lstat

    def fake_lstat(path: Path | str):
        if Path(path) == root_anchor:
            raise PermissionError("root denied")
        return orig_lstat(path)

    monkeypatch.setattr(os, "lstat", fake_lstat)
    assert mod.uninstall(target) == 1
    assert removed == []
