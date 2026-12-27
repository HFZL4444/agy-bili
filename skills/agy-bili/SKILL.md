---
name: agy-bili
description: Read Bilibili videos cleanly without hitting logged-out 30s preview or comment walls. Use whenever the user shares a bilibili.com link, b23.tv short link, or BV/av video ID to summarize content, search transcripts, inspect latest comments for gotchas, or examine specific video moments via keyframes/clips/audio.
---

# AGY Bili Reader Playbook (Transcript First, On-Demand Vision)

Follow this layered reading workflow to maximize accuracy while saving 90%+ multimodal token quota:

## 1. Transcript First (`bili_extract`)
- Always start by calling `bili_extract(url=...)` (works with `b23.tv` short links, full URLs, mobile share text, bare `BV...` IDs, and `?p=2` multi-part selectors).
- For long videos (>20 min) when the user only wants a high-level summary, pass `overview=True` first; for full structured notes, follow `transcript.next_cursor` page by page until `null`.
- For targeted questions ("what did they say around 35:00?" or "did they mention virtual cards?"), use `at_time="35:00"` or `query="虚拟卡"`.

## 2. Check Login State Only If Restricted
- If `bili_extract` reports missing AI subtitles because `logged_in=false`, or `bili_comments` lacks recent replies:
  1. Call `bili_login(action="start")`.
  2. Show the user the local `qr_image_path` (or terminal command `agy-bili login`) so they can scan with the Bilibili mobile app.
  3. After they confirm on their phone, call `bili_login(action="poll")`. Credentials and `refresh_token` are stored locally at `~/.agy-bili/login-state.json` and auto-refresh silently without repeated scans.
  4. **Never** print or copy `login-state.json` or raw cookies into chat, logs, or repositories.

## 3. Comments Radar (`bili_comments`)
- For tutorials, product reviews, software guides, or offers/promotions, also call `bili_comments(url=..., sort="latest", limit=15)` (and `sort="hot"` if helpful) to catch real-world updates like "this method stopped working" or "watch out for step 3".

## 4. On-Demand Visuals & No-Subtitle Audio (`bili_media` + Native `read_file`)
- **No subtitles available**: Call `bili_media(url=..., mode="audio")` to extract a lightweight `.m4a` audio file, then inspect it natively with `read_file(Path=..., AudioOptions=...)` (no local Whisper install required).
- **Charts, slides, forms, or code shown on screen**: Identify exact timestamps from the transcript, call `bili_media(url=..., mode="frames", timestamps=["03:20", "05:45"])` (or `mode="clip", start_time="03:15", duration_sec=30` for motion/steps), then inspect the returned local image/video path with `read_file`.
- Only call `bili_danmaku` when the user explicitly asks about audience reactions or bullet comments.

## 5. Diagnostics
- If any call fails unexpectedly, run `bili_doctor()` to check login status, WBI signing reachability, and FFmpeg availability.
