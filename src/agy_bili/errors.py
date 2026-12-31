"""Unified machine-readable error envelope for MCP tools, CLI, and Sidecar API.

Gives AI agents deterministic `error_code`, `retryable`, and concise `repair_hint`
fields so they avoid blind retry loops and wasted token quotas.
"""

from __future__ import annotations

import ipaddress
import re
import subprocess
from typing import Any
from urllib.parse import urlsplit

_HTTP_CODE_RE = re.compile(r"\b(412|429|403|404)\b")
_HTTP_404_RE = re.compile(r"\bhttp\s+404\b")
_ALLOWED_PROXY_SCHEMES = frozenset({"http", "https", "socks4", "socks4a", "socks5", "socks5h"})
_SAFE_HOSTNAME_RE = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*$"
)
INVALID_PROXY_URL_PLACEHOLDER = "<invalid-proxy-url>"

_PROXY_CREDS_RE = re.compile(r"((?:https?|socks(?:4a?|5h?))://)([^\s/?#]+)@", re.IGNORECASE)
_MALFORMED_PROXY_CREDS_RE = re.compile(
    r"((?:https?|socks(?:4a?|5h?))://)([^\s]+)@([^\s/?#]+:\d+)", re.IGNORECASE
)
_ENCODED_PROXY_CREDS_RE = re.compile(
    r"((?:https?|socks(?:4a?|5h?))://)[^\s/?#]*%40([^\s/?#]+)", re.IGNORECASE
)
_DICT_HEADER_RE = re.compile(
    r"""(?i)(["'])(?:set-cookie|cookie|proxy-authorization|authorization)\1\s*:\s*(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\r\n,}\]]+)"""
)
_FFMPEG_HEADERS_QUOTED_RE = re.compile(
    r"""(?i)((?:'|")?-headers(?:'|")?\s*[,=:]?\s*)(?:'(?:\\.|[^'\\])*'|"(?:\\.|[^"\\])*")"""
)
_FFMPEG_HEADERS_UNQUOTED_RE = re.compile(
    r"""(?i)((?:^|[\s(,\[])-headers\s+)(?!\[REDACTED\])(?:(?!\s+-[A-Za-z])[^\r\n])+(?:\r?\n[ \t]+[^\r\n]*)*"""
)
_SENSITIVE_HEADER_RE = re.compile(
    r"""(?i)\b(?:set-cookie|cookie|proxy-authorization|authorization)\s*:\s*(?:[^\r\n\\]|\\(?![rn]))+(?:\r?\n[ \t]+[^\r\n]*)*"""
)
_URL_WITH_QUERY_RE = re.compile(r"""(?i)(https?://[^\s'"<>?]+)\?[^\s'"<>]+""")
_AUTH_TOKEN_KV_RE = re.compile(
    r"""(?i)(?:"|')?\b(?:SESSDATA|bili_jct|DedeUserID(?:__ckMd5)?|refresh_token|refresh_csrf|ac_time_value|qrcode_key)(?:"|')?\s*[:=]\s*(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\s&;'"\r\n<>{}]+)"""
)
_SENSITIVE_QUERY_PARAM_RE = re.compile(
    r"""(?i)([?&])(csrf|access_key|auth_key|sign|upsig|uparams|token|sig|w_rid|secret|password|passwd|pwd|mid|trid|uipk|deadline|oi)=[^\s&'"<>]*"""
)

_SAFE_SUBTITLE_NOTES = frozenset(
    {
        "No anonymous subtitles returned. Bilibili restricts AI subtitles (ai-zh) "
        "to logged-in accounts — run bili_login(action='start') once to unlock.",
        "This video has no CC or AI subtitles on Bilibili. Use bili_media(mode='audio') "
        "to download a lightweight audio track for direct listening.",
        "Subtitle fetch blocked: disallowed subtitle URL",
        "Subtitle fetch failed",
    }
)
_SAFE_SUBTITLE_FAILED_RE = re.compile(
    r"^Subtitle fetch failed: (?:"
    r"(?:player|subtitle) API error \(code=(?:-?\d+|invalid)\)"
    r"|HTTP [1-5]\d{2}"
    r"|invalid subtitle (?:JSON|payload)"
    r"|missing subtitle body"
    r"|Invalid URL or proxy configuration"
    r"|Proxy connection error"
    r"|HTTP 412 anti-bot block"
    r"|Bilibili risk check \(-352\)"
    r"|Account not logged in \(-101\)"
    r"|Network (?:timeout|error)(?: \([A-Za-z0-9_]+\))?"
    r"|SSL/TLS error"
    r"|DNS resolution error"
    r"|Invalid or unreachable proxy configuration"
    r"|HTTP status error"
    r"|HTTP client error \([A-Za-z0-9_]+\)"
    r"|Request failed(?: \([A-Za-z0-9_]+\))?"
    r")(?: \([a-z0-9.-]{1,120}\))?$"
)

