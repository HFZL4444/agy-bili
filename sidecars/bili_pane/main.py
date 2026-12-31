#!/usr/bin/env python3
"""Zero-friction Sidecar UI launcher for agy-bili (`sidecars/bili_pane/main.py`).

Launch order:
1. If the active Python already has agy-bili's runtime dependencies, run directly in-process
   (always adding `<plugin>/src` to `sys.path` so in-place upgrades load immediately).
2. If `<plugin>/.venv` is already initialized for this version, spawn `agy_bili.sidecar_server`
   immediately with sub-millisecond startup overhead.
3. On cold first run (e.g. fresh AGY Market install before `.venv` exists), immediately bind
   the Sidecar HTTP port with a pure-stdlib minimalist initialization page so Antigravity
   never times out with "读取失败", build `.venv` safely under a cross-process lock in a
   background thread, and hand off the exact port seamlessly to `agy_bili.sidecar_server`.
"""

from __future__ import annotations

import importlib.util
import json
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

PLUGIN_ROOT = Path(__file__).resolve().parent.parent.parent
SRC_DIR = PLUGIN_ROOT / "src"
SCRIPTS_DIR = PLUGIN_ROOT / "scripts"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from _venv_bootstrap import (  # noqa: E402
    bootstrap_or_repair_venv,
    child_env,
    is_venv_ready_fast,
    venv_python,
)

BOOTSTRAP_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>AGY Bili · 首次初始化</title>
<style>
  :root {
    --bg: #0f1115; --card: #161920; --line: #262b36;
    --fg: #f3f4f6; --muted: #9ca3af; --accent: #ffffff; --err: #f87171;
  }
  @media (prefers-color-scheme: light) {
    :root {
      --bg: #fafafa; --card: #ffffff; --line: #e5e7eb;
      --fg: #111827; --muted: #6b7280; --accent: #111827; --err: #dc2626;
    }
  }
  * { box-sizing: border-box; }
  html, body {
    margin: 0; padding: 0; min-height: 100vh;
    background: var(--bg); color: var(--fg);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif;
    display: flex; align-items: center; justify-content: center;
  }
  .card {
    width: min(380px, calc(100vw - 32px));
    background: var(--card); border: 1px solid var(--line);
    border-radius: 14px; padding: 26px 24px;
  }
  .head { display: flex; align-items: center; gap: 12px; margin-bottom: 14px; }
  .spin {
    width: 18px; height: 18px; border-radius: 50%;
    border: 2px solid var(--line); border-top-color: var(--accent);
    animation: r 0.9s linear infinite; flex: 0 0 auto;
  }
  .spin.stopped { animation: none; border-color: var(--err); }
  @keyframes r { to { transform: rotate(360deg); } }
  h1 { margin: 0; font-size: 15px; font-weight: 600; letter-spacing: 0.01em; }
  .sub { margin: 0 0 14px; font-size: 12.5px; color: var(--muted); line-height: 1.65; }
  .status {
    font-size: 13px; line-height: 1.6; padding: 10px 12px;
    border: 1px solid var(--line); border-radius: 8px; word-break: break-word;
  }
  .meta { margin-top: 10px; font-size: 11.5px; color: var(--muted); display: flex; justify-content: space-between; }
  .errbox {
    display: none; margin-top: 12px; padding: 10px 12px;
    border: 1px solid var(--err); border-radius: 8px;
    font-size: 12px; color: var(--err); line-height: 1.6; word-break: break-word;
  }
  .btn {
    display: none; margin-top: 12px; width: 100%; padding: 9px 12px;
    border-radius: 8px; border: 1px solid var(--line);
    background: var(--accent); color: var(--bg);
    font-size: 13px; font-weight: 600; cursor: pointer;
  }
</style>
</head>
<body>
  <main class="card">
    <div class="head">
      <div class="spin" id="spinner"></div>
      <h1>AGY Bili · 首次初始化运行环境</h1>
    </div>
    <p class="sub">仅首次打开侧边栏需要自动配置隔离Python环境与轻量依赖，完成后会自动进入工作台，无需关闭或重开。</p>
    <div class="status" id="statusText">正在准备运行环境...</div>
    <div class="meta"><span id="stageTag">准备中</span><span id="timer">已耗时0秒</span></div>
    <div class="errbox" id="errBox"></div>
    <button class="btn" id="retryBtn" type="button">重试初始化</button>
  </main>
<script>
const statusEl = document.getElementById('statusText');
const stageEl = document.getElementById('stageTag');
const timerEl = document.getElementById('timer');
const errEl = document.getElementById('errBox');
const retryBtn = document.getElementById('retryBtn');
const spinner = document.getElementById('spinner');
const startedAt = Date.now();
let pollTimer = null;

setInterval(() => {
  const sec = Math.floor((Date.now() - startedAt) / 1000);
  timerEl.textContent = '已耗时' + sec + '秒';
}, 1000);

