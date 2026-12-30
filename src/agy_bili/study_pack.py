"""Illustrated study pack rendering, Anki flashcard CSV export, and read-only favorites export."""

from __future__ import annotations

import csv
import datetime
import json
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

from agy_bili.url_utils import format_timestamp, parse_timestamp

if TYPE_CHECKING:
    from agy_bili.client import BiliClient

_TAG_SAFE_RE = re.compile(r"[^\w\u4e00-\u9fff-]+")


def _clean_tag(raw: str) -> str:
    cleaned = _TAG_SAFE_RE.sub("_", (raw or "").strip()).strip("_")
    return cleaned[:32] if cleaned else "bilibili"


def _jump_url(base_url: str, seconds: float) -> str:
    sec = max(0, int(round(seconds)))
    sep = "&" if "?" in base_url else "?"
    return f"{base_url}{sep}t={sec}"


def align_slides_with_transcript(
    slide_timestamps: list[float | str],
    cues: list[dict[str, Any]],
    *,
    max_excerpt_chars: int = 90,
) -> list[dict[str, Any]]:
    """Pair each deduplicated PPT slide timestamp with the spoken cues in `[t_i, t_{i+1})`."""
    if not slide_timestamps or not cues:
        return []

    secs: list[float] = []
    for item in slide_timestamps:
        try:
            secs.append(float(item) if isinstance(item, (int, float)) else parse_timestamp(str(item)))
        except Exception:
            continue
    if not secs:
        return []
    secs.sort()

    # Single-pass O(N + K) bucketing assuming cues are roughly chronological
    sorted_cues = sorted(cues, key=lambda c: float(c.get("start") or 0.0))
    aligned: list[dict[str, Any]] = []
    cue_idx = 0
    total_cues = len(sorted_cues)

    for idx, t_start in enumerate(secs):
        win_end = secs[idx + 1] if idx + 1 < len(secs) else float("inf")

        # Skip cues that already finished before this slide appeared (keep cues still being spoken at t_start)
        while cue_idx < total_cues:
            c_start_cur = float(sorted_cues[cue_idx].get("start") or 0.0)
            c_end_cur = float(sorted_cues[cue_idx].get("end") or c_start_cur)
            if c_end_cur > t_start or c_start_cur >= max(0.0, t_start - 1.0):
                break
            cue_idx += 1

        scan = cue_idx
        matched_texts: list[str] = []
        while scan < total_cues:
            c_start = float(sorted_cues[scan].get("start") or 0.0)
            if c_start >= win_end:
                break
            txt = str(sorted_cues[scan].get("text") or "").strip()
            if txt:
                matched_texts.append(txt)
            scan += 1
        cue_idx = scan

        joined = " ".join(matched_texts).strip()
        if max_excerpt_chars > 0 and len(joined) > max_excerpt_chars:
            joined = joined[: max_excerpt_chars - 1].rstrip() + "…"

        aligned.append(
            {
                "slide": idx + 1,
                "time": format_timestamp(t_start),
                "seconds": round(t_start, 1),
                "cue_count": len(matched_texts),
                "excerpt": joined,
            }
        )
    return aligned


def render_study_markdown_sections(
    *,
    bundle: dict[str, Any],
    slides_rel_path: str | None = None,
    slides_meta: dict[str, Any] | None = None,
    peaks: list[dict[str, Any]] | None = None,
) -> list[str]:
    """Build illustrated Markdown blocks for embedded PPT slides, audio-visual timeline, and danmaku peaks."""
    lines: list[str] = []
    base_url = str(bundle.get("url") or f"https://www.bilibili.com/video/{bundle.get('bvid', '')}/")

    if slides_rel_path:
        lines += ["## PPT / 板书关键画面（去重拼图）", ""]
        lines.append(f"![PPT板书去重拼图]({slides_rel_path})")
        ts_list = (slides_meta or {}).get("timestamps") or []
        if ts_list:
            chips = " · ".join(f"`{t}`" for t in ts_list)
            dims = ""
            if (slides_meta or {}).get("width") and (slides_meta or {}).get("height"):
                dims = f"（{slides_meta['width']}x{slides_meta['height']}，去重保留{len(ts_list)}帧）"
            lines += ["", f"- **拼图时间点**{dims}：{chips}"]

        cues = bundle.get("cues") or []
        aligned = align_slides_with_transcript(ts_list, cues, max_excerpt_chars=180)
        populated = [item for item in aligned if item.get("excerpt")]
        if populated:
            lines += ["", "### 听觉×视觉时间轴对照（PPT翻页 × 讲解原话）", ""]
            for item in populated:
                lines.append(
                    f"- **[Slide #{item['slide']} · `{item['time']}`]({_jump_url(base_url, item['seconds'])})**：{item['excerpt']}"
                )
        lines.append("")

    if peaks:
        lines += ["## 🔥 弹幕高能与高频考点时间戳", ""]
        for p in peaks:
            sec = float(p.get("seconds") or 0.0)
            ts = str(p.get("time") or format_timestamp(sec))
            dm_cnt = int(p.get("danmaku_count") or 0)
            rank = int(p.get("rank") or 0)
            samples = [str(s).strip() for s in (p.get("sample_danmaku") or [])[:3] if str(s).strip()]
            sample_txt = f" — 弹幕热词：{' / '.join(samples)}" if samples else ""
            lines.append(
                f"- 🔥 **#{rank}** [`{ts}`]({_jump_url(base_url, sec)})（{dm_cnt}条弹幕）{sample_txt}"
            )
        lines.append("")

    return lines


