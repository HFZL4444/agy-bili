"""Read-only Bilibili dynamic / Opus and column article (`cv`) parser."""

from __future__ import annotations

import datetime
import html
import json
import re
from typing import TYPE_CHECKING, Any

from agy_bili.errors import summarize_exception
from agy_bili.url_utils import PostTarget

if TYPE_CHECKING:
    from agy_bili.client import BiliClient

_SCRIPT_STYLE_RE = re.compile(r"<(?:script|style)[^>]*>.*?</(?:script|style)>", re.IGNORECASE | re.DOTALL)
_BLOCK_TAG_RE = re.compile(r"</?(?:p|div|br|h[1-6]|li|blockquote|tr|section|article)\b[^>]*>", re.IGNORECASE)
_ANY_TAG_RE = re.compile(r"<[^>]+>")
_IMG_SRC_RE = re.compile(r"""<img[^>]+(?:data-src|src)=["']([^"']+)["']""", re.IGNORECASE)
_INITIAL_STATE_MARKER = re.compile(r"window\.__INITIAL_STATE__\s*=\s*")
_ARTICLE_HOLDER_RE = re.compile(
    r"""<div[^>]+(?:id=["']read-article-holder["']|class=["'][^"']*article-holder[^"']*["'])[^>]*>(.*?)</div>\s*(?:<div[^>]+class=["'][^"']*(?:article-footer|copyright|read-tag))""",
    re.IGNORECASE | re.DOTALL,
)
_MAX_IMAGES = 12


def _norm_https(raw: Any) -> str:
    s = str(raw or "").strip()
    if not s:
        return ""
    if s.startswith("//"):
        return "https:" + s
    if s.startswith("http://"):
        return "https://" + s[len("http://") :]
    return s


def _fmt_ts(ts: int | float | None) -> str:
    if not ts:
        return ""
    return datetime.datetime.fromtimestamp(float(ts)).strftime("%Y-%m-%d %H:%M")


def _extract_images_from_opus_major(major: dict[str, Any]) -> list[str]:
    urls: list[str] = []
    opus = major.get("opus") or {}
    for pic in opus.get("pics") or []:
        u = _norm_https(pic.get("url") or pic.get("src"))
        if u and u not in urls:
            urls.append(u)

    draw = major.get("draw") or {}
    for item in draw.get("items") or []:
        u = _norm_https(item.get("src") or item.get("url"))
        if u and u not in urls:
            urls.append(u)

    article = major.get("article") or {}
    for cov in article.get("covers") or []:
        u = _norm_https(cov)
        if u and u not in urls:
            urls.append(u)

    return urls


def _extract_text_from_dynamic_module(mod_dyn: dict[str, Any]) -> tuple[str, str]:
    """Return `(title, body_text)` from `modules.module_dynamic`."""
    major = mod_dyn.get("major") or {}
    title = ""
    parts: list[str] = []

    desc = mod_dyn.get("desc") or {}
    desc_text = str(desc.get("text") or "").strip()
    if desc_text:
        parts.append(desc_text)

    opus = major.get("opus") or {}
    if opus:
        title = str(opus.get("title") or "").strip()
        summary = opus.get("summary") or {}
        sum_text = str(summary.get("text") or "").strip()
        if sum_text and sum_text not in parts:
            parts.append(sum_text)

    article = major.get("article") or {}
    if article:
        if not title:
            title = str(article.get("title") or "").strip()
        art_desc = str(article.get("desc") or "").strip()
        if art_desc and art_desc not in parts:
            parts.append(art_desc)

    body = "\n\n".join(p for p in parts if p).strip()
    return title, body