_SAFE_STATUS_ERRORS = frozenset(
    {
        "Invalid URL or proxy configuration",
        "Proxy connection error",
        "HTTP 412 anti-bot block",
        "Bilibili risk check (-352)",
        "Account not logged in (-101)",
        "Network timeout",
        "SSL/TLS error",
        "DNS resolution error",
        "Invalid or unreachable proxy configuration",
        "HTTP status error",
        "Request failed",
    }
)
_SAFE_STRUCTURED_ERR_RE = re.compile(
    r"^(?:HTTP \d{3}|Network (?:timeout|error) \([A-Za-z0-9_]+\)|HTTP client error \([A-Za-z0-9_]+\)|Request failed \([A-Za-z0-9_]+\)|Command timed out after [0-9.]+s\.|Command failed with exit code -?\d+\.)$"
)


def _is_valid_proxy_host(host: str) -> bool:
    if not host or "%" in host or "\\" in host or ".." in host or len(host) > 253:
        return False
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        pass
    h = host[:-1] if host.endswith(".") else host
    return bool(h and _SAFE_HOSTNAME_RE.fullmatch(h))


def _reconstruct_proxy_url(url: str, *, include_userinfo_mask: bool) -> str:
    raw = (url or "").strip()
    if not raw:
        return ""
    if any(ch.isspace() or ord(ch) < 0x20 for ch in raw):
        return INVALID_PROXY_URL_PLACEHOLDER
    try:
        parsed = urlsplit(raw)
        scheme = parsed.scheme.lower()
        if scheme not in _ALLOWED_PROXY_SCHEMES:
            return INVALID_PROXY_URL_PLACEHOLDER
        host = (parsed.hostname or "").strip().lower()
        if not _is_valid_proxy_host(host):
            return INVALID_PROXY_URL_PLACEHOLDER
        port = parsed.port
    except ValueError:
        return INVALID_PROXY_URL_PLACEHOLDER
    if any("@" in part for part in (parsed.path, parsed.query, parsed.fragment)):
        return INVALID_PROXY_URL_PLACEHOLDER
    host_disp = f"[{host}]" if ":" in host else host
    has_userinfo = parsed.username is not None or parsed.password is not None
    userinfo_prefix = "***@" if (include_userinfo_mask and has_userinfo) else ""
    port_suffix = f":{port}" if port is not None else ""
    return f"{scheme}://{userinfo_prefix}{host_disp}{port_suffix}"


def format_safe_proxy_url(url: str) -> str:
    """Reconstruct `scheme://host[:port]` for diagnostics, dropping userinfo/path/query/fragment."""
    return _reconstruct_proxy_url(url, include_userinfo_mask=False)


def redact_proxy_url(url: str) -> str:
    """Reconstruct a proxy URL with any userinfo masked as `***@` and path/query/fragment stripped."""
    return _reconstruct_proxy_url(url, include_userinfo_mask=True)


def redact_sensitive_text(text: str) -> str:
    """Redact cookies, FFmpeg `-headers` blocks, auth tokens, proxy credentials, and URL queries."""
    if not text:
        return ""
    cleaned = _DICT_HEADER_RE.sub("[REDACTED]", text)
    cleaned = _FFMPEG_HEADERS_QUOTED_RE.sub(r"\1[REDACTED]", cleaned)
    cleaned = _FFMPEG_HEADERS_UNQUOTED_RE.sub(r"\1[REDACTED]", cleaned)
    cleaned = _SENSITIVE_HEADER_RE.sub("[REDACTED]", cleaned)
    cleaned = _MALFORMED_PROXY_CREDS_RE.sub(r"\1***@\3", cleaned)
    cleaned = _ENCODED_PROXY_CREDS_RE.sub(r"\1***@\2", cleaned)
    cleaned = _PROXY_CREDS_RE.sub(r"\1***@", cleaned)
    cleaned = _URL_WITH_QUERY_RE.sub(r"\1?[REDACTED]", cleaned)
    cleaned = _AUTH_TOKEN_KV_RE.sub("[REDACTED]", cleaned)
    cleaned = _SENSITIVE_QUERY_PARAM_RE.sub(r"\1\2=[REDACTED]", cleaned)
    return cleaned


