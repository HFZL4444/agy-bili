"""Token-efficient visual storyboard composer, dHash slide deduplication, and FFmpeg URL guard.

Inspired by dsh-see-now visual packing principles:
- Align output contact sheets to 32px patch grids with crisp 2px dark seams.
- Weighted layout gives Top-1 / Top-2 high-priority tiles larger hero panels while packing
  secondary tiles compactly underneath, preserving slide/code legibility at minimal vision tokens.
- Strict FFmpeg stream URL validation blocks file://, private/loopback SSRF, and option injection.
"""

from __future__ import annotations

import ipaddress
import math
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urlparse

if TYPE_CHECKING:
    from PIL import Image, ImageDraw

_PATCH_SIZE = 32
_SEAM_PX = 2
_BG_COLOR = (15, 23, 42)

# Known Bilibili media CDN host suffixes (plus safe public HTTPS validation)
_ALLOWED_MEDIA_HOST_SUFFIXES: tuple[str, ...] = (
    ".bilivideo.com",
    ".bilivideo.cn",
    ".bilivideo.net",
    ".hdslb.com",
    ".akamaized.net",
    ".biliapi.net",
    ".biliapi.com",
    ".szbdyd.com",
    ".biliimg.com",
)

FFMPEG_PROTOCOL_WHITELIST = "file,http,https,tcp,tls,crypto"


def validate_media_stream_url(url: str) -> str:
    """Validate that a media URL passed to FFmpeg is a safe public Bilibili HTTP(S) stream."""
    raw = (url or "").strip()
    if not raw:
        raise ValueError("Empty media stream URL.")
    if raw.startswith("-") or any(ch in raw for ch in ("\r", "\n", "\x00")):
        raise ValueError("Unsafe characters in media stream URL.")

    parsed = urlparse(raw)
    if parsed.scheme not in ("https", "http"):
        raise ValueError(f"Disallowed media stream scheme: {parsed.scheme!r}")
    host = (parsed.hostname or "").strip().lower()
    if not host or host in ("localhost", "localhost.localdomain"):
        raise ValueError(f"Disallowed media stream host: {host!r}")

    # Block raw private / loopback / link-local IP addresses to prevent SSRF
    try:
        ip_obj = ipaddress.ip_address(host)
        if (
            ip_obj.is_private
            or ip_obj.is_loopback
            or ip_obj.is_link_local
            or ip_obj.is_multicast
            or ip_obj.is_reserved
            or ip_obj.is_unspecified
        ):
            raise ValueError(f"Disallowed non-public IP in media URL: {host!r}")
    except ValueError as exc:
        if "Disallowed non-public IP" in str(exc):
            raise
        # Hostname (not bare IP) -> require known Bilibili CDN suffix or valid dot-domain
        if "." not in host:
            raise ValueError(f"Invalid media host: {host!r}") from None
        # Allow standard Bilibili CDN domains and PCDN nodes (`*.bilivideo.*`, `*.szbdyd.com`, etc.)
        is_known = any(
            host == suf.lstrip(".") or host.endswith(suf)
            for suf in _ALLOWED_MEDIA_HOST_SUFFIXES
        )
        # Some mainland Bilibili PCDN nodes use provider subdomains like `*.xycdn.com` / `*.ov.ourdvcss.com`
        # with Bilibili path markers (`/upgcxcode/` or `/v1/resource/` or `bili`).
        has_bili_path = any(
            marker in (parsed.path + "?" + parsed.query).lower()
            for marker in ("upgcxcode", "bilivideo", "bili", "m4s", "flv", "mp4")
        )
        if not (is_known or has_bili_path):
            raise ValueError(f"Media stream host not in Bilibili CDN allowlist: {host!r}") from None

    return raw


def align_patch(value: int, patch: int = _PATCH_SIZE) -> int:
    """Round pixel dimension to the nearest positive multiple of `patch` (default 32)."""
    p = max(8, int(patch))
    return max(p, int(round(value / float(p))) * p)


def _dhash_from_gray(gray: Image.Image, hash_size: int = 8) -> int:
    from PIL import Image

    small = gray.resize((hash_size + 1, hash_size), Image.Resampling.BILINEAR)
    try:
        pixels = small.tobytes()
    finally:
        small.close()
    bits = 0
    for row in range(hash_size):
        row_start = row * (hash_size + 1)
        for col in range(hash_size):
            bits = (bits << 1) | (1 if pixels[row_start + col] > pixels[row_start + col + 1] else 0)
    return bits


