#!/usr/bin/env python3
"""Zero-friction Sidecar UI launcher for agy-bili (`sidecars/bili_pane/main.py`).

Uses the plugin-local `.venv` when present, runs directly if dependencies are already
importable, or bootstraps `.venv` automatically on first run (e.g. AGY Market / git clone).
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parent.parent.parent


def _venv_python(venv_dir: Path) -> Path:
    if os.name == "nt":
        return venv_dir / "Scripts" / "python.exe"
    return venv_dir / "bin" / "python"


def _has_runtime() -> bool:
    return (
        importlib.util.find_spec("agy_bili") is not None
        and importlib.util.find_spec("httpx") is not None
        and importlib.util.find_spec("PIL") is not None
    )


def _bootstrap_venv(venv_dir: Path) -> Path:
    py_exe = _venv_python(venv_dir)
    if not py_exe.is_file():
        print(f"[agy-bili/bili_pane] First run: creating venv at {venv_dir}...", file=sys.stderr, flush=True)
        subprocess.run(
            [sys.executable, "-m", "venv", str(venv_dir)],
            check=True,
            stdout=sys.stderr,
            stderr=sys.stderr,
        )
        print("[agy-bili/bili_pane] Installing dependencies...", file=sys.stderr, flush=True)
        subprocess.run(
            [str(py_exe), "-m", "pip", "install", "-q", str(PLUGIN_ROOT)],
            check=True,
            stdout=sys.stderr,
            stderr=sys.stderr,
        )
    return py_exe


def main() -> int:
    venv_dir = PLUGIN_ROOT / ".venv"
    venv_py = _venv_python(venv_dir)
    if venv_py.is_file() and Path(sys.executable).resolve() != venv_py.resolve():
        return subprocess.call([str(venv_py), "-m", "agy_bili.sidecar_server"])

    if _has_runtime():
        from agy_bili.sidecar_server import run_sidecar

        return run_sidecar()

    if sys.version_info < (3, 10):  # noqa: UP036
        print("[agy-bili/bili_pane] Error: Python 3.10+ is required.", file=sys.stderr, flush=True)
        return 1

    bootstrapped_py = _bootstrap_venv(venv_dir)
    return subprocess.call([str(bootstrapped_py), "-m", "agy_bili.sidecar_server"])


if __name__ == "__main__":
    raise SystemExit(main())
