# Contributing to `agy-bili`

Thank you for helping make `agy-bili` faster, lighter, and more reliable!

## Core Engineering Guardrails (Non-Negotiable)

Before opening a pull request, please make sure your change respects all four project invariants:

1. **100% Read-Only & Compliant**: Never add write/bot endpoints (like, coin, triple, comment post/delete, upload, live broadcast, or DRM/paywall bypass).
2. **Strict Low-Token MCP Budget**: Keep total MCP tools at `9` (extend via existing parameters/CLI subcommands rather than adding new tools). `rules/AGENTS.md` must stay `<= 500B` and total MCP tool descriptions `<= 1200B`.
3. **Local-Only Privacy**: Never commit cookies, `login-state.json`, `pending-qr.json`, `vault.db`, or benchmark history files.
4. **Synced Packaged Wheel Assets**: Whenever you edit `sidecars/bili_pane/index.html`, mirror the identical file to `src/agy_bili/sidecar_assets/index.html`.

## Local Setup & Mandatory Self-Check Gate

```bash
git clone https://github.com/HFZL4444/agy-bili.git
cd agy-bili
python -m venv .venv
# Windows: .venv\Scripts\activate  |  macOS/Linux: source .venv/bin/activate
pip install -e ".[dev]"
```

Run the unified self-check gate before submitting your PR:

```bash
python scripts/release_check.py
```

This runs:
1. `ruff check src tests scripts sidecars`
2. `pytest -q tests`
3. `python scripts/guard_publish.py` (version alignment, Sidecar HTML sync, zero credential leaks, MCP tool budget)
4. `python scripts/bench_release.py --strict` (enforces token efficiency, RSS/heap memory, and cache/FTS5/slides latency budgets)

You can also include a live Bilibili read probe locally:

```bash
python scripts/release_check.py --live --record
```

## Pull Request Checklist

- Keep PRs focused and include regression tests in `tests/`.
- Run `python scripts/release_check.py` with zero failures.
- Describe what changed, how you verified it, and any OS/client specifics (Antigravity, Claude Code, Codex, Cursor, etc.).