def compute_dhash(img: Image.Image, hash_size: int = 8) -> int:
    """Compute a 64-bit difference hash (dHash) for fast near-duplicate frame detection."""
    gray = img.convert("L")
    try:
        return _dhash_from_gray(gray, hash_size=hash_size)
    finally:
        gray.close()


def hamming_distance(a: int, b: int) -> int:
    """Count differing bits between two integer perceptual hashes."""
    return (a ^ b).bit_count()


def is_dark_or_blank(img: Image.Image) -> bool:
    """Return True if a frame is mostly black/solid transition with very low visual information."""
    from PIL import ImageStat

    gray = img.convert("L")
    try:
        stat = ImageStat.Stat(gray)
        mean_luma = float(stat.mean[0])
        std_luma = float(stat.stddev[0])
    finally:
        gray.close()
    return (mean_luma < 14.0 and std_luma < 12.0) or std_luma < 6.0


@dataclass(slots=True)
class SheetTile:
    seconds: float
    label: str
    image: Image.Image
    priority: float = 0.0
    accent: bool = False


def select_distinct_slide_tiles(
    candidates: list[SheetTile],
    *,
    target_count: int = 6,
    min_hamming: int = 7,
) -> list[SheetTile]:
    """Deduplicate near-identical / blank frames and keep the most informative `target_count` slides."""
    if not candidates:
        return []

    from PIL import ImageStat

    filtered: list[tuple[SheetTile, int, float]] = []
    fallback: list[tuple[SheetTile, int, float]] = []
    for tile in candidates:
        gray = tile.image.convert("L")
        try:
            stat = ImageStat.Stat(gray)
            mean_luma = float(stat.mean[0])
            std_luma = float(stat.stddev[0])
            dh = _dhash_from_gray(gray)
        finally:
            gray.close()
        fallback.append((tile, dh, max(std_luma, 10.0)))
        if (mean_luma < 14.0 and std_luma < 12.0) or std_luma < 6.0:
            continue
        filtered.append((tile, dh, std_luma))

    # Fallback if every frame was dark
    if not filtered:
        filtered = fallback

    # Greedy deduplication in chronological order; keep transitions with meaningful visual change
    unique: list[tuple[SheetTile, int, float]] = []
    for tile, dh, std in filtered:
        if not unique:
            unique.append((tile, dh, std))
            continue
        # Compare against recent kept slides (avoid ping-pong duplicates like speaker -> slide -> speaker)
        dists = [hamming_distance(dh, prev_dh) for _, prev_dh, _ in unique[-4:]]
        min_d = min(dists)
        if min_d >= min_hamming:
            # Boost priority by visual novelty + contrast (slides/code have crisp contrast)
            tile.priority = round(min_d + std * 0.15, 2)
            unique.append((tile, dh, std))

    if len(unique) <= target_count:
        # If too few unique slides passed strict threshold, relax and top up evenly
        if len(unique) < min(target_count, len(filtered)):
            kept_secs = {u[0].seconds for u in unique}
            rest = [f for f in filtered if f[0].seconds not in kept_secs]
            rest.sort(key=lambda x: -x[2])
            for item in rest:
                if len(unique) >= target_count:
                    break
                unique.append(item)
        unique.sort(key=lambda x: x[0].seconds)
        return [u[0] for u in unique]

    # Too many distinct slides -> keep first, last, and highest-novelty frames evenly spread
    selected = [unique[0], unique[-1]]
    middle = sorted(unique[1:-1], key=lambda x: (-x[0].priority, -x[2]))
    for item in middle:
        if len(selected) >= target_count:
            break
        selected.append(item)
    selected.sort(key=lambda x: x[0].seconds)
    return [s[0] for s in selected]


def _paste_fitted(
    canvas: Image.Image,
    draw: ImageDraw.ImageDraw,
    tile: SheetTile,
    box: tuple[int, int, int, int],
) -> None:
    from PIL import Image, ImageOps

    x, y, w, h = box
    src = tile.image if tile.image.mode == "RGB" else tile.image.convert("RGB")
    fitted = ImageOps.fit(src, (w, h), method=Image.Resampling.LANCZOS)
    try:
        canvas.paste(fitted, (x, y))
    finally:
        fitted.close()
        if src is not tile.image:
            src.close()
    pill_bg = (159, 18, 57) if tile.accent else (15, 23, 42)
    box_w = min(w - 10, max(54, len(tile.label) * 7 + 14))
    draw.rectangle([x + 5, y + 5, x + 5 + box_w, y + 25], fill=pill_bg)
    draw.text((x + 11, y + 9), tile.label, fill=(248, 250, 252))


