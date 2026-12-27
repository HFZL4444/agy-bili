# agy-bili Routing

When the user shares a Bilibili URL (`bilibili.com`, `b23.tv`) or `BV`/`av` ID to inspect video content, subtitles, or comments, prefer the `agy-bili` MCP tools (`bili_extract`, `bili_comments`, `bili_media`, `bili_login`, `bili_doctor`) instead of the browser subagent, and follow the `agy-bili` skill's transcript-first workflow. Never expose `~/.agy-bili/login-state.json` or raw cookies.
