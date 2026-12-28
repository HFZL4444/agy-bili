#!/usr/bin/env python3
"""Unified post-build local self-check gate for agy-bili.

Run after every local version change before pushing/releasing:
    python scripts/release_check.py [--live [BVID]] [--record] [--install]
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _run_step(name: str, cmd: list[str]) -> bool:
    print(f"\n>>> [{name}] {' '.join(cmd)}")
    proc = subprocess.run(cmd, cwd=str(REPO_ROOT), encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        print(f"[FAIL] {name} exited with code {proc.returncode}", file=sys.stderr)
        return False
    return True


def main() -> int:
    _configure_stdio()
    parser = argparse.ArgumentParser(description="Run full agy-bili release self-check gate.")
    parser.add_argument("--live", nargs="?", const="BV1GJ411x7h7", default=None, help="Include live Bilibili read benchmark.")
    parser.add_argument("--record", action="store_true", help="Record benchmark metrics to .bench-history.jsonl.")
    parser.add_argument("--install", action="store_true", help="Also reinstall local plugin and run strict agy validation.")
    args = parser.parse_args()

    py = sys.executable
    bench_cmd = [py, str(REPO_ROOT / "scripts" / "bench_release.py"), "--strict"]
    if args.live:
        bench_cmd.extend(["--live", args.live])
    if args.record:
        bench_cmd.append("--record")

    steps: list[tuple[str, list[str]]] = [
        ("Ruff Lint", [py, "-m", "ruff", "check", "src", "tests", "scripts", "sidecars"]),
        ("Pytest Suite", [py, "-m", "pytest", "-q", "tests"]),
        ("Publish & Token Guard", [py, str(REPO_ROOT / "scripts" / "guard_publish.py")]),
        ("Token / Memory / Latency Self-Check", bench_cmd),
    ]
    if args.install:
        steps.append(("Local Plugin Reinstall & Validate", [py, str(REPO_ROOT / "scripts" / "install.py"), "--reuse-repo-venv"]))

    for name, cmd in steps:
        if not _run_step(name, cmd):
            return 1

    print("\n============================================================")
    print("[ALL PASS] agy-bili local release self-check completed!")
    print("============================================================")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
