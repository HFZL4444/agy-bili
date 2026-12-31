#!/usr/bin/env python3
"""Zero-friction MCP launcher for agy-bili.

Allows cloning or installing agy-bili directly from GitHub / AGY Market without
manually pre-installing Python dependencies: runs directly when the active Python
already has the runtime dependencies, or creates/repairs a local `.venv` inside the
plugin directory under a cross-process lock (logging only to stderr so MCP stdout
stays pure JSON-RPC).
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
PLUGIN_ROOT = SCRIPTS_DIR.parent
SRC_DIR = PLUGIN_ROOT / "src"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from _venv_bootstrap import (  # noqa: E402
    bootstrap_or_repair_venv,
    child_env,
    is_venv_ready_fast,
    venv_python,
)


def _ensure_src_on_path() -> None:
    src_str = str(SRC_DIR)
    if SRC_DIR.is_dir() and src_str not in sys.path:
        sys.path.insert(0, src_str)


def _has_runtime() -> bool:
    _ensure_src_on_path()
    return (
        importlib.util.find_spec("agy_bili.mcp_server") is not None
        and importlib.util.find_spec("mcp") is not None
        and importlib.util.find_spec("httpx") is not None
    )


def main() -> int:
    # 1. If dependencies are already importable in the active interpreter, run directly
    if _has_runtime():
        from agy_bili.mcp_server import run

        run()
        return 0

    # 2. Otherwise use or auto-bootstrap/repair the plugin-local .venv under a cross-process lock
    #    (pick_venv_base_python automatically resolves a stable 64-bit Python 3.10+ if available)
    venv_dir = PLUGIN_ROOT / ".venv"
    if is_venv_ready_fast(venv_dir, PLUGIN_ROOT):
        bootstrapped_py = venv_python(venv_dir)
    else:
        bootstrapped_py = bootstrap_or_repair_venv(
            PLUGIN_ROOT,
            SRC_DIR,
            on_status=lambda _stage, msg: print(f"[agy-bili] {msg}", file=sys.stderr, flush=True),
        )
    return subprocess.call([str(bootstrapped_py), "-m", "agy_bili.mcp_server"], env=child_env(SRC_DIR))


if __name__ == "__main__":
    raise SystemExit(main())
