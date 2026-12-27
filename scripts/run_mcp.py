#!/usr/bin/env python3
"""Zero-friction MCP launcher for agy-bili.

Allows cloning or installing agy-bili directly from GitHub / AGY Market without
manually pre-installing Python dependencies: on first run it creates a local
`.venv` inside the plugin directory (logging only to stderr so MCP stdout stays
pure JSON-RPC) and then executes `agy_bili.mcp_server`.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parent.parent


def _venv_python(venv_dir: Path) -> Path:
    if os.name == "nt":
        return venv_dir / "Scripts" / "python.exe"
    return venv_dir / "bin" / "python"


def _has_runtime() -> bool:
    return (
        importlib.util.find_spec("agy_bili") is not None
        and importlib.util.find_spec("mcp") is not None
        and importlib.util.find_spec("httpx") is not None
    )


def _bootstrap_venv(venv_dir: Path) -> Path:
    py_exe = _venv_python(venv_dir)
    if not py_exe.is_file():
        print(f"[agy-bili] First run: creating local venv at {venv_dir}...", file=sys.stderr, flush=True)
        subprocess.run(
            [sys.executable, "-m", "venv", str(venv_dir)],
            check=True,
            stdout=sys.stderr,
            stderr=sys.stderr,
        )
        print("[agy-bili] Installing dependencies into plugin venv...", file=sys.stderr, flush=True)
        subprocess.run(
            [str(py_exe), "-m", "pip", "install", "-q", str(PLUGIN_ROOT)],
            check=True,
            stdout=sys.stderr,
            stderr=sys.stderr,
        )
    return py_exe


def main() -> int:
    # 1. Prefer an existing plugin-local .venv if present
    venv_dir = PLUGIN_ROOT / ".venv"
    venv_py = _venv_python(venv_dir)
    if venv_py.is_file():
        if Path(sys.executable).resolve() != venv_py.resolve():
            return subprocess.call([str(venv_py), "-m", "agy_bili.mcp_server"])

    # 2. If dependencies are already importable in the active interpreter, run directly
    if _has_runtime():
        from agy_bili.mcp_server import run

        run()
        return 0

    # 3. Auto-bootstrap plugin-local .venv on first launch (e.g. direct git clone / AGY Market)
    if sys.version_info < (3, 10):  # noqa: UP036
        print("[agy-bili] Error: Python 3.10+ is required.", file=sys.stderr, flush=True)
        return 1

    bootstrapped_py = _bootstrap_venv(venv_dir)
    return subprocess.call([str(bootstrapped_py), "-m", "agy_bili.mcp_server"])


if __name__ == "__main__":
    raise SystemExit(main())
