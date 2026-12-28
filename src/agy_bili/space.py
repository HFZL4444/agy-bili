"""Read-only Bilibili UP space radar (`space.bilibili.com/<mid>`) and Bangumi (`ep`/`ss`) reader."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from agy_bili.opus import parse_opus_item
from agy_bili.url_utils import format_timestamp, parse_mid

if TYPE_CHECKING:
    from agy_bili.client import BiliClient


async def fetch_space_radar(
    bili_client: BiliClient,
    mid_or_url: str | int,
    *,
    video_limit: int = 10,
    dynamic_limit: int = 5,
) -> dict[str, Any]:
    """Read-only overview of an UP uploader: profile, recent uploads, collections, and latest dynamics."""
    mid = parse_mid(mid_or_url)
    v_lim = max(1, min(int(video_limit), 20))
    d_lim = max(0, min(int(dynamic_limit), 10))
    state, _ = await bili_client.auth.ensure_fresh_session()

    profile: dict[str, Any] = {"mid": mid, "name": "", "sign": "", "level": 0}
    collections: list[dict[str, Any]] = []
    dynamics: list[dict[str, Any]] = []

    async with await bili_client._build_authed_client(state, timeout=20.0) as client:
        # 1. Profile info (WBI-signed)
        try:
            acc = await bili_client._wbi_get(
                client,
                "https://api.bilibili.com/x/space/wbi/acc/info",
                {"mid": mid},
            )
            if acc.get("code") == 0 and isinstance(acc.get("data"), dict):
                d = acc["data"]
                profile = {
                    "mid": mid,
                    "name": str(d.get("name") or ""),
                    "sign": str(d.get("sign") or "")[:240],
                    "level": int(d.get("level") or 0),
                    "official": str((d.get("official") or {}).get("title") or ""),
                }
        except Exception:
            pass

        # 2. Collections / series list (fail-safe)
        try:
            sc_resp = await client.get(
                "https://api.bilibili.com/x/polymer/web-space/seasons_series_list",
                params={"mid": mid, "page_num": 1, "page_size": 10},
            )
            if sc_resp.status_code == 200:
                sc_data = (sc_resp.json().get("data") or {}).get("items_lists") or {}
                for s in sc_data.get("seasons_list") or []:
                    meta = s.get("meta") or {}
                    sid = int(meta.get("season_id") or 0)
                    if sid:
                        collections.append(
                            {
                                "kind": "season",
                                "id": sid,
                                "title": str(meta.get("name") or ""),
                                "total": int(meta.get("total") or 0),
                                "url": f"https://space.bilibili.com/{mid}/lists/{sid}?type=season",
                            }
                        )
                for sr in sc_data.get("series_list") or []:
                    meta = sr.get("meta") or {}
                    sid = int(meta.get("series_id") or 0)
                    if sid:
                        collections.append(
                            {
                                "kind": "series",
                                "id": sid,
                                "title": str(meta.get("name") or ""),
                                "total": int(meta.get("total") or 0),
                                "url": f"https://space.bilibili.com/{mid}/lists/{sid}?type=series",
                            }
                        )
        except Exception:
            pass

        # 3. Recent dynamics summary (fail-safe, compact to protect token budget)
        if d_lim > 0:
            try:
                dyn_res = await bili_client._wbi_get(
                    client,
                    "https://api.bilibili.com/x/polymer/web-dynamic/v1/feed/space",
                    {"host_mid": mid},
                )
                for raw_item in ((dyn_res.get("data") or {}).get("items") or [])[:d_lim]:
                    parsed = parse_opus_item(raw_item, max_chars=240)
                    dynamics.append(
                        {
                            "post_id": parsed["post_id"],
                            "pubdate": parsed["pubdate"],
                            "title": parsed["title"],
                            "content": parsed["content"],
                            "url": parsed["url"],
                        }
                    )
            except Exception:
                pass

    # 4. Recent videos via existing WBI uploader feed
    recent_videos: list[dict[str, Any]] = []
    total_videos = 0
    try:
        arc = await bili_client.list_videos(source="user", target=mid, sort="latest", limit=v_lim)
        recent_videos = arc.get("videos") or []
        total_videos = int(arc.get("total_count") or len(recent_videos))
        if not profile["name"] and recent_videos:
            profile["name"] = str(recent_videos[0].get("uploader") or "")
    except Exception:
        pass

    return {
        "content_type": "space",
        "untrusted_content": True,
        "mid": mid,
        "url": f"https://space.bilibili.com/{mid}",
        "profile": profile,
        "total_videos": total_videos,
        "recent_videos": recent_videos,
        "collections": collections[:12],
        "recent_dynamics": dynamics,
    }


async def fetch_bangumi_readonly(
    bili_client: BiliClient,
    kind: str,
    target_id: int,
    *,
    include_comments: bool = True,
    comment_limit: int = 8,
) -> dict[str, Any]:
    """Read-only metadata, episode outline, and public comment radar for Bilibili Bangumi (`ep`/`ss`).

    Never bypasses VIP/paid paywalls or DRM; gracefully degrades to public synopsis & audience reviews.
    """
    state, _ = await bili_client.auth.ensure_fresh_session()
    params = {"ep_id": target_id} if kind == "ep" else {"season_id": target_id}

    async with await bili_client._build_authed_client(state, timeout=20.0) as client:
        resp = await client.get("https://api.bilibili.com/pgc/view/web/season", params=params)
        resp.raise_for_status()
        payload = resp.json()

    if payload.get("code") != 0 or not isinstance(payload.get("result"), dict):
        raise RuntimeError(
            f"Bilibili bangumi API error (code={payload.get('code')}): {payload.get('message')}"
        )

    res = payload["result"]
    rating = res.get("rating") or {}
    stat = res.get("stat") or {}
    episodes_raw = res.get("episodes") or []

    selected_aid = 0
    episodes: list[dict[str, Any]] = []
    for idx, ep in enumerate(episodes_raw[:40], start=1):
        ep_id = int(ep.get("id") or 0)
        aid = int(ep.get("aid") or 0)
        if (kind == "ep" and ep_id == target_id) or (idx == 1 and not selected_aid):
            selected_aid = aid
        dur_ms = int(ep.get("duration") or 0)
        episodes.append(
            {
                "index": idx,
                "ep_id": ep_id,
                "bvid": str(ep.get("bvid") or ""),
                "title": str(ep.get("show_title") or ep.get("long_title") or ep.get("title") or f"EP {idx}"),
                "badge": str(ep.get("badge") or ""),
                "duration": format_timestamp(dur_ms / 1000.0) if dur_ms > 1000 else "",
                "url": str(ep.get("link") or f"https://www.bilibili.com/bangumi/play/ep{ep_id}"),
            }
        )

    out: dict[str, Any] = {
        "content_type": "bangumi",
        "untrusted_content": True,
        "season_id": int(res.get("season_id") or 0),
        "title": str(res.get("title") or ""),
        "subtitle": str(res.get("subtitle") or ""),
        "evaluate": str(res.get("evaluate") or "")[:1200],
        "rating": {
            "score": rating.get("score"),
            "count": rating.get("count"),
        },
        "stats": {
            "views": int(stat.get("views") or 0),
            "danmakus": int(stat.get("danmakus") or 0),
            "favorites": int(stat.get("favorites") or 0),
        },
        "total_episodes": len(episodes_raw),
        "episodes": episodes,
        "url": f"https://www.bilibili.com/bangumi/play/{kind}{target_id}",
        "note": "Read-only public bangumi metadata & comments; VIP/DRM video streams are never bypassed.",
    }

    if include_comments and selected_aid:
        try:
            cmt = await bili_client.fetch_comments_by_oid(
                selected_aid, reply_type=1, sort="hot", limit=comment_limit, include_replies=False
            )
            out["hot_comments"] = cmt.get("comments") or []
        except Exception:
            out["hot_comments"] = []

    return out
