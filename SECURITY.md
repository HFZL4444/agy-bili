# Security & Privacy Policy

`agy-bili` is designed from the ground up as a **100% read-only, local-first** knowledge tool for personal study and research.

## Security Guarantees

1. **Strictly 100% Read-Only Operations**
   - `agy-bili` never performs write or bot actions on Bilibili (no liking, coin-tipping, favoriting, commenting, following, messaging, uploading, or history deletion).
   - It accesses only public Bilibili web endpoints and content visible to your own voluntarily signed-in session. It never bypasses DRM, paid/VIP walls, or CAPTCHA challenges.

2. **Local-Only Credential Storage, Domain-Scoped Cookies & Portable Backup Isolation**
   - QR login credentials (`SESSDATA`, `bili_jct`, `refresh_token`) reside exclusively on your machine under `~/.agy-bili/login-state.json` (or `~/.agy-bili/profiles/<name>/login-state.json`) with user-only file permissions (`0600` on POSIX, current-user ACL via `icacls` on Windows).
   - Authenticated HTTP clients bind session cookies strictly to `.bilibili.com` via a scoped cookie jar (`httpx.Cookies`), never sending credentials to non-Bilibili hosts, redirects, subtitle CDNs, thumbnail proxies, or FFmpeg process arguments.
   - Error envelopes (`classify_error`) and `doctor` diagnostics automatically redact cookies, signed CDN tokens, subprocess timeout commands, and proxy credentials (`user:pass@`).
   - Portable Second Brain backups (`agy-bili vault --export`) explicitly exclude all credential, cookie, fingerprint, and WBI token files, and `agy-bili vault --import` enforces strict ZipSlip path-traversal and forbidden-file checks.

3. **Prompt-Injection & Untrusted Content Isolation**
   - Video descriptions, subtitles, comments, danmaku, dynamics, and column articles are external user-generated content and are explicitly tagged `"untrusted_content": true` in tool responses and agent playbooks.
   - MCP note exports (`bili_series(mode="export_notes")`) restrict `output_dir` strictly to `~/.agy-bili/notes` (or explicit directories in `AGY_BILI_EXPORT_ROOTS`) to prevent prompt-injection arbitrary writes.

4. **Short-Link Redirect, Media Stream & Loopback Sidecar Hardening**
   - Short-link URL resolution (`resolve_any_target`), subtitle CDN fetching (`is_allowed_subtitle_url`), and thumbnail proxying (`_fetch_thumb`) run unauthenticated (`follow_redirects=False`) and validate every redirect hop against official Bilibili domains, blocking arbitrary-URL SSRF.
   - FFmpeg stream inputs enforce an explicit protocol allowlist (`file,http,https,tcp,tls,crypto`), strict Bilibili CDN domain validation (`validate_media_stream_url`), zero `Cookie` headers in process `argv`, and redacted timeout/stderr reporting.
   - The local Sidecar workbench binds exclusively to `127.0.0.1`, validates `Origin` headers, and requires per-session CSRF token authentication (`X-Sidecar-Token`) on all API endpoints.

## Reporting a Vulnerability

If you discover a security or privacy issue (such as credential leakage, SSRF, origin bypass, or path traversal), please open a private security advisory on GitHub (`https://github.com/HFZL4444/agy-bili/security/advisories/new`) rather than posting live exploit details in public comments.
