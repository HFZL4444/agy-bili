"""Unified machine-readable error envelope for MCP tools, CLI, and Sidecar API.

Gives AI agents deterministic `error_code`, `retryable`, and concise `repair_hint`
fields so they avoid blind retry loops and wasted token quotas.
"""

from __future__ import annotations

import re
import subprocess
from typing import Any

_HTTP_CODE_RE = re.compile(r"\b(412|429|403|404)\b")
_COOKIE_HEADER_RE = re.compile(r"(?i)(cookie\s*:\s*)[^\r\n\"'\\]+")
_SENSITIVE_KV_RE = re.compile(
    r"(?i)\b(SESSDATA|bili_jct|DedeUserID|DedeUserID__ckMd5|ac_time_value|refresh_token)=([^;\s,&\"'\\]+)"
)
_SIGNED_QS_RE = re.compile(
    r"(?i)([?&](?:sign|osign|auth_key|token|access_key|key)=)([^&\s\"'\\]+)"
)
_PROXY_AUTH_RE = re.compile(r"(?i)\b(https?://|socks5h?://|socks4a?://)([^/@\s]+)@")


def redact_sensitive_text(text: str) -> str:
    """Scrub cookies, tokens, signed media URL params, and proxy credentials from error text."""
    if not text:
        return ""
    cleaned = _COOKIE_HEADER_RE.sub(r"\1[REDACTED]", text)
    cleaned = _SENSITIVE_KV_RE.sub(r"\1=[REDACTED]", cleaned)
    cleaned = _SIGNED_QS_RE.sub(r"\1[REDACTED]", cleaned)
    cleaned = _PROXY_AUTH_RE.sub(r"\1***@", cleaned)
    return cleaned


def classify_error(exc: BaseException | str) -> dict[str, Any]:
    """Convert any exception or error text into a compact structured error envelope."""
    if isinstance(exc, subprocess.TimeoutExpired):
        msg = f"Subprocess timed out after {exc.timeout}s"
    elif isinstance(exc, subprocess.CalledProcessError):
        msg = f"Subprocess failed (exit={exc.returncode})"
    else:
        msg = str(exc).strip() or exc.__class__.__name__
    msg = redact_sensitive_text(msg)
    low = msg.lower()

    code = "INTERNAL_ERROR"
    retryable = False
    hint = "Run bili_doctor() to inspect local login, WBI, proxy, and FFmpeg health."

    if "ffmpeg" in low and ("not found" in low or "missing" in low or "install" in low):
        code = "FFMPEG_MISSING"
        retryable = False
        hint = "Install FFmpeg on PATH (Windows: winget install Gyan.FFmpeg; macOS: brew install ffmpeg)."
    elif (
        "412" in low
        or "风控" in msg
        or "precondition failed" in low
        or "-412" in low
    ):
        code = "BILI_412"
        retryable = True
        hint = (
            "Bilibili anti-bot HTTP 412 triggered (often overseas VPN/TUN egress). "
            "Bypass proxy for bilibili.com, set AGY_BILI_PROXY=direct, or refresh login."
        )
    elif "-352" in low or "wbi" in low and ("risk" in low or "signature" in low or "verify" in low):
        code = "BILI_RISK_352"
        retryable = True
        hint = "Bilibili WBI risk check (-352). Refresh login via bili_login(action='refresh') or disable overseas proxy."
    elif (
        "-101" in low
        or "not logged in" in low
        or "login required" in low
        or "requires login" in low
        or "requires qr login" in low
        or "run bili_login" in low
        or "账号未登录" in msg
        or "sessdata" in low
    ):
        code = "AUTH_REQUIRED"
        retryable = False
        hint = "Sign in once via bili_login(action='start') or the AGY Bili sidebar QR tab."
    elif "no cc or ai subtitles" in low or "no subtitle" in low or "暂无可用字幕" in msg:
        code = "NO_SUBTITLE"
        retryable = False
        hint = "Use bili_media(mode='slides') for PPT/board frames or bili_media(mode='audio', transcribe='local')."
    elif "429" in low or "rate limit" in low or "too many" in low or "请求过于频繁" in msg:
        code = "RATE_LIMITED"
        retryable = True
        hint = "Wait a few seconds before retrying or reduce batch concurrency."
    elif (
        "-404" in low
        or "not found" in low
        or "稿件不可见" in msg
        or "啥都木有" in msg
        or "不存在" in msg
    ):
        code = "NOT_FOUND"
        retryable = False
        hint = "Verify the Bilibili URL/BV/ID is public and still exists."
    elif isinstance(exc, ValueError) and "profile" in low:
        code = "INVALID_PROFILE"
        retryable = False
        hint = "Use 1-32 alphanumeric characters, '.', '_', or '-' for --profile / AGY_BILI_PROFILE."
    elif (
        isinstance(exc, ValueError)
        or "unsupported" in low
        or "invalid" in low
        or "could not parse" in low
        or "missing" in low
        or "-400" in low
    ):
        code = "INVALID_URL"
        retryable = False
        hint = "Pass a valid Bilibili video (BV/av), b23.tv link, collection, dynamic/Opus, cv article, or space URL."
    elif (
        "timeout" in low
        or "timed out" in low
        or "connect" in low
        or "ssl" in low
        or "network" in low
        or "dns" in low
    ):
        code = "NETWORK_ERROR"
        retryable = True
        hint = "Check network connectivity or proxy settings (AGY_BILI_PROXY=direct|system|<url>)."
    else:
        m = _HTTP_CODE_RE.search(msg)
        if m and m.group(1) == "403":
            code = "BILI_403"
            retryable = False
            hint = "Access denied by Bilibili (region-locked, paid/DRM content, or expired cookie)."

    return {
        "ok": False,
        "error_code": code,
        "retryable": retryable,
        "error": msg,
        "repair_hint": hint,
    }
