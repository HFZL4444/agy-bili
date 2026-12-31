"""Multi-part video (`?p=1..N`), collection (`ugc_season`), and series (`series_id`) engine.

Supports read-only outline extraction, rate-limited concurrent cross-part transcript search
(`asyncio.Semaphore(4)`), and batch Obsidian Markdown note export with `[[wikilinks]]`.
"""

from __future__ import annotations

import asyncio
import datetime
import json
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

from agy_bili.errors import summarize_exception
from agy_bili.url_utils import (
    SeriesTarget,
    format_timestamp,
    parse_series_target_sync,
    resolve_any_target,
)

if TYPE_CHECKING:
    from agy_bili.client import BiliClient

_INVALID_FS_CHARS = re.compile(r'[\\/:*?"<>|\r\n\t]+')
_MAX_SCAN_LIMIT = 30


def sanitize_filename(name: str, max_len: int = 56) -> str:
    """Create a cross-platform safe filename stem."""
    cleaned = _INVALID_FS_CHARS.sub("_", (name or "").strip()).strip(" ._")
    if not cleaned:
        cleaned = "untitled"
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip(" ._")
    return cleaned or "untitled"


def extract_season_from_view(view_data: dict[str, Any]) -> dict[str, Any] | None:
    """Extract collection metadata and episode list from `/x/web-interface/view` `data.ugc_season`."""
    season = view_data.get("ugc_season")
    if not isinstance(season, dict) or not season.get("id"):
        return None

    episodes: list[dict[str, Any]] = []
    idx = 0
    for sec in season.get("sections") or []:
        sec_title = str(sec.get("title") or "").strip()
        for ep in sec.get("episodes") or []:
            idx += 1
            bvid = str(ep.get("bvid") or "")
            arc = ep.get("arc") or {}
            page_info = ep.get("page") or {}
            dur = int(page_info.get("duration") or arc.get("duration") or 0)
            episodes.append(
                {
                    "index": idx,
                    "bvid": bvid,
                    "aid": int(ep.get("aid") or arc.get("aid") or 0),
                    "cid": int(ep.get("cid") or page_info.get("cid") or 0),
                    "page": int(page_info.get("page") or 1),
                    "title": str(ep.get("title") or arc.get("title") or f"EP {idx}"),
                    "section": sec_title,
                    "duration_sec": dur,
                    "duration": format_timestamp(dur),
                    "url": f"https://www.bilibili.com/video/{bvid}/" if bvid else "",
                }
            )

    if not episodes:
        return None

    total_dur = sum(int(e["duration_sec"]) for e in episodes)
    return {
        "kind": "season",
        "season_id": int(season["id"]),
        "mid": int(season.get("mid") or (view_data.get("owner") or {}).get("mid") or 0),
        "title": str(season.get("title") or ""),
        "intro": str(season.get("intro") or "").strip(),
        "total_items": len(episodes),
        "total_duration_sec": total_dur,
        "total_duration": format_timestamp(total_dur),
        "items": episodes,
    }


def _match_cues_for_query(
    cues: list[dict[str, Any]],
    query: str,
    *,
    context_cues: int = 1,
    max_matches: int = 3,
) -> tuple[int, list[dict[str, Any]]]:
    """Find matching subtitle cues with surrounding context (compact, low-token output)."""
    q = query.strip()
    if not q or not cues:
        return 0, []

    q_low = q.lower()
    terms = [t for t in q_low.split() if t]
    hit_indices: list[int] = []
    for i, c in enumerate(cues):
        txt_low = str(c.get("text") or "").lower()
        if q_low in txt_low or (len(terms) > 1 and all(t in txt_low for t in terms)):
            hit_indices.append(i)

    if not hit_indices:
        return 0, []

    hits: list[dict[str, Any]] = []
    last_end = -1
    for idx in hit_indices:
        if idx <= last_end:
            continue
        lo = max(0, idx - context_cues)
        hi = min(len(cues), idx + context_cues + 1)
        last_end = hi - 1
        snippet = " ".join(str(cues[j].get("text") or "").strip() for j in range(lo, hi)).strip()
        start_sec = float(cues[idx].get("start") or 0.0)
        hits.append(
            {
                "time": format_timestamp(start_sec),
                "time_sec": round(start_sec, 1),
                "snippet": snippet,
            }
        )
        if len(hits) >= max_matches:
            break

    return len(hit_indices), hits