function stageLabel(s) {
  if (s === 'waiting_lock') return '等待同步';
  if (s === 'creating_venv') return '步骤1/3';
  if (s === 'installing_deps') return '步骤2/3';
  if (s === 'ready' || s === 'handoff') return '步骤3/3';
  if (s === 'error') return '需要重试';
  return '初始化中';
}

async function poll() {
  try {
    const resp = await fetch('/healthz', { cache: 'no-store' });
    const data = await resp.json();
    if (data && data.ok && !data.bootstrapping) {
      statusEl.textContent = '工作台已就绪，正在进入...';
      stageEl.textContent = '完成';
      window.location.replace(window.location.href);
      return;
    }
    if (data && data.error) {
      spinner.classList.add('stopped');
      stageEl.textContent = stageLabel('error');
      statusEl.textContent = '首次环境初始化未能完成，请检查网络或Python环境后重试。';
      errEl.style.display = 'block';
      errEl.textContent = data.error;
      retryBtn.style.display = 'block';
      pollTimer = setTimeout(poll, 2500);
      return;
    }
    spinner.classList.remove('stopped');
    errEl.style.display = 'none';
    retryBtn.style.display = 'none';
    stageEl.textContent = stageLabel(data && data.stage);
    if (data && data.detail) statusEl.textContent = data.detail;
    pollTimer = setTimeout(poll, 800);
  } catch (_) {
    statusEl.textContent = '运行环境已就绪，正在切换至工作台...';
    stageEl.textContent = '步骤3/3';
    pollTimer = setTimeout(poll, 450);
  }
}

retryBtn.addEventListener('click', async () => {
  retryBtn.disabled = true;
  errEl.style.display = 'none';
  spinner.classList.remove('stopped');
  statusEl.textContent = '正在重新尝试初始化...';
  try {
    await fetch('/retry', { method: 'POST' });
  } catch (_) {}
  retryBtn.disabled = false;
  if (pollTimer) clearTimeout(pollTimer);
  poll();
});

