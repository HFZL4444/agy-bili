#!/usr/bin/env python3
"""Pure-stdlib cross-process `.venv` bootstrap & locking helper for agy-bili.

Shared by `scripts/run_mcp.py`, `sidecars/bili_pane/main.py`, and `scripts/install.py`
so concurrent MCP + Sidecar cold starts never collide while creating `.venv` or running
`pip install` on Windows/macOS/Linux.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import struct
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path

READY_STAMP_NAME = ".agy_bili_ready"
LOCK_FILE_NAME = ".venv.lock"
DEFAULT_REQUIRED_MODULES: tuple[str, ...] = (
    "mcp",
    "httpx",
    "PIL",
    "agy_bili.mcp_server",
    "agy_bili.sidecar_server",
)


def _is_preferred_base_python() -> bool:
    """Return True if current interpreter is stable 64-bit Python 3.10–3.14."""
    ver = sys.version_info
    if ver < (3, 10) or ver.releaselevel != "final":
        return False
    if os.name == "nt" and struct.calcsize("P") < 8:
        return False
    return True


def pick_venv_base_python() -> str:
    """Select the most reliable Python 3.10+ interpreter for creating `.venv`.

    Avoids pre-release (e.g. 3.15 alpha) or 32-bit Windows default `python` builds
    that lack prebuilt binary wheels for `pydantic-core` / `Pillow` when a stable
    64-bit Python 3.10–3.13 is available via `py` launcher or PATH.
    """
    if _is_preferred_base_python():
        return sys.executable

    candidates: list[list[str]] = []
    if os.name == "nt" and shutil.which("py"):
        for flag in ("-3.12", "-3.11", "-3.13", "-3.10", "-3.14", "-3"):
            candidates.append(["py", flag])
    for cmd in ("python3.12", "python3.11", "python3.13", "python3.10", "python3"):
        found = shutil.which(cmd)
        if found:
            candidates.append([found])

    probe = (
        "import struct, sys; "
        "ok = sys.version_info >= (3, 10) and sys.version_info.releaselevel == 'final' "
        "and (sys.platform != 'win32' or struct.calcsize('P') >= 8); "
        "print(sys.executable if ok else '')"
    )
    for prefix in candidates:
        try:
            proc = subprocess.run(
                [*prefix, "-c", probe],
                capture_output=True,
                text=True,
                timeout=5,
            )
            exe = (proc.stdout or "").strip()
            if proc.returncode == 0 and exe and Path(exe).is_file():
                return exe
        except Exception:
            continue

    if sys.version_info >= (3, 10):  # noqa: UP036
        return sys.executable
    raise RuntimeError("未找到Python 3.10+运行环境，请安装Python 3.10及以上版本。")


def venv_python(venv_dir: Path) -> Path:
    if os.name == "nt":
        return venv_dir / "Scripts" / "python.exe"
    return venv_dir / "bin" / "python"


def child_env(src_dir: Path) -> dict[str, str]:
    env = dict(os.environ)
    if src_dir.is_dir():
        existing = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = f"{src_dir}{os.pathsep}{existing}" if existing else str(src_dir)
    return env


def plugin_version_stamp(plugin_root: Path) -> str:
    pj = plugin_root / "plugin.json"
    if pj.is_file():
        try:
            data = json.loads(pj.read_text(encoding="utf-8"))
            ver = str(data.get("version") or "").strip()
            if ver:
                return ver
        except Exception:
            pass
    return "unknown"


def _site_packages_dirs(venv_dir: Path) -> list[Path]:
    if os.name == "nt":
        sp = venv_dir / "Lib" / "site-packages"
        return [sp] if sp.is_dir() else []
    lib_dir = venv_dir / "lib"
    if not lib_dir.is_dir():
        return []
    return [p for p in lib_dir.glob("python*/site-packages") if p.is_dir()]


def is_venv_ready_fast(venv_dir: Path, plugin_root: Path) -> bool:
    """Sub-millisecond check confirming `.venv` was completely built for this version."""
    if not venv_python(venv_dir).is_file():
        return False
    stamp = venv_dir / READY_STAMP_NAME
    if not stamp.is_file():
        return False
    try:
        recorded = stamp.read_text(encoding="utf-8").strip()
    except OSError:
        return False
    if recorded != plugin_version_stamp(plugin_root):
        return False
    sp_dirs = _site_packages_dirs(venv_dir)
    if not sp_dirs:
        return False
    return any(
        (sp / "httpx").exists() and (sp / "PIL").exists() and (sp / "mcp").exists()
        for sp in sp_dirs
    )


def write_ready_stamp(venv_dir: Path, plugin_root: Path) -> None:
    stamp = venv_dir / READY_STAMP_NAME
    stamp.write_text(plugin_version_stamp(plugin_root) + "\n", encoding="utf-8")


def venv_has_deps(
    py_exe: Path,
    src_dir: Path,
    modules: tuple[str, ...] = DEFAULT_REQUIRED_MODULES,
) -> bool:
    if not py_exe.is_file():
        return False
    import_stmt = "import " + ", ".join(modules)
    proc = subprocess.run(
        [str(py_exe), "-c", import_stmt],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=child_env(src_dir),
    )
    return proc.returncode == 0


def _try_lock_file(fh: object) -> bool:
    fd = fh.fileno()  # type: ignore[attr-defined]
    if os.name == "nt":
        import msvcrt

        fh.seek(0)  # type: ignore[attr-defined]
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False
    import fcntl

    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def _unlock_file(fh: object) -> None:
    fd = fh.fileno()  # type: ignore[attr-defined]
    if os.name == "nt":
        import msvcrt

        try:
            fh.seek(0)  # type: ignore[attr-defined]
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        return
    import fcntl

    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass


@contextlib.contextmanager
def acquire_venv_lock(
    plugin_root: Path,
    *,
    timeout_sec: float = 300.0,
    poll_sec: float = 0.2,
    on_wait: Callable[[float], None] | None = None,
) -> Iterator[None]:
    """Acquire an OS-level advisory lock preventing concurrent `.venv` creation/pip races."""
    plugin_root.mkdir(parents=True, exist_ok=True)
    lock_path = plugin_root / LOCK_FILE_NAME
    fh = lock_path.open("a+b")
    try:
        fh.seek(0, os.SEEK_END)
        if fh.tell() == 0:
            fh.write(b"1")
            fh.flush()

        start = time.monotonic()
        notified = False
        while not _try_lock_file(fh):
            elapsed = time.monotonic() - start
            if elapsed >= timeout_sec:
                raise TimeoutError(
                    f"Timed out after {int(timeout_sec)}s waiting for {lock_path.name}"
                )
            if on_wait is not None and not notified:
                on_wait(elapsed)
                notified = True
            time.sleep(poll_sec)

        try:
            yield
        finally:
            _unlock_file(fh)
    finally:
        fh.close()


def _tail_error(stderr_text: str, max_lines: int = 3) -> str:
    lines = [ln.strip() for ln in (stderr_text or "").splitlines() if ln.strip()]
    return " | ".join(lines[-max_lines:]) if lines else "unknown subprocess error"


def _pip_env(base_env: dict[str, str] | None = None) -> dict[str, str]:
    """Strip SOCKS proxy env vars so pip inside a fresh venv (without PySocks) won't fail."""
    env = dict(os.environ if base_env is None else base_env)
    for key in list(env.keys()):
        if key.lower() in {"http_proxy", "https_proxy", "all_proxy"}:
            if env[key].strip().lower().startswith("socks"):
                env.pop(key, None)
    return env