async def _resolve_series_target(
    bili_client: BiliClient,
    url_or_id: str,
) -> SeriesTarget:
    direct = parse_series_target_sync(url_or_id)
    if direct is not None:
        return direct

    resolved = await resolve_any_target(url_or_id)
    if resolved.series is not None:
        return resolved.series
    if resolved.video is not None:
        return SeriesTarget(
            kind="multipart",
            bvid=resolved.video.bvid,
            aid=resolved.video.aid,
            page=resolved.video.page,
            resolved_url=resolved.resolved_url,
        )
    raise ValueError(f"URL is not a multi-part video, collection, or series: {url_or_id!r}")


async def fetch_series_outline(
    bili_client: BiliClient,
    url_or_id: str,
    *,
    prefer_season: bool = True,
) -> dict[str, Any]:
    """Fetch complete directory of a multi-part video, UP collection (`season`), or series."""
    st = await _resolve_series_target(bili_client, url_or_id)
    state, _ = await bili_client.auth.ensure_fresh_session()
    async with await bili_client._build_authed_client(state, timeout=20.0) as client:

        if st.kind == "season" and st.mid and st.season_id:
            items: list[dict[str, Any]] = []
            meta: dict[str, Any] = {}
            for page_num in range(1, 5):
                resp = await client.get(
                    "https://api.bilibili.com/x/polymer/web-space/seasons_archives_list",
                    params={
                        "mid": st.mid,
                        "season_id": st.season_id,
                        "sort_reverse": "false",
                        "page_num": page_num,
                        "page_size": 30,
                    },
                )
                resp.raise_for_status()
                payload = resp.json()
                if payload.get("code") != 0:
                    raise RuntimeError(
                        f"Bilibili season API error (code={payload.get('code')}): {payload.get('message')}"
                    )
                data = payload.get("data") or {}
                if page_num == 1:
                    meta = data.get("meta") or {}
                archives = data.get("archives") or []
                if not archives:
                    break
                for arc in archives:
                    bvid = str(arc.get("bvid") or "")
                    dur = int(arc.get("duration") or 0)
                    items.append(
                        {
                            "index": len(items) + 1,
                            "bvid": bvid,
                            "aid": int(arc.get("aid") or 0),
                            "page": 1,
                            "title": str(arc.get("title") or ""),
                            "duration_sec": dur,
                            "duration": format_timestamp(dur),
                            "url": f"https://www.bilibili.com/video/{bvid}/" if bvid else "",
                        }
                    )
                total_reported = int((data.get("page") or {}).get("total") or len(items))
                if len(items) >= total_reported or len(items) >= 100:
                    break

            total_dur = sum(int(e["duration_sec"]) for e in items)
            return {
                "kind": "season",
                "series_id": f"season_{st.season_id}",
                "mid": st.mid,
                "season_id": st.season_id,
                "title": str(meta.get("name") or f"Collection {st.season_id}"),
                "intro": str(meta.get("description") or "").strip(),
                "total_items": len(items),
                "total_duration_sec": total_dur,
                "total_duration": format_timestamp(total_dur),
                "items": items,
            }

        if st.kind == "series" and st.mid and st.series_id:
            items = []
            for page_num in range(1, 5):
                resp = await client.get(
                    "https://api.bilibili.com/x/series/archives",
                    params={
                        "mid": st.mid,
                        "series_id": st.series_id,
                        "only_normal": "true",
                        "sort": "asc",
                        "pn": page_num,
                        "ps": 30,
                    },
                )
                resp.raise_for_status()
                payload = resp.json()
                if payload.get("code") != 0:
                    raise RuntimeError(
                        f"Bilibili series API error (code={payload.get('code')}): {payload.get('message')}"
                    )
                data = payload.get("data") or {}
                archives = data.get("archives") or []
                if not archives:
                    break
                for arc in archives:
                    bvid = str(arc.get("bvid") or "")
                    dur = int(arc.get("duration") or 0)
                    items.append(
                        {
                            "index": len(items) + 1,
                            "bvid": bvid,
                            "aid": int(arc.get("aid") or 0),
                            "page": 1,
                            "title": str(arc.get("title") or ""),
                            "duration_sec": dur,
                            "duration": format_timestamp(dur),
                            "url": f"https://www.bilibili.com/video/{bvid}/" if bvid else "",
                        }
                    )
                total_reported = int((data.get("page") or {}).get("total") or len(items))
                if len(items) >= total_reported or len(items) >= 100:
                    break

            total_dur = sum(int(e["duration_sec"]) for e in items)
            return {
                "kind": "series",
                "series_id": f"series_{st.series_id}",
                "mid": st.mid,
                "title": f"Series {st.series_id}",
                "intro": "",
                "total_items": len(items),
                "total_duration_sec": total_dur,
                "total_duration": format_timestamp(total_dur),
                "items": items,
            }

        # Multi-part video or video belonging to a collection (`ugc_season`)
        view_params: dict[str, Any] = {}
        if st.bvid:
            view_params["bvid"] = st.bvid
        elif st.aid:
            view_params["aid"] = st.aid
        resp = await client.get("https://api.bilibili.com/x/web-interface/view", params=view_params)
        resp.raise_for_status()
        payload = resp.json()
        if payload.get("code") != 0 or not payload.get("data"):
            raise RuntimeError(
                f"Bilibili view API error (code={payload.get('code')}): {payload.get('message')}"
            )
        v = payload["data"]
        bvid = str(v["bvid"])
        owner = v.get("owner") or {}
        pages = v.get("pages") or []
        season_info = extract_season_from_view(v)

        # If single-part video belongs to a multi-episode collection, expand the collection
        if len(pages) <= 1 and season_info and prefer_season and season_info["total_items"] > 1:
            season_info["series_id"] = f"season_{season_info['season_id']}"
            season_info["uploader"] = str(owner.get("name") or "")
            season_info["source_bvid"] = bvid
            return season_info

        mp_items: list[dict[str, Any]] = []
        for idx, p in enumerate(pages, start=1):
            pnum = int(p.get("page") or idx)
            dur = int(p.get("duration") or 0)
            mp_items.append(
                {
                    "index": idx,
                    "bvid": bvid,
                    "aid": int(v["aid"]),
                    "cid": int(p.get("cid") or 0),
                    "page": pnum,
                    "title": str(p.get("part") or f"P{pnum}"),
                    "duration_sec": dur,
                    "duration": format_timestamp(dur),
                    "url": f"https://www.bilibili.com/video/{bvid}/?p={pnum}",
                }
            )
        total_dur = sum(int(e["duration_sec"]) for e in mp_items)
        out: dict[str, Any] = {
            "kind": "multipart",
            "series_id": bvid,
            "bvid": bvid,
            "title": str(v.get("title") or ""),
            "uploader": str(owner.get("name") or ""),
            "uploader_mid": int(owner.get("mid") or 0),
            "total_items": len(mp_items),
            "total_duration_sec": total_dur,
            "total_duration": format_timestamp(total_dur),
            "items": mp_items,
        }
        if season_info:
            out["ugc_season"] = {
                "season_id": season_info["season_id"],
                "title": season_info["title"],
                "total_items": season_info["total_items"],
            }
        return out