def summarize_exception(exc: BaseException) -> str:
    """Return a bounded safe error summary without echoing raw URLs, headers, or proxy strings."""
    if isinstance(exc, subprocess.TimeoutExpired):
        timeout_val = f"{exc.timeout}s" if exc.timeout is not None else "configured limit"
        return f"Command timed out after {timeout_val}."
    if isinstance(exc, subprocess.CalledProcessError):
        return f"Command failed with exit code {exc.returncode}."

    cls_name = exc.__class__.__name__
    mod_name = exc.__class__.__module__ or ""

    if mod_name.startswith(("httpx", "httpcore")):
        if cls_name == "HTTPStatusError":
            resp = getattr(exc, "response", None)
            code = getattr(resp, "status_code", None)
            if code == 412:
                return "HTTP 412 anti-bot block"
            if isinstance(code, int):
                return f"HTTP {code}"
            return "HTTP status error"
        if cls_name == "InvalidURL":
            return "Invalid URL or proxy configuration"
        if cls_name == "ProxyError":
            return "Proxy connection error"
        if "Timeout" in cls_name:
            return f"Network timeout ({cls_name})"
        if "Connect" in cls_name or "Network" in cls_name or "Protocol" in cls_name:
            return f"Network error ({cls_name})"
        return f"HTTP client error ({cls_name})"

    raw = str(exc).strip()
    low = raw.lower()
    if "invalid port" in low or "invalid proxy" in low or (
        "proxy" in low and ("invalid" in low or "connect" in low or "407" in low)
    ):
        return "Invalid or unreachable proxy configuration"
    if "412" in low or "precondition failed" in low:
        return "HTTP 412 anti-bot block"
    if "-352" in low:
        return "Bilibili risk check (-352)"
    if "-101" in low:
        return "Account not logged in (-101)"
    if "timed out" in low or "timeout" in low:
        return "Network timeout"
    if "ssl" in low or "tls" in low:
        return "SSL/TLS error"
    if "dns" in low or "getaddrinfo" in low or "name or service not known" in low:
        return "DNS resolution error"
    return f"Request failed ({cls_name})"


def sanitize_status_error_text(raw: str) -> str:
    """Convert raw/legacy cached status or refresh error text into a bounded safe summary."""
    text = (raw or "").strip()
    if not text:
        return ""
    if text in _SAFE_STATUS_ERRORS or _SAFE_STRUCTURED_ERR_RE.fullmatch(text):
        return text
    low = text.lower()
    if "invalid port" in low or "invalid url" in low or "invalid proxy" in low:
        return "Invalid URL or proxy configuration"
    if "proxy" in low:
        return "Proxy connection error"
    if "412" in low or "precondition failed" in low:
        return "HTTP 412 anti-bot block"
    if "-352" in low:
        return "Bilibili risk check (-352)"
    if "-101" in low:
        return "Account not logged in (-101)"
    if "timed out" in low or "timeout" in low:
        return "Network timeout"
    if "ssl" in low or "tls" in low:
        return "SSL/TLS error"
    if "dns" in low or "getaddrinfo" in low:
        return "DNS resolution error"
    return "Request failed"


def sanitize_session_refresh(sr: dict[str, Any]) -> dict[str, Any]:
    """Sanitize `session_refresh` error/message fields for cache read/write and wire responses."""
    out = dict(sr)
    if out.get("error"):
        out["error"] = sanitize_status_error_text(str(out["error"]))
    if out.get("reason") == "refresh_api_error":
        raw_code = out.get("code")
        if isinstance(raw_code, int) and not isinstance(raw_code, bool):
            out["code"] = raw_code
            out["message"] = f"Cookie refresh failed (code={raw_code})."
        else:
            out.pop("code", None)
            out["message"] = "Cookie refresh failed."
    return out


def sanitize_subtitle_note(note: str) -> str:
    """Preserve only verified safe subtitle notes; collapse legacy warnings to a fixed summary."""
    text = (note or "").strip()
    if not text:
        return ""
    if text in _SAFE_SUBTITLE_NOTES:
        return text
    if text.startswith("Subtitle fetch warning:"):
        return "Subtitle fetch failed"
    if _SAFE_SUBTITLE_FAILED_RE.fullmatch(text):
        return text
    return "Subtitle fetch failed"


def classify_error(exc: BaseException | str) -> dict[str, Any]:
    """Convert any exception or error text into a compact structured error envelope."""
    if isinstance(exc, (subprocess.TimeoutExpired, subprocess.CalledProcessError)):
        msg = summarize_exception(exc)
    elif isinstance(exc, BaseException) and (exc.__class__.__module__ or "").startswith(
        ("httpx", "httpcore")
    ):
        msg = summarize_exception(exc)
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
    elif "429" in low or "rate limit" in low or "too many requests" in low or "请求过于频繁" in msg:
        code = "RATE_LIMITED"
        retryable = True
        hint = "Wait a few seconds before retrying or reduce batch concurrency."
    elif (
        "-404" in low
        or "not found" in low
        or _HTTP_404_RE.search(low) is not None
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
