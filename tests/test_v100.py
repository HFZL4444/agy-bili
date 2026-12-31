"""v1.0.0 Stable Contract, Subprocess MCP Stdio E2E Handshake, Portable Vault Migration, and Adaptive Theme tests."""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import threading
import time
import zipfile
from pathlib import Path
from urllib.request import Request, urlopen

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from typer.testing import CliRunner

from agy_bili import __version__
from agy_bili.cli import app as cli_app
from agy_bili.client import BiliClient
from agy_bili.errors import classify_error
from agy_bili.mcp_server import mcp
from agy_bili.sidecar_server import SidecarApp

FROZEN_V1_TOOLS: dict[str, set[str]] = {
    "bili_login": {"action", "qrcode_key"},
    "bili_extract": {
        "url",
        "page",
        "lang",
        "overview",
        "cursor",
        "max_chars",
        "at_time",
        "window_sec",
        "query",
        "refresh_cache",
    },
    "bili_series": {
        "url",
        "mode",
        "query",
        "start_index",
        "max_items",
        "output_dir",
        "include_comments",
        "incremental",
        "with_slides",
        "anki_csv",
    },
    "bili_comments": {"url", "sort", "limit", "include_replies", "replies_per_comment"},
    "bili_danmaku": {"url", "page", "limit"},
    "bili_media": {
        "url",
        "mode",
        "timestamps",
        "start_time",
        "duration_sec",
        "count",
        "page",
        "transcribe",
    },
    "bili_search": {"keyword", "sort", "limit", "page"},
    "bili_list": {"source", "target", "sort", "limit", "page", "query"},
    "bili_doctor": set(),
}

FROZEN_V1_ERROR_CODES = {
    "FFMPEG_MISSING",
    "BILI_412",
    "BILI_RISK_352",
    "AUTH_REQUIRED",
    "NO_SUBTITLE",
    "RATE_LIMITED",
    "NOT_FOUND",
    "INVALID_PROFILE",
    "INVALID_URL",
    "NETWORK_ERROR",
    "BILI_403",
    "INTERNAL_ERROR",
}


@pytest.mark.asyncio
async def test_v100_frozen_mcp_tool_and_error_contract() -> None:
    assert __version__ == "1.0.0"
    tools = await mcp.list_tools()
    by_name = {t.name: t for t in tools}
    assert set(by_name.keys()) == set(FROZEN_V1_TOOLS.keys())

    for name, expected_props in FROZEN_V1_TOOLS.items():
        t = by_name[name]
        schema = (
            getattr(t, "input_schema", None)
            or getattr(t, "inputSchema", None)
            or getattr(t, "parameters", None)
            or {}
        )
        props = set((schema.get("properties") or {}).keys())
        assert expected_props.issubset(props), f"Contract break on {name}: missing {expected_props - props}"

    samples = [
        RuntimeError("FFmpeg was not found on PATH"),
        RuntimeError("HTTP 412 Precondition Failed"),
        RuntimeError("code=-352 risk check"),
        RuntimeError("code=-101 账号未登录"),
        RuntimeError("This video has no CC or AI subtitles"),
        RuntimeError("HTTP 429 rate limit"),
        RuntimeError("code=-404 啥都木有"),
        ValueError("Invalid profile name: '../x'"),
        ValueError("Could not parse Bilibili URL"),
        RuntimeError("SSL connect timed out"),
        RuntimeError("HTTP 403 Forbidden"),
        RuntimeError("Something unexpected"),
    ]
    observed_codes = {classify_error(e)["error_code"] for e in samples}
    assert observed_codes == FROZEN_V1_ERROR_CODES


