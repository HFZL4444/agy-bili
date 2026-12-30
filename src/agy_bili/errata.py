"""High-signal comment & reply errata / pitfall / summary radar (pure stdlib, zero extra tokens when empty).

Classifies fetched Bilibili comments and nested replies into four actionable learning signals:
  - `errata`: factual corrections, typos, legal/version revisions ("讲错了", "勘误", "新法已修订")
  - `pitfall`: broken/outdated tutorial steps, runtime errors, warnings ("已失效", "踩坑", "避坑")
  - `summary`: TL;DR notes, timestamps, chapter outlines ("课代表", "省流", "时间轴")
  - `timestamp`: comments carrying explicit `MM:SS` anchors with substantive commentary
"""

from __future__ import annotations

import re
from typing import Any

_TIMESTAMP_RE = re.compile(r"(?<!\d)(\d{1,2}:\d{2}(?::\d{2})?)(?!\d)")

_ERRATA_KEYWORDS = (
    "勘误",
    "纠错",
    "纠正",
    "讲错了",
    "说错了",
    "写错了",
    "口误",
    "笔误",
    "更正",
    "有误",
    "新法已",
    "已修订",
    "已修改",
    "法条变了",
    "新版改",
    "修正一下",
    "errata",
    "correction",
    "typo",
)

_PITFALL_KEYWORDS = (
    "避坑",
    "踩坑",
    "坑点",
    "已失效",
    "失效了",
    "过时",
    "报错",
    "跑不通",
    "不行了",
    "别用",
    "不要用",
    "千万别",
    "注意一下",
    "版本问题",
    "兼容问题",
    "deprecated",
    "outdated",
    "broken",
)

_SUMMARY_KEYWORDS = (
    "课代表",
    "省流",
    "太长不看",
    "划重点",
    "时间轴",
    "空降",
    "指路",
    "笔记总结",
    "文字版",
    "tl;dr",
    "tldr",
    "summary",
)

_KIND_LABELS = {
    "errata": "勘误纠错",
    "pitfall": "失效避坑",
    "summary": "课代表总结",
    "timestamp": "时间轴锚点",
}

_KIND_WEIGHT = {
    "errata": 5.0,
    "pitfall": 4.2,
    "summary": 3.5,
    "timestamp": 2.0,
}


def classify_comment_signals(text: str) -> tuple[str | None, list[str], list[str]]:
    """Return `(primary_kind, matched_kinds, timestamps)` for a comment body."""
    cleaned = (text or "").strip()
    if len(cleaned) < 6:
        return None, [], []
    low = cleaned.lower()

    matched: list[str] = []
    if any(kw in low for kw in _ERRATA_KEYWORDS):
        matched.append("errata")
    if any(kw in low for kw in _PITFALL_KEYWORDS):
        matched.append("pitfall")
    if any(kw in low for kw in _SUMMARY_KEYWORDS):
        matched.append("summary")

    ts_hits = list(dict.fromkeys(_TIMESTAMP_RE.findall(cleaned)))[:4]
    if ts_hits and (len(cleaned) >= 16 or matched):
        if "timestamp" not in matched:
            matched.append("timestamp")

    if not matched:
        return None, [], []
    primary = max(matched, key=lambda k: _KIND_WEIGHT.get(k, 0.0))
    return primary, matched, ts_hits


def extract_comment_radar(
    pinned: list[dict[str, Any]] | None,
    comments: list[dict[str, Any]] | None,
    *,
    max_items: int = 6,
    max_excerpt_chars: int = 160,
) -> list[dict[str, Any]]:
    """Extract ranked high-signal errata/pitfall/summary cards from fetched comments + nested replies."""
    candidates: list[tuple[float, dict[str, Any]]] = []
    seen_keys: set[str] = set()

    def _inspect(item: dict[str, Any], *, is_pinned: bool = False, is_reply: bool = False) -> None:
        content = str(item.get("content") or "").strip()
        if not content:
            return
        dedupe_key = str(item.get("rpid") or "") or content[:48]
        if dedupe_key in seen_keys:
            return
        primary, kinds, ts_hits = classify_comment_signals(content)
        if not primary:
            return
        seen_keys.add(dedupe_key)

        likes = int(item.get("likes") or 0)
        score = _KIND_WEIGHT.get(primary, 1.0) + 0.8 * max(0, len(kinds) - 1)
        score += min(likes, 500) / 120.0
        if is_pinned:
            score += 4.0 if primary == "errata" else 2.5
        if is_reply:
            score -= 0.4
        if len(content) >= 60 and "summary" in kinds:
            score += 0.8

        compact = " ".join(content.splitlines()).strip()
        if len(compact) > max_excerpt_chars:
            compact = compact[: max_excerpt_chars - 1].rstrip() + "…"

        entry: dict[str, Any] = {
            "kind": primary,
            "label": _KIND_LABELS.get(primary, primary),
            "author": str(item.get("author") or ""),
            "likes": likes,
            "time": str(item.get("time") or ""),
            "excerpt": compact,
        }
        if len(kinds) > 1:
            entry["signals"] = kinds
        if ts_hits:
            entry["timestamps"] = ts_hits
        candidates.append((score, entry))

    for p in pinned or []:
        _inspect(p, is_pinned=True)
        for r in p.get("top_replies") or []:
            _inspect(r, is_reply=True)

    for c in comments or []:
        _inspect(c, is_pinned=False)
        for r in c.get("top_replies") or []:
            _inspect(r, is_reply=True)

    candidates.sort(key=lambda pair: pair[0], reverse=True)
    return [entry for _, entry in candidates[: max(1, int(max_items))]]


def render_errata_markdown(radar: list[dict[str, Any]]) -> list[str]:
    """Render a compact Markdown section for Obsidian/Notion notes when radar hits exist."""
    if not radar:
        return []
    lines = ["## ⚠️ 社区勘误与课代表避坑卡", ""]
    for item in radar:
        label = str(item.get("label") or item.get("kind") or "提示")
        author = str(item.get("author") or "用户")
        likes = int(item.get("likes") or 0)
        ts_list = item.get("timestamps") or []
        ts_note = f"（定位：{' / '.join(f'`{t}`' for t in ts_list)}）" if ts_list else ""
        lines.append(
            f"- **[{label}]** **{author}**（👍{likes}）{ts_note}：{item.get('excerpt', '')}"
        )
    lines.append("")
    return lines
