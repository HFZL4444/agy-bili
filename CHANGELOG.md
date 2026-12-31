# Changelog

All notable changes to **`agy-bili`** are documented in this file.

## [1.0.0] - 2026-12-31 — 「大道至简」Stable 1.0 Release

### Added
- **Portable Second Brain Vault Export & Cross-Machine Migration (`agy-bili vault --export / --import`, Sidecar Backup)**:
  - Export `~/.agy-bili/vault.db` documents, optional local vectors, and permanent `~/.agy-bili/asr_cache/` transcripts to `.zip` bundles, `.json` snapshots, or Obsidian-ready static Markdown archives (`--format zip|json|md`) with **strictly zero credentials** included.
  - Idempotent cross-machine `--import` restores FTS5 full-text indexes, vectors, and ASR transcripts while preserving newer local records and blocking ZipSlip / credential injection.
- **Adaptive Light & Dark Theme in Antigravity Sidecar & Local Workbench**:
  - Added full `@media (prefers-color-scheme: light)` support plus a manual `自动 / ☀ 浅色 / 🌙 深色` theme toggle persisted locally.
- **Git-Free One-Line Installers & CLI Shell Completion**:
  - `install.ps1` and `install.sh` now automatically fall back to official GitHub ZIP/tarball archives when `git` is not installed on the user's system.
  - Enabled native Typer shell tab-completion (`--install-completion` / `--show-completion`) across PowerShell, Bash, and Zsh.
- **1.0 Stable MCP Contract Lock, Subprocess Stdio E2E Test & Container Hardening**:
  - Froze the 9-tool MCP schema contract and 12 deterministic `error_code` envelopes with CI snapshot + real stdio JSON-RPC handshake tests (`tests/test_v100.py`).
  - Hardened `Dockerfile` with a non-root `agybili` (`UID 10001`) runtime user and OCI labels; added `SECURITY.md` and `CHANGELOG.md`.

### Fixed
- **Zero-Failure First-Launch Sidecar Bootstrap & Cross-Process `.venv` Lock**:
  - Eliminated cold-start "读取失败" errors on fresh AGY Market / GitHub installs: `sidecars/bili_pane/main.py` now binds the loopback HTTP port immediately (<50ms) with a minimalist adaptive Light/Dark setup progress screen (with live stage updates, auto-reload handoff, and one-click retry on network errors) while dependencies install in the background.
  - Added an OS-level cross-process `.venv.lock` (`scripts/_venv_bootstrap.py`) shared by `scripts/run_mcp.py` and `sidecars/bili_pane/main.py`, preventing concurrent MCP + Sidecar `venv`/`pip` collisions on Windows/macOS/Linux, plus a `<1ms` versioned `.agy_bili_ready` fast-path marker and automatic stable 64-bit Python selection on Windows.
