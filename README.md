# agy-bili

**Transcript-First Bilibili Video Reader Plugin & MCP Server for Google Antigravity, Claude Code, and Codex**

English | [简体中文](README.zh-CN.md)

Sending a `b23.tv` or `bilibili.com` link to an AI coding agent normally hits two walls: logged-out browser players cap playback at 30 seconds and lock recent comments behind a login modal, while feeding raw video frames burns huge multimodal token quotas.

`agy-bili` solves both problems with a **Transcript First, On-Demand Vision** architecture inspired by `dsh-bilibili`, built natively for **Google Antigravity** (and standard MCP clients) in Python:

- **Scan Once, Stay Signed In**: Local Bilibili Web QR login stores `SESSDATA`, `bili_jct`, and `refresh_token` (`ac_time_value`) locally in `~/.agy-bili/login-state.json` and automatically performs RSA-OAEP-SHA256 `cookie/refresh` rotation before cookies expire—no F12 cookie hunting and no repeated scans.
- **Cursor-Paged Subtitles & Chapters (`bili_extract`)**: Resolves `b23.tv` short links, mobile share text, `BV`/`av` IDs, and `?p=2` multi-part videos; fetches WBI-signed chapters and CC/AI subtitles with `overview`, `cursor` paging, `at_time` windows, and `query` keyword search.
- **Hot & Latest Comments Radar (`bili_comments`)**: Fetches pinned comments, top hot comments, and **latest chronological comments + nested replies** so your agent catches real-world feedback like "this tutorial stopped working last week".
- **On-Demand FFmpeg Keyframes, Storyboard Grids, Audio & Clips (`bili_media`)**:
  - `mode="storyboard"`: Captures 6 evenly spaced frames via HTTP Range-Seek, stamps `MM:SS` labels, and stitches them into **one low-token contact-sheet JPG** so an agent can visually scan a whole video in a single image call.
  - `mode="frames"`: HTTP Range-Seeks directly to exact timestamps (e.g. `["03:20", "08:45"]`) without downloading the entire video, saving crisp JPGs for native inspection.
  - `mode="audio"`: Extracts a lightweight `.m4a` track when a video has no subtitles—Antigravity's native `read_file` can listen directly without installing local Whisper.
  - `mode="clip"`: Extracts a short segment (`<= 120s`) for native video viewing.
- **Read-Only Discovery & Backlog Triage (`bili_search`, `bili_list`, `agy-bili note`)**:
  - Search Bilibili videos by keyword (`relevance` / `latest` / `views` / `favorites`) via WBI-signed API.
  - Browse your **Watch Later (`toview`)** backlog, **Favorites (`fav`)** folders, or any **UP uploader's (`user`)** recent videos.
  - Export Obsidian/Notion-ready Markdown notes (`agy-bili note <url> -o paper_note.md`) with YAML frontmatter, chapters, full timestamped transcript, and hot/latest comments.
- **100% Read-Only & Ultra-Light Plugin Footprint**: Zero write/bot actions (no auto-liking, commenting, or farming). Ships `plugin.json`, `mcp_config.json`, `skills/agy-bili/SKILL.md`, and a sub-500-byte routing rule (`rules/AGENTS.md`).

## Quick Install (Google Antigravity)

Requires **Python 3.10+** (and optional **FFmpeg** on `PATH` for `bili_media` frames/audio/clips).

**Windows (PowerShell one-liner):**
```powershell
irm https://raw.githubusercontent.com/HFZL4444/agy-bili/main/install.ps1 | iex
```

**macOS / Linux (one-liner):**
```bash
curl -fsSL https://raw.githubusercontent.com/HFZL4444/agy-bili/main/install.sh | sh
```

**Or clone manually:**
```bash
git clone https://github.com/HFZL4444/agy-bili.git
cd agy-bili
python scripts/install.py install
```

Then sign in once from your terminal (or ask Antigravity to run `bili_login(action="start")`):

```bash
# Windows
~/.gemini/config/plugins/agy-bili/.venv/Scripts/agy-bili login

# macOS / Linux
~/.gemini/config/plugins/agy-bili/.venv/bin/agy-bili login
```

Scan the QR code with the Bilibili mobile app, confirm on your phone, and you're done.

## Using with Any Standard MCP Client (Claude Code / Codex / Cursor)

```bash
pip install -e .
```

Add to your MCP config:

```json
{
  "mcpServers": {
    "agy-bili": {
      "command": "agy-bili-mcp"
    }
  }
}
```

## MCP Tools

| Tool | Purpose |
| :--- | :--- |
| `bili_login` | `start` (generate local QR), `poll` (finish login), `status`, `refresh`, `logout` |
| `bili_extract` | Metadata, chapters, and bounded transcript (`overview`, `cursor`, `at_time`, `query`) |
| `bili_comments` | Pinned, `hot`, or `latest` comments with nested replies |
| `bili_danmaku` | Evenly sampled timestamped on-screen danmaku |
| `bili_media` | On-demand FFmpeg `frames` (JPG), `storyboard` (contact sheet), `audio` (`.m4a`), or `clip` (`.mp4`) |
| `bili_search` | WBI-signed Bilibili video search (`relevance`, `latest`, `views`, `favorites`) |
| `bili_list` | Read-only Watch Later (`toview`), Favorites (`fav`), and UP uploads (`user`) feeds |
| `bili_doctor` | Verify login validity, WBI signing reachability, FFmpeg, and local cache |

## Privacy & Compliance

- Credentials stay strictly on your local machine in `~/.agy-bili/login-state.json`. Never commit or share this file.
- `agy-bili` only accesses public video endpoints and content visible to your own authorized session. It does not bypass DRM, paywalls, or anti-bot challenges. Intended strictly for personal study and research.

## Development

```bash
pip install -e ".[dev]"
ruff check src tests scripts
pytest -v
```

## License

Released under the [MIT License](LICENSE).