async def search_series_transcripts(
    bili_client: BiliClient,
    url_or_id: str,
    query: str,
    *,
    start_index: int = 1,
    max_items: int = 25,
    concurrency: int = 4,
    context_cues: int = 1,
    max_matches_per_item: int = 3,
    prefer_season: bool = True,
) -> dict[str, Any]:
    """Search subtitle transcripts across a multi-part video or collection with rate-limited concurrency."""
    q = query.strip()
    if not q:
        raise ValueError("search_series_transcripts requires a non-empty `query`.")

    outline = await fetch_series_outline(bili_client, url_or_id, prefer_season=prefer_season)
    all_items: list[dict[str, Any]] = outline["items"]
    start = max(1, int(start_index))
    limit = max(1, min(int(max_items), _MAX_SCAN_LIMIT))
    window = all_items[start - 1 : start - 1 + limit]

    sem = asyncio.Semaphore(max(1, min(int(concurrency), 4)))

    async def _scan_one(item: dict[str, Any]) -> dict[str, Any]:
        async with sem:
            try:
                bundle = await bili_client.fetch_video_bundle(
                    item["bvid"],
                    page=int(item.get("page") or 1),
                )
                cues = bundle.get("cues") or []
                total_hits, hits = _match_cues_for_query(
                    cues,
                    q,
                    context_cues=context_cues,
                    max_matches=max_matches_per_item,
                )
                return {
                    "index": item["index"],
                    "bvid": item["bvid"],
                    "page": item["page"],
                    "title": item["title"],
                    "url": item["url"],
                    "has_subtitles": bool(cues),
                    "match_count": total_hits,
                    "hits": hits,
                    "error": None,
                }
            except Exception as exc:
                return {
                    "index": item["index"],
                    "bvid": item["bvid"],
                    "page": item["page"],
                    "title": item["title"],
                    "url": item["url"],
                    "has_subtitles": False,
                    "match_count": 0,
                    "hits": [],
                    "error": summarize_exception(exc),
                }

    scanned = await asyncio.gather(*(_scan_one(it) for it in window))
    matched = [r for r in scanned if r["match_count"] > 0]
    matched.sort(key=lambda r: (-r["match_count"], r["index"]))
    no_sub_indices = [r["index"] for r in scanned if not r["has_subtitles"] and not r["error"]]
    errors = [{"index": r["index"], "error": r["error"]} for r in scanned if r["error"]]

    next_start = start + len(window)
    has_more = next_start <= len(all_items)

    return {
        "kind": outline["kind"],
        "title": outline["title"],
        "query": q,
        "total_items": len(all_items),
        "scanned_range": f"{start}-{start + len(window) - 1}" if window else "0-0",
        "scanned_count": len(window),
        "next_start_index": next_start if has_more else None,
        "matched_items": len(matched),
        "results": [
            {
                "index": r["index"],
                "bvid": r["bvid"],
                "page": r["page"],
                "title": r["title"],
                "url": r["url"],
                "match_count": r["match_count"],
                "hits": r["hits"],
            }
            for r in matched
        ],
        "no_subtitle_indices": no_sub_indices,
        "errors": errors,
    }