- **Security Hardening & Community Fixes (Huge thanks to [@Penrix](https://github.com/Penrix) / `Blanc_X_` PR #11, [@devil233-ui](https://github.com/devil233-ui) PR #14, [@xxxxb0109](https://github.com/xxxxb0109) PR #13, and [@HanasonoBeni](https://github.com/HanasonoBeni) PR #5!)**:
  - **Domain-Scoped Cookies & Per-Hop SSRF Defense (PR #11)**: Scoped session cookies strictly to `.bilibili.com` via `httpx.Cookies`, switched short-link resolution, subtitle CDN fetching, and Sidecar thumbnail proxying to anonymous `follow_redirects=False` clients validating every redirect hop against official Bilibili domains, and bounded MCP `export_notes` writes to `~/.agy-bili/notes` (or `AGY_BILI_EXPORT_ROOTS`); added `AGY_BILI_FFMPEG_CONCURRENCY` (`1..8`).
  - **QR Auto-Refresh Header Alignment & SOCKS Proxy Installer Fix (PR #14)**: Aligned `start_qr_login()` / `poll_qr_login()` `Origin`/`Referer` headers to `www.bilibili.com` so Bilibili reliably issues `refresh_token` (with `redir_url` query fallback), clarified `still_fresh_no_refresh_token` status, and stripped `socks*` proxy env vars during fresh `.venv` `pip install` (`scripts/install.py` and `scripts/_venv_bootstrap.py`).
  - **Zero-Cookie FFmpeg, Redacted Diagnostics & Safe Uninstall (with PR #13 ideas)**: Removed `Cookie` headers from FFmpeg `argv`, wrapped FFmpeg execution so `TimeoutExpired` and `stderr` never expose credentials or signed CDN URLs, redacted custom `AGY_BILI_PROXY` credentials (including malformed percent-encoded `%40` URLs returning `<invalid-proxy-url>`), enforced `fullmatch` allowlist + Windows reserved device-name checks on `lang`/cache keys, tightened Windows `login-state.json` ACLs (`icacls`), guarded `scripts/install.py uninstall` against non-plugin/symlink/home/root/cwd paths, and added opt-in `agy-bili logout --purge-cache / --purge-all`.
  - Fixed unauthenticated `Watch History` / `Watch Later` / `Followed UPs Feed` (`requires QR login`) error envelopes to classify deterministically as `AUTH_REQUIRED` instead of `INTERNAL_ERROR`.

---

## [0.9.0] - 2026-12-30 — 「第二大脑」Second Brain & Read-Only Feeds
- Extended `bili_list` (zero new MCP tools) with read-only `feed` (followed UPs' video dynamics), `popular`, and `rank` (site-wide & category rankings), plus automatic `/view` video `tags` indexing.
- Upgraded `KnowledgeVault` with anti-zero-recall FTS5 BM25 (`AND` → relaxed `OR` fallback), cross-video viewpoint comparison (`sort="compare"` / `agy-bili vault --compare`), seamless `tags` schema migration, and optional local embedding RRF fusion.
- Added Comment Errata & Pitfall Radar 2.0 (`errata`, `pitfall`, `summary`, `timestamp`) across `bili_comments`, Sidecar UI, and Obsidian Markdown notes, plus multi-select cross-video prompt generation in the Sidecar Knowledge Board.

## [0.8.0] - 2026-12-30 — 「耳聪目明」Local ASR Closed Loop & Hear×See Sync
- Added `agy-bili setup-asr` pure-stdlib hardware advisor, automatic `.m4a` → 16kHz WAV conversion for `whisper.cpp`, and permanent `~/.agy-bili/asr_cache/` transcript hydration (`<1ms` repeat hits).
- Added interval-accurate PPT `slides` × spoken transcript alignment (`slide_anchors`), zero-reencode DASH `-c:a copy` audio extraction, `mode="podcast"` (`32k 16kHz mono`), `--profile` / `AGY_BILI_PROFILE` multi-account isolation, Doctor 2.0 dual WBI+Passport diagnostics, human `"zh"` > `"ai-zh"` subtitle fix, and `<70 MB` idle MCP RSS via lazy imports.

## [0.7.0] - 2026-12-29 — 「见字如面」Illustrated Study Pack & Error Envelopes
- Illustrated Obsidian Markdown exports (`--with-slides`, `--with-peaks`), UTF-8-SIG Anki flashcard CSV (`--anki-csv`), `manifest.json` incremental course sync, read-only `agy-bili export-fav`, unified structured error envelopes, and OS-native Sidecar clipboard bridge.

## [0.6.0 – 0.6.2] - 2026-12-28 — Efficiency Gate, Patch-Aligned Slides & Local FTS5 Vault
- Perceptual dHash PPT `slides` & weighted danmaku `peaks` 32px patch-aligned contact sheets, local SQLite FTS5 `vault.db`, community QR/Sidecar auth improvements (`v0.6.1`), and automated token/memory/latency release gate (`scripts/release_check.py`, `-88.8%` paging metadata pruning in `v0.6.2`).

## [0.5.0] - 2026-12-27 — Initial Open-Source & PyPI Release
- 100% read-only transcript-first Bilibili MCP server & Google Antigravity plugin with local QR login + RSA-OAEP silent cookie refresh, direct-first proxy bypass, multi-part/collection search, Opus/article/space/bangumi routing, and native Loopback Sidecar UI.