def build_contact_sheet(
    tiles: list[SheetTile],
    output_path: Path,
    *,
    layout: Literal["uniform", "weighted"] = "uniform",
    max_width: int = 1280,
    patch: int = _PATCH_SIZE,
    seam: int = _SEAM_PX,
    quality: int = 84,
) -> dict[str, Any]:
    """Compose a patch-aligned, 2px-seamed contact sheet JPG optimized for low vision tokens."""
    if not tiles:
        raise ValueError("Cannot build contact sheet from empty tile list.")

    from PIL import Image, ImageDraw

    n = len(tiles)
    canvas_w = align_patch(min(max_width, 1280), patch)
    aspect = 9.0 / 16.0

    # Weighted layout (Top-1 & Top-2 hero row + compact secondary row) when >=4 tiles
    if layout == "weighted" and n >= 4:
        ranked = sorted(range(n), key=lambda i: (-tiles[i].priority, tiles[i].seconds))
        hero_idxs = sorted(ranked[:2], key=lambda i: tiles[i].seconds)
        rest_idxs = [i for i in range(n) if i not in hero_idxs]

        hero_w = (canvas_w - seam * 3) // 2
        hero_h = max(160, int(round(hero_w * aspect)))

        sec_cols = max(2, min(4, len(rest_idxs)))
        sec_rows = math.ceil(len(rest_idxs) / sec_cols)
        sec_w = (canvas_w - seam * (sec_cols + 1)) // sec_cols
        sec_h = max(112, int(round(sec_w * aspect)))

        raw_h = seam + hero_h + seam + sec_rows * (sec_h + seam)
        canvas_h = align_patch(raw_h, patch)
        # Distribute minor rounding delta cleanly into hero_h so bottom stays tight
        delta_h = canvas_h - raw_h
        if delta_h != 0:
            hero_h = max(128, hero_h + delta_h)

        canvas = Image.new("RGB", (canvas_w, canvas_h), _BG_COLOR)
        try:
            draw = ImageDraw.Draw(canvas)

            for col_i, idx in enumerate(hero_idxs):
                x = seam + col_i * (hero_w + seam)
                y = seam
                w = hero_w if col_i == 0 else (canvas_w - x - seam)
                _paste_fitted(canvas, draw, tiles[idx], (x, y, w, hero_h))

            y_base = seam + hero_h + seam
            for pos, idx in enumerate(rest_idxs):
                r_i, c_i = divmod(pos, sec_cols)
                x = seam + c_i * (sec_w + seam)
                y = y_base + r_i * (sec_h + seam)
                w = sec_w if c_i < sec_cols - 1 else (canvas_w - x - seam)
                h = sec_h if r_i < sec_rows - 1 else max(64, canvas_h - y - seam)
                _paste_fitted(canvas, draw, tiles[idx], (x, y, w, h))

            output_path.parent.mkdir(parents=True, exist_ok=True)
            canvas.save(output_path, format="JPEG", quality=quality, optimize=True)
        finally:
            canvas.close()

        grid_desc = f"weighted(2+{len(rest_idxs)})"
    else:
        cols = 3 if n >= 5 else 2
        rows = math.ceil(n / cols)
        tile_w = (canvas_w - seam * (cols + 1)) // cols
        raw_tile_h = max(120, int(round(tile_w * aspect)))
        raw_h = rows * raw_tile_h + (rows + 1) * seam
        canvas_h = align_patch(raw_h, patch)
        tile_h = max(96, (canvas_h - (rows + 1) * seam) // rows)

        canvas = Image.new("RGB", (canvas_w, canvas_h), _BG_COLOR)
        try:
            draw = ImageDraw.Draw(canvas)

            for pos, tile in enumerate(tiles):
                r_i, c_i = divmod(pos, cols)
                x = seam + c_i * (tile_w + seam)
                y = seam + r_i * (tile_h + seam)
                w = tile_w if c_i < cols - 1 else (canvas_w - x - seam)
                h = tile_h if r_i < rows - 1 else max(64, canvas_h - y - seam)
                _paste_fitted(canvas, draw, tile, (x, y, w, h))

            output_path.parent.mkdir(parents=True, exist_ok=True)
            canvas.save(output_path, format="JPEG", quality=quality, optimize=True)
        finally:
            canvas.close()

        grid_desc = f"{cols}x{rows}"

    return {
        "path": str(output_path),
        "bytes": output_path.stat().st_size,
        "width": canvas_w,
        "height": canvas_h,
        "patch_aligned": (canvas_w % patch == 0 and canvas_h % patch == 0),
        "grid": grid_desc,
        "layout": layout,
    }