def _run_step(cmd: list[str], *, env: dict[str, str] | None = None) -> None:
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
    )
    if proc.returncode != 0:
        detail = _tail_error(proc.stderr or proc.stdout)
        raise RuntimeError(f"Command failed (exit {proc.returncode}): {detail}")


def bootstrap_or_repair_venv(
    plugin_root: Path,
    src_dir: Path,
    *,
    required_modules: tuple[str, ...] = DEFAULT_REQUIRED_MODULES,
    on_status: Callable[[str, str], None] | None = None,
    lock_timeout_sec: float = 300.0,
) -> Path:
    """Create or repair `<plugin>/.venv` safely under a cross-process file lock."""
    venv_dir = plugin_root / ".venv"
    py_exe = venv_python(venv_dir)
    if is_venv_ready_fast(venv_dir, plugin_root):
        return py_exe

    def _emit(stage: str, msg: str) -> None:
        if on_status is not None:
            on_status(stage, msg)

    with acquire_venv_lock(
        plugin_root,
        timeout_sec=lock_timeout_sec,
        on_wait=lambda _sec: _emit("waiting_lock", "另一进程正在初始化运行环境，正在等待就绪..."),
    ):
        if is_venv_ready_fast(venv_dir, plugin_root):
            _emit("ready", "运行环境已就绪，正在启动工作台...")
            return py_exe

        base_py = pick_venv_base_python()
        if not py_exe.is_file():
            _emit("creating_venv", "正在创建隔离Python虚拟环境（仅首次需要）...")
            _run_step([base_py, "-m", "venv", str(venv_dir)])

        if not venv_has_deps(py_exe, src_dir, required_modules):
            # Auto-heal half-created venvs where pip was interrupted on an earlier launch
            pip_ok = (
                subprocess.run(
                    [str(py_exe), "-m", "pip", "--version"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                ).returncode
                == 0
            )
            if not pip_ok:
                _emit("creating_venv", "检测到未完成的虚拟环境，正在自动重建...")
                _run_step([base_py, "-m", "venv", "--clear", str(venv_dir)])

            _emit("installing_deps", "正在安装轻量依赖（httpx/Pillow/MCP，仅首次需要约15至40秒）...")
            _run_step(
                [
                    str(py_exe),
                    "-m",
                    "pip",
                    "install",
                    "--prefer-binary",
                    "--disable-pip-version-check",
                    "--no-input",
                    "-q",
                    str(plugin_root),
                ],
                env=_pip_env(),
            )
            if not venv_has_deps(py_exe, src_dir, required_modules):
                raise RuntimeError("依赖安装完成但运行时自检未通过，请检查Python环境或网络。")

        write_ready_stamp(venv_dir, plugin_root)
        _emit("ready", "运行环境已就绪，正在启动工作台...")
        return py_exe
