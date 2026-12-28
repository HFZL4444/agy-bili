"""Tests for the loopback AGY Bili Sidecar HTTP server and security guards."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from pathlib import Path

from agy_bili.client import BiliClient
from agy_bili.sidecar_server import SidecarApp, _is_allowed_origin, _is_allowed_thumb_url


def test_security_allowlists() -> None:
    assert _is_allowed_thumb_url("https://i0.hdslb.com/bfs/archive/abc.jpg")
    assert _is_allowed_thumb_url("https://archive.biliimg.com/bfs/archive/abc.jpg")
    assert _is_allowed_thumb_url("https://evil.example.com/a.jpg") is False
    assert _is_allowed_thumb_url("http://127.0.0.1:8080/secret") is False
    assert _is_allowed_thumb_url("file:///etc/passwd") is False

    assert _is_allowed_origin("")
    assert _is_allowed_origin("http://127.0.0.1:12345")
    assert _is_allowed_origin("vscode-webview://abc")
    assert _is_allowed_origin("plugin://agy-bili")
    assert _is_allowed_origin("https://evil.example.com") is False


def test_sidecar_healthz_boot_and_csrf_guard(tmp_path: Path) -> None:
    client = BiliClient(data_dir=tmp_path)
    app = SidecarApp(client=client, port=0, side_token="test-secret-token")
    thread = threading.Thread(target=app.server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
    thread.start()
    try:
        # 1. /healthz works without token
        with urllib.request.urlopen(f"{app.origin}/healthz", timeout=5) as resp:
            assert resp.status == 200
            data = json.loads(resp.read().decode("utf-8"))
            assert data["ok"] is True
            assert data["plugin"] == "agy-bili"

        # 2. / injects __SIDECAR_BOOT__
        with urllib.request.urlopen(f"{app.origin}/", timeout=5) as resp:
            html = resp.read().decode("utf-8")
            assert "__SIDECAR_BOOT__" in html
            assert "AGY Bili" in html

        # 3. /api/status rejects missing token with 401
        try:
            urllib.request.urlopen(f"{app.origin}/api/status", timeout=5)
            raise AssertionError("Expected 401 without token")
        except urllib.error.HTTPError as err:
            assert err.code == 401

        # 4. /api/media-file blocks path traversal even with valid token
        req = urllib.request.Request(
            f"{app.origin}/api/media-file?rel=../login-state.json",
            headers={"X-Sidecar-Token": "test-secret-token"},
        )
        try:
            urllib.request.urlopen(req, timeout=5)
            raise AssertionError("Expected 400 on traversal")
        except urllib.error.HTTPError as err:
            assert err.code == 400

        # 5. /api/media-file serves files strictly inside media_dir
        sample_dir = client.media_dir / "BV1test_p1"
        sample_dir.mkdir(parents=True, exist_ok=True)
        (sample_dir / "demo.jpg").write_bytes(b"\xff\xd8\xff\xd9")
        req_ok = urllib.request.Request(
            f"{app.origin}/api/media-file?rel=BV1test_p1/demo.jpg",
            headers={"X-Sidecar-Token": "test-secret-token"},
        )
        with urllib.request.urlopen(req_ok, timeout=5) as resp:
            assert resp.status == 200
            assert resp.read() == b"\xff\xd8\xff\xd9"
    finally:
        app.close()
        thread.join(timeout=2.0)


def test_sidebar_html_matches_backend_field_contracts() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    sidecar_html_path = repo_root / "sidecars" / "bili_pane" / "index.html"
    packaged_html_path = repo_root / "src" / "agy_bili" / "sidecar_assets" / "index.html"
    html = sidecar_html_path.read_text(encoding="utf-8")
    assert packaged_html_path.is_file(), "Packaged sidecar HTML must exist for PyPI/uvx wheel"
    assert packaged_html_path.read_text(encoding="utf-8") == html, "Packaged sidecar HTML drifted from sidecars/bili_pane/index.html"
    for key in (
        "d.ffmpeg_ok",
        "d.wbi_keys_ok",
        "d.proxy_mode",
        "d.cached_videos",
        "v.uploader",
        "v.duration_text",
        "v.subtitle_source",
        "/api/series",
        "noteAllParts",
        "logged_in",
    ):
        assert key in html, f"Expected canonical backend key {key!r} in sidecar UI"


def test_sidecar_login_start_embeds_qr_data_uri(tmp_path: Path, monkeypatch) -> None:
    client = BiliClient(data_dir=tmp_path)
    qr_file = tmp_path / "login-qr.png"
    qr_file.write_bytes(b"\x89PNG\r\n\x1a\nfakeqr")

    async def _fake_start_qr() -> dict[str, object]:
        return {
            "status": "pending_scan",
            "qrcode_key": "fake_key_123",
            "qr_url": "https://passport.bilibili.com/h5-app/passport/login/scan?navhide=1",
            "qr_image_path": str(qr_file),
            "qr_ascii": "██",
        }

    monkeypatch.setattr(client.auth, "start_qr_login", _fake_start_qr)
    app = SidecarApp(client=client, port=0, side_token="qr-test-token")
    thread = threading.Thread(target=app.server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
    thread.start()
    try:
        req = urllib.request.Request(
            f"{app.origin}/api/login/start",
            data=b"{}",
            headers={
                "Content-Type": "application/json",
                "X-Sidecar-Token": "qr-test-token",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            assert data["ok"] is True
            assert data["qrcode_key"] == "fake_key_123"
            assert str(data.get("qr_data_uri", "")).startswith("data:image/png;base64,")
    finally:
        app.close()
        thread.join(timeout=2.0)


def test_sidecar_prefers_host_ui_token_when_injected(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("ANTIGRAVITY_SIDECAR_UI_TOKEN", "host-gateway-token")
    client = BiliClient(data_dir=tmp_path)
    app = SidecarApp(client=client, port=0)
    assert app.generated_token == "host-gateway-token"
    thread = threading.Thread(target=app.server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
    thread.start()
    try:
        with urllib.request.urlopen(f"{app.origin}/", timeout=5) as resp:
            html = resp.read().decode("utf-8")
            assert '"token": "host-gateway-token"' in html or '"token":"host-gateway-token"' in html
    finally:
        app.close()
        thread.join(timeout=2.0)