async def export_series_notes(
    bili_client: BiliClient,
    url_or_id: str,
    *,
    output_dir: Path | None = None,
    start_index: int = 1,
    max_items: int = 25,
    include_comments: bool = False,
    concurrency: int = 4,
    prefer_season: bool = True,
    incremental: bool = True,
    with_slides: bool = False,
    with_peaks: bool = False,
    anki_csv: bool = False,
) -> dict[str, Any]:
    """Batch-export a multi-part video or collection into Obsidian-linked Markdown notes with incremental manifest sync."""
    outline = await fetch_series_outline(bili_client, url_or_id, prefer_season=prefer_season)
    all_items: list[dict[str, Any]] = outline["items"]
    start = max(1, int(start_index))
    limit = max(1, min(int(max_items), _MAX_SCAN_LIMIT))
    window = all_items[start - 1 : start - 1 + limit]

    dest_dir = output_dir or (
        bili_client.data_dir / "notes" / f"{sanitize_filename(outline['series_id'])}_series"
    )
    dest_dir.mkdir(parents=True, exist_ok=True)

    manifest_path = dest_dir / "manifest.json"
    manifest: dict[str, Any] = {
        "schema": 1,
        "series_id": outline["series_id"],
        "kind": outline["kind"],
        "title": outline.get("title") or outline["series_id"],
        "parts": {},
    }
    if manifest_path.is_file():
        try:
            loaded = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict) and isinstance(loaded.get("parts"), dict):
                manifest = loaded
        except Exception:
            pass

    if anki_csv:
        from agy_bili.study_pack import extract_anki_cards_from_bundle, write_anki_csv
    else:
        extract_anki_cards_from_bundle = None  # type: ignore[assignment]
        write_anki_csv = None  # type: ignore[assignment]

    existing_parts: dict[str, dict[str, Any]] = manifest.setdefault("parts", {})
    sem = asyncio.Semaphore(max(1, min(int(concurrency), 4)))
    all_anki_cards: list[dict[str, str]] = []
    synced_now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")

    async def _export_one(item: dict[str, Any]) -> dict[str, Any]:
        async with sem:
            idx = int(item["index"])
            bvid = str(item["bvid"])
            page_num = int(item.get("page") or 1)
            part_key = f"{bvid}_p{page_num}"
            stem = f"{idx:02d}_{sanitize_filename(item['title'])}"
            md_path = dest_dir / f"{stem}.md"

            prev = existing_parts.get(part_key)
            prev_file = Path(prev["file"]) if prev and prev.get("file") else md_path
            prev_cid = prev.get("cid") if prev else None
            curr_cid = item.get("cid")
            can_skip = (
                incremental
                and prev is not None
                and prev_file.is_file()
                and (not curr_cid or not prev_cid or int(prev_cid) == int(curr_cid))
                and (not with_slides or bool(prev.get("has_slides")))
                and (not with_peaks or bool(prev.get("has_peaks")))
            )
            if can_skip:
                if anki_csv:
                    try:
                        bundle = await bili_client.fetch_video_bundle(bvid, page=page_num)
                        cards = extract_anki_cards_from_bundle(
                            bundle, slides_rel_path=prev.get("slides_rel")
                        )
                        all_anki_cards.extend(cards)
                    except Exception:
                        pass
                return {
                    "index": idx,
                    "part_key": part_key,
                    "stem": prev_file.stem,
                    "file": str(prev_file),
                    "title": item["title"],
                    "duration": item["duration"],
                    "url": item["url"],
                    "skipped": True,
                    "cid": curr_cid or prev_cid,
                    "has_slides": bool(prev.get("has_slides")),
                    "has_peaks": bool(prev.get("has_peaks")),
                    "slides_rel": prev.get("slides_rel"),
                }

            info = await bili_client.export_markdown_note_info(
                bvid,
                page=page_num,
                include_comments=include_comments,
                with_slides=with_slides,
                with_peaks=with_peaks,
                anki_csv=False,
                output_dir=dest_dir,
                asset_prefix=stem,
            )
            md_path.write_text(str(info["markdown"]), encoding="utf-8")
            if anki_csv and isinstance(info.get("_bundle"), dict):
                all_anki_cards.extend(
                    extract_anki_cards_from_bundle(
                        info["_bundle"], slides_rel_path=info.get("slides_rel")
                    )
                )
            return {
                "index": idx,
                "part_key": part_key,
                "stem": stem,
                "file": str(md_path),
                "title": item["title"],
                "duration": item["duration"],
                "url": item["url"],
                "skipped": False,
                "cid": curr_cid or (info.get("_bundle") or {}).get("cid"),
                "has_slides": bool(info.get("slides_rel")),
                "has_peaks": bool(info.get("peaks_count")),
                "slides_rel": info.get("slides_rel"),
            }

    processed = await asyncio.gather(*(_export_one(it) for it in window))
    processed.sort(key=lambda x: x["index"])

    exported_now = 0
    skipped_existing = 0
    for rec in processed:
        if rec["skipped"]:
            skipped_existing += 1
        else:
            exported_now += 1
            existing_parts[rec["part_key"]] = {
                "index": rec["index"],
                "cid": rec.get("cid"),
                "stem": rec["stem"],
                "file": rec["file"],
                "title": rec["title"],
                "duration": rec["duration"],
                "url": rec["url"],
                "has_slides": rec["has_slides"],
                "has_peaks": rec["has_peaks"],
                "slides_rel": rec.get("slides_rel"),
                "updated_at": synced_now,
            }

    manifest["title"] = outline.get("title") or outline["series_id"]
    manifest["total_items"] = outline["total_items"]
    manifest["synced_at"] = synced_now
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    # Render 00_课程总目录.md combining all previously synced + newly exported parts
    combined_records = sorted(existing_parts.values(), key=lambda x: int(x.get("index") or 0))
    if not combined_records:
        combined_records = processed

    anki_info: dict[str, Any] | None = None
    if anki_csv:
        anki_info = write_anki_csv(all_anki_cards, dest_dir / "00_Anki复习闪卡.csv")

    safe_title = str(outline.get("title") or outline["series_id"]).replace('"', "'")
    index_lines = [
        "---",
        f'title: "{safe_title}"',
        f"kind: {outline['kind']}",
        f"total_items: {outline['total_items']}",
        f"synced_items: {len(combined_records)}",
        f"total_duration: {outline['total_duration']}",
        f"synced_at: {synced_now}",
        "---",
        "",
        f"# {outline.get('title') or outline['series_id']}",
        "",
        f"- **总集数**：{outline['total_items']}集（已同步{len(combined_records)}集 · 本次新增{exported_now}集 · 增量跳过{skipped_existing}集）",
        f"- **总时长**：{outline['total_duration']}",
    ]
    if anki_info:
        index_lines.append(
            f"- **Anki复习闪卡**：`00_Anki复习闪卡.csv`（共{anki_info['card_count']}张卡片）"
        )
    index_lines += [
        "",
        "## 课程目录（Obsidian双链）",
        "",
        "| 序号 | 笔记链接 | 时长 | 原视频 |",
        "| :--- | :--- | :--- | :--- |",
    ]
    for rec in combined_records:
        idx_num = int(rec.get("index") or 0)
        slide_badge = " 🖼️" if rec.get("has_slides") else ""
        index_lines.append(
            f"| {idx_num:02d} | [[{rec['stem']}]]{slide_badge} | {rec['duration']} | [B站]({rec['url']}) |"
        )
    index_lines.append("")

    index_path = dest_dir / "00_课程总目录.md"
    index_path.write_text("\n".join(index_lines), encoding="utf-8")

    result: dict[str, Any] = {
        "kind": outline["kind"],
        "title": outline.get("title") or "",
        "output_dir": str(dest_dir),
        "index_file": str(index_path),
        "manifest_file": str(manifest_path),
        "total_items": outline["total_items"],
        "exported_count": exported_now,
        "skipped_existing": skipped_existing,
        "synced_total": len(combined_records),
        "incremental": incremental,
        "files": [Path(rec["file"]).name for rec in processed],
    }
    if anki_info:
        result["anki_csv_path"] = anki_info["path"]
        result["anki_card_count"] = anki_info["card_count"]
    return result