def extract_anki_cards_from_bundle(
    bundle: dict[str, Any],
    *,
    max_cards: int = 30,
    slides_rel_path: str | None = None,
) -> list[dict[str, str]]:
    """Generate clean, high-signal Anki flashcards from AI outlines, chapters, or subtitle cues."""
    bvid = str(bundle.get("bvid") or "")
    title = str(bundle.get("title") or bvid).strip()
    part = int(bundle.get("part") or 1)
    total_parts = int(bundle.get("total_parts") or 1)
    part_title = str(bundle.get("part_title") or "").strip()
    base_url = str(bundle.get("url") or f"https://www.bilibili.com/video/{bvid}/")
    uploader_tag = _clean_tag(str(bundle.get("uploader") or ""))
    tags = f"agy-bili {bvid} {uploader_tag}"
    prefix = f"[P{part} {part_title}] " if total_parts > 1 and part_title else f"[{title[:28]}] "
    slide_note = f"\n\n[参考PPT拼图：{slides_rel_path}]" if slides_rel_path else ""

    cards: list[dict[str, str]] = []
    seen_fronts: set[str] = set()

    def _add_card(front: str, back: str) -> None:
        f = front.strip()
        b = back.strip()
        if not f or not b or f in seen_fronts or len(cards) >= max_cards:
            return
        seen_fronts.add(f)
        cards.append({"front": f, "back": b, "tags": tags})

    # Priority 1: Official Bilibili AI summary outline (highest semantic density)
    ai_sum = bundle.get("ai_summary") or {}
    if isinstance(ai_sum, dict) and ai_sum.get("outline"):
        for sec in ai_sum.get("outline") or []:
            sec_title = str(sec.get("title") or "").strip()
            sec_time = str(sec.get("time") or "00:00")
            pts = sec.get("points") or []
            if sec_title and pts:
                body_lines = []
                for pt in pts:
                    pt_t = str(pt.get("time") or sec_time)
                    pt_c = str(pt.get("content") or "").strip()
                    if pt_c:
                        body_lines.append(f"[{pt_t}] {pt_c}")
                if body_lines:
                    try:
                        sec_s = parse_timestamp(sec_time)
                    except Exception:
                        sec_s = 0.0
                    _add_card(
                        f"{prefix}{sec_title}的核心要点是什么？",
                        "\n".join(body_lines) + f"\n原片定位：{_jump_url(base_url, sec_s)}" + slide_note,
                    )

    # Priority 2: Video chapters paired with subtitle excerpts
    cues = bundle.get("cues") or []
    chapters = bundle.get("chapters") or []
    if len(cards) < max_cards and chapters:
        for ch in chapters:
            ch_title = str(ch.get("title") or "").strip()
            ch_from = float(ch.get("from") or 0.0)
            ch_to = float(ch.get("to") or (ch_from + 180.0))
            if not ch_title:
                continue
            excerpt_parts = [
                str(c.get("text") or "").strip()
                for c in cues
                if ch_from <= float(c.get("start") or 0.0) <= ch_to
            ]
            excerpt = " ".join(p for p in excerpt_parts if p)[:320]
            if not excerpt:
                excerpt = f"跳转查看章节讲解：{_jump_url(base_url, ch_from)}"
            else:
                excerpt = f"{excerpt}\n原片定位：{_jump_url(base_url, ch_from)}"
            _add_card(f"{prefix}章节「{ch_title}」讲了什么核心内容？", excerpt + slide_note)

    # Priority 3: Fallback chunked subtitle cards when neither AI outline nor chapters exist
    if not cards and cues:
        chunk_size = max(1, len(cues) // min(max_cards, 12))
        for i in range(0, len(cues), chunk_size):
            chunk = cues[i : i + chunk_size]
            if not chunk:
                continue
            start_s = float(chunk[0].get("start") or 0.0)
            ts = format_timestamp(start_s)
            text = " ".join(str(c.get("text") or "").strip() for c in chunk)[:360]
            if text:
                _add_card(
                    f"{prefix}[{ts}] 片段的核心内容是什么？",
                    f"{text}\n原片定位：{_jump_url(base_url, start_s)}" + slide_note,
                )

    return cards


def write_anki_csv(cards: list[dict[str, str]], output_path: Path) -> dict[str, Any]:
    """Write Anki-importable UTF-8-SIG CSV (`Front,Back,Tags`)."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(["Front", "Back", "Tags"])
        for card in cards:
            writer.writerow([card["front"], card["back"], card["tags"]])
    return {
        "path": str(output_path),
        "card_count": len(cards),
        "bytes": output_path.stat().st_size,
    }


async def export_favorites_to_format(
    bili_client: BiliClient,
    target: str | int,
    *,
    fmt: str = "md",
    output_path: Path | None = None,
    max_items: int = 200,
) -> dict[str, Any]:
    """Read-only export of a Bilibili Favorites folder to Obsidian Markdown, CSV, or JSON."""
    norm_fmt = (fmt or "md").strip().lower()
    if norm_fmt not in ("md", "csv", "json"):
        raise ValueError(f"Unsupported favorites export format: {fmt!r}. Use 'md', 'csv', or 'json'.")

    cap = max(1, min(int(max_items), 500))
    all_videos: list[dict[str, Any]] = []
    seen_bvids: set[str] = set()
    folder_title = ""
    media_id = 0
    total_count = 0

    page = 1
    while len(all_videos) < cap:
        batch_limit = min(20, cap - len(all_videos))
        res = await bili_client.list_videos(source="fav", target=target, limit=batch_limit, page=page)
        folder_title = str(res.get("folder_title") or folder_title or f"fav_{target}")
        media_id = int(res.get("media_id") or media_id or 0)
        total_count = int(res.get("total_count") or total_count or 0)
        vids = res.get("videos") or []
        if not vids:
            break
        added_this_page = 0
        for v in vids:
            bv = str(v.get("bvid") or "")
            key = bv or str(v.get("title") or "")
            if key and key in seen_bvids:
                continue
            if key:
                seen_bvids.add(key)
            all_videos.append(v)
            added_this_page += 1
            if len(all_videos) >= cap:
                break
        if len(vids) < 20 or added_this_page == 0 or (total_count and len(all_videos) >= total_count):
            break
        page += 1

    safe_name = _clean_tag(folder_title)
    ext = norm_fmt
    dest = output_path or (bili_client.data_dir / "notes" / f"fav_{media_id or safe_name}.{ext}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    exported_at = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")

    if norm_fmt == "json":
        payload = {
            "media_id": media_id,
            "folder_title": folder_title,
            "exported_at": exported_at,
            "total_count": total_count or len(all_videos),
            "exported_count": len(all_videos),
            "videos": all_videos,
        }
        content = json.dumps(payload, ensure_ascii=False, indent=2)
        dest.write_text(content, encoding="utf-8")
    elif norm_fmt == "csv":
        with dest.open("w", encoding="utf-8-sig", newline="") as fh:
            writer = csv.writer(fh)
            writer.writerow(["Index", "BVID", "Title", "Uploader", "Duration", "Views", "FavTime", "URL"])
            for idx, v in enumerate(all_videos, start=1):
                writer.writerow([
                    idx,
                    v.get("bvid", ""),
                    v.get("title", ""),
                    v.get("uploader", ""),
                    v.get("duration", ""),
                    v.get("views", 0),
                    v.get("fav_time", ""),
                    v.get("url", ""),
                ])
        content = dest.read_text(encoding="utf-8-sig")
    else:
        esc_title = folder_title.replace('"', "'")
        lines = [
            "---",
            f'title: "{esc_title}"',
            f"media_id: {media_id}",
            f"exported_at: {exported_at}",
            f"total_count: {total_count or len(all_videos)}",
            f"exported_count: {len(all_videos)}",
            "---",
            "",
            f"# B站收藏夹：{folder_title}",
            "",
            f"- **收藏夹ID**：`{media_id}` · **导出数量**：{len(all_videos)}/{total_count or len(all_videos)} · **导出时间**：{exported_at}",
            "",
            "| 序号 | 标题 | UP主 | 时长 | 收藏时间 | 链接 |",
            "| :--- | :--- | :--- | :--- | :--- | :--- |",
        ]
        for idx, v in enumerate(all_videos, start=1):
            t_esc = str(v.get("title") or "").replace("|", "\\|")
            u_esc = str(v.get("uploader") or "").replace("|", "\\|")
            url = str(v.get("url") or "")
            bv = str(v.get("bvid") or "观看")
            lines.append(
                f"| {idx:02d} | {t_esc} | {u_esc} | {v.get('duration', '')} | {v.get('fav_time', '')} | [{bv}]({url}) |"
            )
        lines.append("")
        content = "\n".join(lines)
        dest.write_text(content, encoding="utf-8")

    return {
        "media_id": media_id,
        "folder_title": folder_title,
        "format": norm_fmt,
        "total_count": total_count or len(all_videos),
        "exported_count": len(all_videos),
        "path": str(dest),
        "bytes": dest.stat().st_size,
        "preview": content[:2400],
    }