def parse_opus_item(item: dict[str, Any], *, max_chars: int = 4500) -> dict[str, Any]:
    """Parse Bilibili `/x/polymer/web-dynamic/v1/detail` `data.item` into a clean, bounded dict."""
    post_id = str(item.get("id_str") or "")
    modules = item.get("modules") or {}
    author_mod = modules.get("module_author") or {}
    dyn_mod = modules.get("module_dynamic") or {}
    stat_mod = modules.get("module_stat") or {}
    basic = item.get("basic") or {}

    title, body = _extract_text_from_dynamic_module(dyn_mod)
    major = dyn_mod.get("major") or {}
    images = _extract_images_from_opus_major(major)

    # Extract attached video card if present
    attached_video: dict[str, Any] | None = None
    archive = major.get("archive") or {}
    if archive and archive.get("bvid"):
        attached_video = {
            "bvid": str(archive.get("bvid") or ""),
            "title": str(archive.get("title") or ""),
            "url": f"https://www.bilibili.com/video/{archive['bvid']}/",
            "duration": str(archive.get("duration_text") or ""),
        }

    # Extract forwarded/original dynamic summary if this is a repost
    forwarded: dict[str, Any] | None = None
    orig = item.get("orig")
    if isinstance(orig, dict) and orig.get("id_str"):
        orig_mods = orig.get("modules") or {}
        orig_author = orig_mods.get("module_author") or {}
        orig_dyn = orig_mods.get("module_dynamic") or {}
        o_title, o_body = _extract_text_from_dynamic_module(orig_dyn)
        o_images = _extract_images_from_opus_major(orig_dyn.get("major") or {})
        for u in o_images:
            if u not in images:
                images.append(u)
        forwarded = {
            "post_id": str(orig.get("id_str") or ""),
            "author": str(orig_author.get("name") or ""),
            "title": o_title,
            "content": o_body[:1500] + ("...(truncated)" if len(o_body) > 1500 else ""),
            "url": f"https://www.bilibili.com/opus/{orig['id_str']}",
        }

    truncated = False
    if len(body) > max_chars:
        body = body[:max_chars] + "...(truncated)"
        truncated = True

    comment_oid_raw = str(basic.get("comment_id_str") or "").strip()
    comment_oid = int(comment_oid_raw) if comment_oid_raw.isdigit() else 0
    comment_type = int(basic.get("comment_type") or 17)

    pub_ts = author_mod.get("pub_ts")
    pub_time = _fmt_ts(pub_ts) if pub_ts else str(author_mod.get("pub_time") or "")

    return {
        "content_type": "opus",
        "post_id": post_id,
        "url": f"https://www.bilibili.com/opus/{post_id}" if post_id else "",
        "title": title,
        "author": str(author_mod.get("name") or ""),
        "author_mid": int(author_mod.get("mid") or 0),
        "pubdate": pub_time,
        "dynamic_type": str(item.get("type") or ""),
        "content": body,
        "content_truncated": truncated,
        "images": images[:_MAX_IMAGES],
        "total_images": len(images),
        "attached_video": attached_video,
        "forwarded": forwarded,
        "stats": {
            "like": int((stat_mod.get("like") or {}).get("count") or 0),
            "comment": int((stat_mod.get("comment") or {}).get("count") or 0),
            "forward": int((stat_mod.get("forward") or {}).get("count") or 0),
        },
        "comment_oid": comment_oid,
        "comment_type": comment_type,
    }


def _extract_paragraphs(paragraphs: list[dict[str, Any]]) -> tuple[str, list[str]]:
    """Extract clean paragraphs and image URLs from Bilibili Opus `paragraphs` structure."""
    lines: list[str] = []
    imgs: list[str] = []
    for p in paragraphs:
        if not isinstance(p, dict):
            continue
        txt_nodes = (p.get("text") or {}).get("nodes") or []
        parts: list[str] = []
        for n in txt_nodes:
            if not isinstance(n, dict):
                continue
            word = (n.get("word") or {}).get("words")
            if word:
                parts.append(str(word))
            elif (n.get("rich") or {}).get("text"):
                parts.append(str(n["rich"]["text"]))
        line = "".join(parts).strip()
        if line:
            lines.append(line)

        for pic in (p.get("pic") or {}).get("pics") or []:
            u = _norm_https(pic.get("url") or pic.get("src"))
            if u and u not in imgs:
                imgs.append(u)
    return "\n\n".join(lines), imgs


def _extract_initial_state(raw_html: str) -> dict[str, Any] | None:
    """Decode `window.__INITIAL_STATE__ = {...}` safely with `JSONDecoder.raw_decode`."""
    m = _INITIAL_STATE_MARKER.search(raw_html)
    if not m:
        return None
    brace_idx = raw_html.find("{", m.end())
    if brace_idx < 0:
        return None
    try:
        obj, _ = json.JSONDecoder().raw_decode(raw_html, brace_idx)
        return obj if isinstance(obj, dict) else None
    except ValueError:
        return None