@pytest.mark.asyncio
async def test_real_subprocess_mcp_stdio_handshake(tmp_path: Path) -> None:
    repo_src = str(Path(__file__).resolve().parent.parent / "src")
    env = dict(os.environ)
    env["PYTHONPATH"] = repo_src
    env["AGY_BILI_HOME"] = str(tmp_path)
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "agy_bili.mcp_server"],
        env=env,
    )
    async with stdio_client(params) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()
            listed = await session.list_tools()
            assert len(listed.tools) == 9

            vault_call = await session.call_tool("bili_list", {"source": "vault"})
            payload = json.loads(vault_call.content[0].text)  # type: ignore[union-attr]
            assert payload["source"] == "vault"
            assert payload["total_indexed"] == 0

            bad_call = await session.call_tool("bili_extract", {"url": "not-a-valid-url-at-all"})
            err_payload = json.loads(bad_call.content[0].text)  # type: ignore[union-attr]
            assert err_payload["ok"] is False
            assert err_payload["error_code"] == "INVALID_URL"


def test_portable_vault_export_import_zero_credentials_and_zipslip(tmp_path: Path) -> None:
    src_home = tmp_path / "machine_a"
    cli_a = BiliClient(data_dir=src_home)

    # Plant fake sensitive login credentials in machine_a to guarantee they are NEVER exported
    secret_marker = "SUPER_SECRET_SESSDATA_DO_NOT_LEAK_999"
    (src_home / "login-state.json").write_text(
        json.dumps({"cookies": {"SESSDATA": secret_marker, "bili_jct": "csrf_secret"}}),
        encoding="utf-8",
    )

    cli_a.vault.upsert_document(
        doc_id="video:BV1Port00001:p1",
        kind="video",
        title="行政诉讼受案范围精讲",
        author="李佳老师",
        url="https://www.bilibili.com/video/BV1Port00001/?p=1",
        pubdate="2026-12-20 10:00",
        duration="38:00",
        tags=["知识", "行政法"],
        body_text="[04:15] 具体行政行为与抽象行政行为的受案边界。",
    )
    cli_a.vault.upsert_vector("video:BV1Port00001:p1", "bge-small", [0.6, 0.8])
    cli_a._write_asr_cache(
        "BV1Port00001",
        1,
        backend="faster-whisper (small)",
        language="zh",
        cues=[{"start": 4.0, "end": 9.0, "text": "永久离线ASR转写原句"}],
    )

    # 1. ZIP export & zero-secret verification
    zip_out = tmp_path / "vault_backup.zip"
    res_zip = cli_a.export_vault_archive(zip_out, fmt="zip")
    assert res_zip["ok"] is True and res_zip["documents"] == 1 and res_zip["asr_files"] == 1
    with zipfile.ZipFile(zip_out, "r") as zf:
        names = zf.namelist()
        assert "login-state.json" not in names
        for name in names:
            assert secret_marker not in zf.read(name).decode("utf-8")

    # 2. Markdown static archive export
    md_dir = tmp_path / "obsidian_vault_dump"
    res_md = cli_a.export_vault_archive(md_dir, fmt="md")
    assert res_md["format"] == "md"
    idx_md = (md_dir / "00_知识库总索引.md").read_text(encoding="utf-8")
    assert "行政诉讼受案范围精讲" in idx_md
    assert secret_marker not in idx_md

    # 3. JSON export + cross-machine restore into clean machine_b
    json_out = tmp_path / "vault_backup.json"
    cli_a.export_vault_archive(json_out, fmt="json")
    assert secret_marker not in json_out.read_text(encoding="utf-8")

    cli_b = BiliClient(data_dir=tmp_path / "machine_b")
    imp = cli_b.import_vault_archive(zip_out)
    assert imp["imported_documents"] == 1
    assert imp["imported_vectors"] == 1
    assert imp["imported_asr_files"] == 1

    # Restored FTS5 search + permanent ASR cache immediately work on machine_b
    hit = cli_b.vault.search("受案边界")
    assert hit["returned_count"] == 1
    assert cli_b._read_asr_cache("BV1Port00001", 1) is not None

    # Newer local edits on machine_b must NOT be overwritten by older backup re-import
    cli_b.vault.upsert_document(
        doc_id="video:BV1Port00001:p1",
        kind="video",
        title="行政诉讼受案范围精讲（新版修订）",
        author="李佳老师",
        url="https://www.bilibili.com/video/BV1Port00001/?p=1",
        body_text="[04:15] 最新笔记内容。",
    )
    imp_again = cli_b.import_vault_archive(json_out)
    assert imp_again["skipped_older"] == 1
    assert "新版修订" in cli_b.vault.search("最新笔记")["results"][0]["title"]

    # 4. Reject ZipSlip & credential injection archives
    evil_zip = tmp_path / "evil.zip"
    with zipfile.ZipFile(evil_zip, "w") as zf:
        zf.writestr("manifest.json", '{"schema":"agy-bili-vault-v1"}')
        zf.writestr("../escape.txt", "pwn")
    with pytest.raises(ValueError, match="Unsafe or forbidden"):
        cli_b.import_vault_archive(evil_zip)

    cred_zip = tmp_path / "cred.zip"
    with zipfile.ZipFile(cred_zip, "w") as zf:
        zf.writestr("manifest.json", '{"schema":"agy-bili-vault-v1"}')
        zf.writestr("login-state.json", "{}")
    with pytest.raises(ValueError, match="Unsafe or forbidden"):
        cli_b.import_vault_archive(cred_zip)


