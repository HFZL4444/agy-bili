#!/usr/bin/env python3
"""Pre-publish & CI safety/token-budget gate for agy-bili (inspired by dsh-see-now)."""

from __future__ import annotations

import asyncio
import json
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
MAX_AGENTS_RULE_BYTES = 500
MAX_MCP_SCHEMA_DESC_BYTES = 2800
EXPECTED_MCP_TOOL_COUNT = 9

FORBIDDEN_FILES = (
    "login-state.json",
    "pending-qr.json",
    "vault.db",
    "anon-fp.json",
    ".env",
    ".venv.lock",
    ".bench-history.jsonl",
)


def _check_versions() -> list[str]:
    errs: list[str] = []
    init_text = (REPO_ROOT / "src" / "agy_bili" / "__init__.py").read_text(encoding="utf-8")
    m_init = re.search(r'__version__\s*=\s*"([^"]+)"', init_text)
    v_init = m_init.group(1) if m_init else ""

    pyproj = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    m_py = re.search(r'(?m)^version\s*=\s*"([^"]+)"', pyproj)
    v_py = m_py.group(1) if m_py else ""

    pjson = json.loads((REPO_ROOT / "plugin.json").read_text(encoding="utf-8"))
    v_pj = str(pjson.get("version") or "")

    if not (v_init and v_init == v_py == v_pj):
        errs.append(f"Version mismatch: __init__={v_init!r}, pyproject={v_py!r}, plugin.json={v_pj!r}")
    else:
        print(f"[OK] Version aligned: v{v_init}")
    return errs


def _check_rules_and_sidecar() -> list[str]:
    errs: list[str] = []
    agents_path = REPO_ROOT / "rules" / "AGENTS.md"
    sz = agents_path.stat().st_size
    if sz > MAX_AGENTS_RULE_BYTES:
        errs.append(f"rules/AGENTS.md too large: {sz}B > {MAX_AGENTS_RULE_BYTES}B")
    else:
        print(f"[OK] rules/AGENTS.md size: {sz}B (<= {MAX_AGENTS_RULE_BYTES}B)")

    sc_json = json.loads((REPO_ROOT / "sidecars" / "bili_pane" / "sidecar.json").read_text(encoding="utf-8"))
    raw_sc = json.dumps(sc_json)
    if ".." in raw_sc:
        errs.append("sidecars/bili_pane/sidecar.json must not contain '..' parent path traversal")
    else:
        print("[OK] sidecar.json tarball-safe (no '..')")

    h1 = (REPO_ROOT / "sidecars" / "bili_pane" / "index.html").read_text(encoding="utf-8")
    h2_path = REPO_ROOT / "src" / "agy_bili" / "sidecar_assets" / "index.html"
    if not h2_path.is_file() or h2_path.read_text(encoding="utf-8") != h1:
        errs.append("src/agy_bili/sidecar_assets/index.html drifted from sidecars/bili_pane/index.html")
    else:
        print("[OK] Sidecar HTML synchronized with packaged wheel asset")

    for bad in FORBIDDEN_FILES:
        hits = [
            p for p in REPO_ROOT.rglob(bad)
            if ".venv" not in p.parts and ".git" not in p.parts
        ]
        if hits:
            errs.append(f"Forbidden local state/credential file found in repo: {hits}")
    if not any("Forbidden" in e for e in errs):
        print("[OK] Zero credential/state files in repository")

    return errs


def _check_mcp_budget() -> list[str]:
    errs: list[str] = []
    sys.path.insert(0, str(REPO_ROOT / "src"))
    from agy_bili.mcp_server import mcp

    tools = asyncio.run(mcp.list_tools())
    count = len(tools)
    total_desc = sum(len((t.description or "").encode("utf-8")) for t in tools)
    if count != EXPECTED_MCP_TOOL_COUNT:
        errs.append(f"Expected {EXPECTED_MCP_TOOL_COUNT} MCP tools, found {count}: {[t.name for t in tools]}")
    if total_desc > MAX_MCP_SCHEMA_DESC_BYTES:
        errs.append(
            f"MCP tool description byte budget exceeded: {total_desc}B > {MAX_MCP_SCHEMA_DESC_BYTES}B"
        )
    if not errs:
        print(
            f"[OK] MCP tool count={count}, total description bytes={total_desc}B "
            f"(<= {MAX_MCP_SCHEMA_DESC_BYTES}B budget)"
        )
    return errs


def main() -> int:
    errors: list[str] = []
    errors.extend(_check_versions())
    errors.extend(_check_rules_and_sidecar())
    errors.extend(_check_mcp_budget())

    if errors:
        print("\n[FAIL] Publish guard failed:", file=sys.stderr)
        for e in errors:
            print(f"  - {e}", file=sys.stderr)
        return 1
    print("\n[PASS] All agy-bili publish & token-budget checks passed!")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