def clean_article_html(raw_html: str, *, max_chars: int = 4500) -> tuple[str, list[str], bool]:
    """Extract clean Markdown-like text and image URLs from Bilibili column/Opus HTML."""
    body_html = ""

    # 1. Try __INITIAL_STATE__ JSON first (covers both legacy readInfo and modern Opus redirects)
    state = _extract_initial_state(raw_html)
    if state:
        detail = state.get("detail") or {}
        if isinstance(detail, dict) and isinstance(detail.get("modules"), list):
            paras: list[dict[str, Any]] = []
            for mod in detail["modules"]:
                if isinstance(mod, dict) and mod.get("module_type") == "MODULE_TYPE_CONTENT":
                    paras.extend((mod.get("module_content") or {}).get("paragraphs") or [])
            if paras:
                text, imgs = _extract_paragraphs(paras)
                trunc = len(text) > max_chars
                if trunc:
                    text = text[:max_chars] + "...(truncated)"
                return text, imgs[:_MAX_IMAGES], trunc

        read_info = state.get("readInfo") or {}
        if isinstance(read_info.get("content"), str) and read_info["content"].strip():
            body_html = read_info["content"]
        elif isinstance(read_info.get("opus"), dict):
            paras = (read_info["opus"].get("content") or {}).get("paragraphs") or []
            text, imgs = _extract_paragraphs(paras)
            trunc = len(text) > max_chars
            if trunc:
                text = text[:max_chars] + "...(truncated)"
            return text, imgs[:_MAX_IMAGES], trunc

    # 2. Fallback to article holder DOM block or full fragment
    if not body_html:
        m_holder = _ARTICLE_HOLDER_RE.search(raw_html)
        body_html = m_holder.group(1) if m_holder else raw_html

    images: list[str] = []
    for raw_src in _IMG_SRC_RE.findall(body_html):
        u = _norm_https(raw_src)
        if u and u.startswith("https://") and u not in images:
            images.append(u)

    cleaned = _SCRIPT_STYLE_RE.sub("", body_html)
    cleaned = _BLOCK_TAG_RE.sub("\n", cleaned)
    cleaned = _ANY_TAG_RE.sub("", cleaned)
    cleaned = html.unescape(cleaned)
    lines_clean = [line.strip() for line in cleaned.splitlines() if line.strip()]
    text = "\n\n".join(lines_clean)

    truncated = len(text) > max_chars
    if truncated:
        text = text[:max_chars] + "...(truncated)"
    return text, images[:_MAX_IMAGES], truncated