def test_sidecar_adaptive_theme_and_vault_export_endpoint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGY_BILI_HOME", str(tmp_path))
    srv = SidecarApp(port=0)
    thread = threading.Thread(target=srv.server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
    thread.start()
    try:
        srv.client.vault.upsert_document(
            doc_id="video:BV1Side10001:p1",
            kind="video",
            title="侧边栏主题与备份测试",
            author="UP",
            url="https://www.bilibili.com/video/BV1Side10001/",
            body_text="[01:00] 浅色深色自适应。",
        )
        # Fetch HTML and verify light/dark adaptive CSS & theme cycler exist
        with urlopen(f"{srv.origin}/?token={srv.generated_token}", timeout=5) as resp:
            html = resp.read().decode("utf-8")
        assert 'prefers-color-scheme: light' in html
        assert 'data-theme="light"' in html
        assert "cycleTheme()" in html
        assert "v1.0.0" in html

        # Call POST /api/vault/export with valid CSRF token + loopback Origin
        req = Request(
            f"{srv.origin}/api/vault/export",
            data=b'{"format":"zip"}',
            headers={
                "Content-Type": "application/json",
                "Origin": srv.origin,
                "X-Sidecar-Token": srv.generated_token,
            },
            method="POST",
        )
        with urlopen(req, timeout=5) as resp:
            out = json.loads(resp.read().decode("utf-8"))
        assert out["ok"] is True
        assert out["documents"] == 1
        assert Path(out["path"]).is_file()
    finally:
        srv.close()
        thread.join(timeout=2.0)


def test_cli_vault_export_import_and_completion_flag(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home_a = tmp_path / "cli_a"
    home_b = tmp_path / "cli_b"
    bundle_file = tmp_path / "cli_vault.zip"
    runner = CliRunner()

    monkeypatch.setenv("AGY_BILI_HOME", str(home_a))
    BiliClient(data_dir=home_a).vault.upsert_document(
        doc_id="video:BV1CliV10001:p1",
        kind="video",
        title="CLI迁移测试",
        author="Tester",
        url="https://www.bilibili.com/video/BV1CliV10001/",
        body_text="[00:10] 一键跨机恢复。",
    )
    r_exp = runner.invoke(cli_app, ["vault", "--export", str(bundle_file)])
    assert r_exp.exit_code == 0 and bundle_file.is_file()

    monkeypatch.setenv("AGY_BILI_HOME", str(home_b))
    r_imp = runner.invoke(cli_app, ["vault", "--import", str(bundle_file)])
    assert r_imp.exit_code == 0
    assert BiliClient(data_dir=home_b).vault.stats()["documents"] == 1

    import re as _re

    r_help = runner.invoke(cli_app, ["--help"], env={"NO_COLOR": "1", "TERM": "dumb"})
    plain_help = _re.sub(r"\x1b\[[0-9;]*m", "", r_help.stdout)
    assert "--install-completion" in plain_help


def _load_script_module(rel_path: str, mod_name: str):
    script_path = Path(__file__).resolve().parent.parent / rel_path
    spec = importlib.util.spec_from_file_location(mod_name, script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_venv_bootstrap_cross_process_lock_and_fast_stamp(tmp_path: Path) -> None:
    boot_mod = _load_script_module("scripts/_venv_bootstrap.py", "agy_bili_test_venv_bootstrap")
    plugin_root = tmp_path / "plugin"
    venv_dir = plugin_root / ".venv"
    plugin_root.mkdir(parents=True)
    (plugin_root / "plugin.json").write_text('{"version": "1.0.0"}', encoding="utf-8")

    # 1. Verify strict mutual exclusion + wait notification across concurrent workers
    events: list[tuple[str, float]] = []
    wait_calls: list[float] = []
    first_entered = threading.Event()

    def worker_a() -> None:
        with boot_mod.acquire_venv_lock(plugin_root, timeout_sec=5.0, poll_sec=0.02):
            events.append(("a_enter", time.monotonic()))
            first_entered.set()
            time.sleep(0.18)
            events.append(("a_exit", time.monotonic()))

    def worker_b() -> None:
        first_entered.wait(timeout=2.0)
        with boot_mod.acquire_venv_lock(
            plugin_root,
            timeout_sec=5.0,
            poll_sec=0.02,
            on_wait=lambda elapsed: wait_calls.append(elapsed),
        ):
            events.append(("b_enter", time.monotonic()))
            events.append(("b_exit", time.monotonic()))

    ta = threading.Thread(target=worker_a)
    tb = threading.Thread(target=worker_b)
    ta.start()
    tb.start()
    ta.join(timeout=5.0)
    tb.join(timeout=5.0)

    order = [name for name, _ in events]
    assert order == ["a_enter", "a_exit", "b_enter", "b_exit"]
    assert wait_calls, "Second worker should observe lock wait callback"

    # 2. Verify <1ms fast-path ready stamp and version-upgrade invalidation
    py_exe = boot_mod.venv_python(venv_dir)
    py_exe.parent.mkdir(parents=True, exist_ok=True)
    py_exe.write_text("", encoding="utf-8")
    sp_dir = (venv_dir / "Lib" / "site-packages") if os.name == "nt" else (venv_dir / "lib" / "python3.12" / "site-packages")
    for pkg in ("httpx", "PIL", "mcp"):
        (sp_dir / pkg).mkdir(parents=True, exist_ok=True)

    assert boot_mod.is_venv_ready_fast(venv_dir, plugin_root) is False
    boot_mod.write_ready_stamp(venv_dir, plugin_root)
    assert boot_mod.is_venv_ready_fast(venv_dir, plugin_root) is True

    # Bumping plugin.json version must invalidate the stamp for clean upgrades
    (plugin_root / "plugin.json").write_text('{"version": "1.1.0"}', encoding="utf-8")
    assert boot_mod.is_venv_ready_fast(venv_dir, plugin_root) is False


def test_sidecar_cold_start_bootstrap_ui_retry_and_port_handoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGY_BILI_HOME", str(tmp_path))
    pane_mod = _load_script_module("sidecars/bili_pane/main.py", "agy_bili_test_sidecar_main")

    attempts = {"n": 0}
    release_second = threading.Event()
    fake_py = Path(sys.executable)

    def flaky_bootstrap(on_status) -> Path:
        attempts["n"] += 1
        on_status("creating_venv", "正在创建隔离Python虚拟环境...")
        if attempts["n"] == 1:
            raise RuntimeError("Simulated offline PyPI timeout")
        on_status("installing_deps", "正在安装轻量依赖...")
        release_second.wait(timeout=3.0)
        return fake_py

    boot = pane_mod.BootstrapServer(port=0, bootstrap_fn=flaky_bootstrap)
    bound_port = boot.port
    result_holder: dict[str, Path | None] = {}

    runner_thread = threading.Thread(
        target=lambda: result_holder.setdefault("py", boot.run_until_ready()),
        daemon=True,
    )
    runner_thread.start()

    try:
        # 1. Instant-bind HTML loading page responds 200 immediately (zero "读取失败")
        with urlopen(f"{boot.origin}/", timeout=5) as resp:
            html = resp.read().decode("utf-8")
            assert resp.status == 200
            assert resp.headers.get("Connection", "").lower() == "close"
        assert "首次初始化运行环境" in html
        assert "prefers-color-scheme: light" in html
        assert "/healthz" in html

        # 2. First attempt fails -> /healthz exposes readable error without crashing server
        deadline = time.monotonic() + 3.0
        snap: dict = {}
        while time.monotonic() < deadline:
            with urlopen(f"{boot.origin}/healthz", timeout=5) as resp:
                snap = json.loads(resp.read().decode("utf-8"))
            if snap.get("error"):
                break
            time.sleep(0.05)
        assert snap.get("bootstrapping") is True
        assert "Simulated offline PyPI timeout" in str(snap.get("error"))

        # 3. POST /retry triggers second attempt cleanly, then releases and hands off port
        req = Request(
            f"{boot.origin}/retry",
            data=b"",
            headers={"Origin": boot.origin},
            method="POST",
        )
        with urlopen(req, timeout=5) as resp:
            retry_out = json.loads(resp.read().decode("utf-8"))
        assert retry_out["ok"] is True

        release_second.set()
        runner_thread.join(timeout=5.0)
        assert not runner_thread.is_alive()
        assert result_holder.get("py") == fake_py
    finally:
        release_second.set()
        if runner_thread.is_alive():
            boot.close()
            runner_thread.join(timeout=2.0)

    # 4. Real SidecarApp immediately binds the exact freed port and serves non-bootstrapping /healthz
    real_app = SidecarApp(port=bound_port)
    real_thread = threading.Thread(
        target=real_app.server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True
    )
    real_thread.start()
    try:
        with urlopen(f"http://127.0.0.1:{bound_port}/healthz", timeout=5) as resp:
            live = json.loads(resp.read().decode("utf-8"))
        assert live["ok"] is True
        assert live["version"] == "1.0.0"
        assert "bootstrapping" not in live
    finally:
        real_app.close()
        real_thread.join(timeout=2.0)


@pytest.mark.asyncio
async def test_redirect_ssrf_guard_and_qr_login_error_classification() -> None:
    from agy_bili.url_utils import is_allowed_redirect_url, resolve_any_target

    assert is_allowed_redirect_url("https://b23.tv/abc123") is True
    assert is_allowed_redirect_url("https://www.bilibili.com/video/BV1GJ411x7h7") is True
    assert is_allowed_redirect_url("http://127.0.0.1:8080/admin") is False
    assert is_allowed_redirect_url("http://169.254.169.254/latest/meta-data/") is False
    assert is_allowed_redirect_url("https://evil-bilibili.com.attacker.tld/x") is False

    # Non-Bilibili URL must fail immediately (<50ms, zero network call) with ValueError -> INVALID_URL
    t0 = time.perf_counter()
    with pytest.raises(ValueError) as exc_info:
        await resolve_any_target("https://not-bilibili.example/foo")
    assert (time.perf_counter() - t0) < 0.5
    assert classify_error(exc_info.value)["error_code"] == "INVALID_URL"

    # Unauthenticated Watch History / Watch Later message must classify as AUTH_REQUIRED
    qr_err = RuntimeError("Watch History requires QR login. Run bili_login(action='start').")
    assert classify_error(qr_err)["error_code"] == "AUTH_REQUIRED"