poll();
</script>
</body>
</html>
"""


def _ensure_src_on_path() -> None:
    src_str = str(SRC_DIR)
    if SRC_DIR.is_dir() and src_str not in sys.path:
        sys.path.insert(0, src_str)


def _has_runtime() -> bool:
    _ensure_src_on_path()
    return (
        importlib.util.find_spec("agy_bili.sidecar_server") is not None
        and importlib.util.find_spec("httpx") is not None
        and importlib.util.find_spec("PIL") is not None
    )


def _resolve_listen_port() -> int:
    raw_port = (
        os.environ.get("ANTIGRAVITY_SIDECAR_WEB_PORT")
        or os.environ.get("ANTIGRAVITY_SIDECAR_PORT")
        or os.environ.get("PORT")
        or "0"
    ).strip()
    return int(raw_port) if raw_port.isdigit() else 0


def _is_loopback_origin(origin: str) -> bool:
    if not origin:
        return True
    parsed = urlparse(origin)
    return parsed.scheme in ("http", "https") and parsed.hostname in ("127.0.0.1", "localhost", "::1")


class _TrackedBootstrapServer(ThreadingHTTPServer):
    allow_reuse_address = os.name != "nt"

    def __init__(self, server_address: tuple[str, int], handler_cls: type[BaseHTTPRequestHandler]) -> None:
        super().__init__(server_address, handler_cls)
        self.serving = False
        self.started_event = threading.Event()

    def serve_forever(self, poll_interval: float = 0.25) -> None:
        self.serving = True
        self.started_event.set()
        try:
            super().serve_forever(poll_interval=poll_interval)
        finally:
            self.serving = False


class BootstrapServer:
    """Instant-bind stdlib HTTP server that serves a live setup screen while `.venv` builds."""

    def __init__(
        self,
        *,
        port: int | None = None,
        bootstrap_fn: Callable[[Callable[[str, str], None]], Path] | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._state: dict[str, Any] = {
            "stage": "starting",
            "detail": "正在准备运行环境...",
            "error": None,
        }
        self._bootstrap_fn = bootstrap_fn or self._default_bootstrap
        self.venv_py: Path | None = None
        self._worker: threading.Thread | None = None
        self._aborted = False

        listen_port = _resolve_listen_port() if port is None else int(port)
        self.server = _TrackedBootstrapServer(("127.0.0.1", listen_port), self._make_handler())
        self.server.daemon_threads = True
        self.port = int(self.server.server_address[1])
        self.origin = f"http://127.0.0.1:{self.port}"

    def _default_bootstrap(self, on_status: Callable[[str, str], None]) -> Path:
        return bootstrap_or_repair_venv(PLUGIN_ROOT, SRC_DIR, on_status=on_status)

    def _set_state(self, stage: str, detail: str, error: str | None = None) -> None:
        changed = False
        with self._lock:
            if (
                self._state["stage"] != stage
                or self._state["detail"] != detail
                or self._state["error"] != error
            ):
                self._state["stage"] = stage
                self._state["detail"] = detail
                self._state["error"] = error
                changed = True
        if changed:
            try:
                print(f"[agy-bili/bili_pane] {detail}", file=sys.stderr, flush=True)
            except OSError:
                pass

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._state)

    def start_worker(self) -> bool:
        with self._lock:
            if self._worker is not None and self._worker.is_alive():
                return False
            self._state["stage"] = "starting"
            self._state["detail"] = "正在初始化隔离Python环境..."
            self._state["error"] = None
            worker = threading.Thread(target=self._run_worker, daemon=True)
            self._worker = worker
        worker.start()
        return True

    def _run_worker(self) -> None:
        try:
            py_exe = self._bootstrap_fn(lambda st, msg: self._set_state(st, msg))
            self.venv_py = py_exe
            self._set_state("handoff", "运行环境已就绪，正在切换至工作台...")
            self.server.started_event.wait(timeout=2.0)
            time.sleep(0.15)
            self.stop_server()
        except Exception as exc:
            self._set_state("error", "首次环境初始化失败", error=str(exc))

    def stop_server(self, *, abort: bool = False) -> None:
        if abort:
            self._aborted = True
        if getattr(self.server, "serving", False):
            try:
                self.server.shutdown()
            except Exception:
                pass

    def close(self) -> None:
        self.stop_server(abort=True)
        try:
            self.server.server_close()
        except Exception:
            pass

    def _make_handler(self) -> type[BaseHTTPRequestHandler]:
        owner = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _send(self, status: HTTPStatus, body: bytes, ctype: str) -> None:
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:  # noqa: N802
                path = urlparse(self.path).path
                if path == "/healthz":
                    snap = owner.snapshot()
                    payload = json.dumps(
                        {"ok": True, "plugin": "agy-bili", "bootstrapping": True, **snap},
                        ensure_ascii=False,
                    ).encode("utf-8")
                    self._send(HTTPStatus.OK, payload, "application/json; charset=utf-8")
                    return
                self._send(HTTPStatus.OK, BOOTSTRAP_HTML.encode("utf-8"), "text/html; charset=utf-8")

            def do_POST(self) -> None:  # noqa: N802
                path = urlparse(self.path).path
                if path != "/retry":
                    self._send(HTTPStatus.NOT_FOUND, b'{"ok":false}', "application/json; charset=utf-8")
                    return
                if not _is_loopback_origin(self.headers.get("Origin", "")):
                    self._send(HTTPStatus.FORBIDDEN, b'{"ok":false}', "application/json; charset=utf-8")
                    return
                started = owner.start_worker()
                body = json.dumps({"ok": True, "restarted": started}).encode("utf-8")
                self._send(HTTPStatus.OK, body, "application/json; charset=utf-8")

        return Handler

    def run_until_ready(self) -> Path | None:
        print(
            f"[agy-bili/bili_pane] bootstrapping UI on {self.origin} (pid={os.getpid()})",
            flush=True,
        )
        self.start_worker()
        try:
            self.server.serve_forever(poll_interval=0.2)
        finally:
            try:
                self.server.server_close()
            except Exception:
                pass
        if self._aborted:
            return None
        return self.venv_py


def _spawn_sidecar(venv_py: Path, *, bound_port: int | None = None) -> int:
    env = child_env(SRC_DIR)
    if bound_port and not (
        env.get("ANTIGRAVITY_SIDECAR_WEB_PORT")
        or env.get("ANTIGRAVITY_SIDECAR_PORT")
        or env.get("PORT")
    ):
        env["ANTIGRAVITY_SIDECAR_WEB_PORT"] = str(bound_port)

    proc = subprocess.Popen([str(venv_py), "-m", "agy_bili.sidecar_server"], env=env)

    def _forward_signal(_signum: int, _frame: Any) -> None:
        if proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _forward_signal)
        except (ValueError, OSError):
            pass

    return proc.wait()


def main() -> int:
    # 1. Active interpreter already has dependencies -> run directly in-process
    if _has_runtime():
        from agy_bili.sidecar_server import run_sidecar

        return run_sidecar()

    # 2. Plugin-local .venv already built for this version -> launch immediately (<1ms check)
    venv_dir = PLUGIN_ROOT / ".venv"
    if is_venv_ready_fast(venv_dir, PLUGIN_ROOT):
        return _spawn_sidecar(venv_python(venv_dir))

    # 3. Cold first run -> bind port immediately with loading UI, install under lock, then hand off
    #    (pick_venv_base_python handles pre-release / 32-bit / older outer Python automatically)
    boot = BootstrapServer()

    def _abort_signal(_signum: int, _frame: Any) -> None:
        threading.Thread(target=boot.stop_server, kwargs={"abort": True}, daemon=True).start()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _abort_signal)
        except (ValueError, OSError):
            pass

    venv_py = boot.run_until_ready()
    if venv_py is None:
        return 0
    return _spawn_sidecar(venv_py, bound_port=boot.port)


if __name__ == "__main__":
    raise SystemExit(main())