async def fetch_opus_post(
    bili_client: BiliClient,
    target: PostTarget,
    *,
    max_chars: int = 4500,
    include_comments: bool = True,
    comment_limit: int = 10,
    refresh_cache: bool = False,
) -> dict[str, Any]:
    """Fetch a Bilibili dynamic/Opus post or column article (`cv`) read-only with latest comments."""
    bili_client.cleanup_storage()
    state, refresh_info = await bili_client.auth.ensure_fresh_session()
    cache_id = f"post_{target.kind}_{target.post_id}"

    base_post: dict[str, Any] | None = None
    if not refresh_cache:
        cached = bili_client._read_cache(cache_id)
        if cached is not None and (cached.get("logged_in") or not state.is_logged_in):
            base_post = cached

    if base_post is None:
        async with await bili_client._build_authed_client(state, timeout=20.0) as client:
            if target.kind == "opus":
                resp = await client.get(
                    "https://api.bilibili.com/x/polymer/web-dynamic/v1/detail",
                    params={
                        "id": target.post_id,
                        "features": "itemOpusStyle,listOnlyfans,opusBigCover",
                    },
                )
                resp.raise_for_status()
                payload = resp.json()
                item = (payload.get("data") or {}).get("item")
                if payload.get("code") != 0 or not item:
                    raise RuntimeError(
                        f"Bilibili dynamic/opus API error (code={payload.get('code')}): {payload.get('message')}"
                    )
                base_post = parse_opus_item(item, max_chars=max(max_chars, 8000))
            else:
                cv_id = int(target.post_id)
                info_resp = await client.get(
                    "https://api.bilibili.com/x/article/viewinfo",
                    params={"id": cv_id},
                )
                info_resp.raise_for_status()
                info_json = info_resp.json()
                if info_json.get("code") != 0 or not info_json.get("data"):
                    raise RuntimeError(
                        f"Bilibili article viewinfo API error (code={info_json.get('code')}): {info_json.get('message')}"
                    )
                d = info_json["data"]
                stats = d.get("stats") or {}

                # Fetch public article page HTML for body text
                body_text = ""
                images: list[str] = []
                truncated = False
                for img_u in d.get("image_urls") or []:
                    nu = _norm_https(img_u)
                    if nu and nu not in images:
                        images.append(nu)

                try:
                    # 1. Prefer official JSON endpoint `/x/article/view` (fast, structured)
                    view_resp = await client.get(
                        "https://api.bilibili.com/x/article/view",
                        params={"id": cv_id},
                    )
                    if view_resp.status_code == 200:
                        vj = view_resp.json()
                        vd = vj.get("data") or {}
                        if vj.get("code") == 0 and isinstance(vd, dict):
                            opus_obj = vd.get("opus") or {}
                            paras = (opus_obj.get("content") or {}).get("paragraphs") or []
                            if paras:
                                body_text, p_imgs = _extract_paragraphs(paras)
                                for u in p_imgs:
                                    if u not in images:
                                        images.append(u)
                            elif isinstance(vd.get("content"), str) and vd["content"].strip():
                                body_text, h_imgs, _ = clean_article_html(
                                    vd["content"], max_chars=max(max_chars, 8000)
                                )
                                for u in h_imgs:
                                    if u not in images:
                                        images.append(u)

                    # 2. Fallback to public HTML page (explicit Accept: text/html triggers clean Opus SSR)
                    if not body_text.strip():
                        page_resp = await client.get(
                            f"https://www.bilibili.com/read/cv{cv_id}",
                            headers={"Accept": "text/html,application/xhtml+xml"},
                        )
                        page_resp.raise_for_status()
                        body_text, html_imgs, truncated = clean_article_html(
                            page_resp.text, max_chars=max(max_chars, 8000)
                        )
                        for u in html_imgs:
                            if u not in images:
                                images.append(u)
                except Exception as exc:
                    body_text = f"(Article fetch warning: {exc})"

                base_post = {
                    "content_type": "article",
                    "post_id": f"cv{cv_id}",
                    "url": f"https://www.bilibili.com/read/cv{cv_id}",
                    "title": str(d.get("title") or ""),
                    "author": str(d.get("author_name") or ""),
                    "author_mid": int(d.get("mid") or 0),
                    "pubdate": _fmt_ts(d.get("publish_time")),
                    "dynamic_type": "ARTICLE",
                    "content": body_text,
                    "content_truncated": truncated,
                    "images": images[:_MAX_IMAGES],
                    "total_images": len(images),
                    "attached_video": None,
                    "forwarded": None,
                    "stats": {
                        "view": int(stats.get("view") or 0),
                        "like": int(stats.get("like") or 0),
                        "favorite": int(stats.get("favorite") or 0),
                        "coin": int(stats.get("coin") or 0),
                        "comment": int(stats.get("reply") or 0),
                        "share": int(stats.get("share") or 0),
                    },
                    "comment_oid": cv_id,
                    "comment_type": 12,
                }

        base_post["logged_in"] = state.is_logged_in
        base_post["session_refresh"] = refresh_info
        bili_client._write_cache(cache_id, base_post)

    # Apply requested max_chars bound to cached copy
    result = dict(base_post)
    content = str(result.get("content") or "")
    if len(content) > max_chars:
        result["content"] = content[:max_chars] + "...(truncated)"
        result["content_truncated"] = True

    # Optionally attach latest + pinned comment radar
    if include_comments and result.get("comment_oid"):
        try:
            cmt = await bili_client.fetch_comments_by_oid(
                oid=int(result["comment_oid"]),
                reply_type=int(result.get("comment_type") or 17),
                sort="latest",
                limit=comment_limit,
                include_replies=True,
                replies_per_comment=2,
            )
            result["pinned_comments"] = cmt.get("pinned") or []
            result["latest_comments"] = cmt.get("comments") or []
        except Exception as exc:
            result["comments_warning"] = summarize_exception(exc)

    return result
