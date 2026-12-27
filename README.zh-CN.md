# agy-bili

**面向 Google Antigravity、Claude Code 与 Codex 的「先文稿、按需看画」B 站视频深度阅读插件（Python / MCP）**

[English](README.md) | 简体中文

平时直接把 `b23.tv` 或 `bilibili.com` 链接甩给 AI Agent，往往会撞上两堵墙：未登录状态下网页端只能试看 30 秒且评论区被折叠，而直接把几十分钟视频喂给多模态模型又极其消耗额度。

`agy-bili` 借鉴了 `dsh-bilibili` 的「先读文稿、按需看画」架构思路，用纯 Python 为 **Google Antigravity**（同时兼容标准 MCP 客户端）打造了一套省流、稳健的 B 站视频阅读工作流：

- **一次扫码，长期自动续期**：调用 B 站官方 Web 二维码登录，将 `SESSDATA`、`bili_jct` 与 `refresh_token`（`ac_time_value`）仅保存在本机 `~/.agy-bili/login-state.json`，每次调用自动静默检测并通过 RSA-OAEP-SHA256 `cookie/refresh` 无感续期，彻底告别 F12 抠 Cookie 和反复重登。
- **游标分页字幕与章节导航（`bili_extract`）**：支持直接粘贴含中文标题的手机分享文案、`b23.tv` 短链、`BV`/`av` 号与多 P 分集（`?p=2`），内置 WBI 签名防风控；支持长视频概览采样（`overview`）、分页游标续读（`cursor`）、按时间点定位（`at_time`）与关键词检索（`query`）。
- **热评与最新评论避坑雷达（`bili_comments`）**：支持抓取置顶评论、高赞热评与**按最新时间排序的评论及楼中楼回复**，帮 AI 一眼揪出“教程已失效 / 某步有暗坑”的真实反馈。
- **按需 FFmpeg 抽帧、拼图速览、纯音频与短片段（`bili_media`）**：
  - `mode="storyboard"`：通过 HTTP Range-Seek 等间隔抽取 6 张关键帧、贴上 `MM:SS` 时间戳标签并拼成**单张省流缩略图拼图**，AI 只需看 1 张图就能扫清整条视频的画面结构，再精准定位抽高清原帧。
  - `mode="frames"`：直接对 B 站 DASH 流按时间戳 Range-Seek 精准抽帧（如 `["03:20", "08:45"]`），无需下载整条视频即可拿到清晰截图交给模型细看图表、代码或表单。
  - `mode="audio"`：遇到无字幕视频时提取轻量 `.m4a` 音轨，Antigravity 原生 `read_file` 可直接听懂，无需额外折腾本地 Whisper。
  - `mode="clip"`：按需截取不超过 120 秒的短片供原生视频理解。
- **只读站内搜索、稍后再看/收藏夹清理与笔记导出（`bili_search`、`bili_list`、`agy-bili note`）**：
  - 支持直接让 AI 搜 B 站视频（按综合/最新/播放量/收藏排序）并串联字幕与最新评论避坑。
  - 支持读取本人**稍后再看（`toview`）**、**收藏夹（`fav`）**与指定 **UP 主近期投稿（`user`）**，专治收藏夹吃灰。
  - CLI 支持 `agy-bili note <链接> -o note.md` 一键导出带 YAML 头信息、章节导航、完整时间轴文稿与精选评论的 Obsidian / Notion 笔记。
- **100% 只读安全与极低上下文底噪**：绝不包含点赞、投币、评论等写操作，不惹风控；标准 Antigravity 插件结构，常驻路由规则 `rules/AGENTS.md` 不足 500 字节。

## 快速安装（Google Antigravity）

环境要求：**Python 3.10+**（如需使用抽帧/音频/片段提取，需本机 `PATH` 中有 `ffmpeg`）。

**Windows（PowerShell 一行安装）：**
```powershell
irm https://raw.githubusercontent.com/HFZL4444/agy-bili/main/install.ps1 | iex
```

**macOS / Linux（一行安装）：**
```bash
curl -fsSL https://raw.githubusercontent.com/HFZL4444/agy-bili/main/install.sh | sh
```

**或者手动克隆安装：**
```bash
git clone https://github.com/HFZL4444/agy-bili.git
cd agy-bili
python scripts/install.py install
```

随后在终端完成一次性扫码登录（或在 Antigravity 对话中让 Agent 调用 `bili_login(action="start")`）：

```bash
# Windows
~/.gemini/config/plugins/agy-bili/.venv/Scripts/agy-bili login

# macOS / Linux
~/.gemini/config/plugins/agy-bili/.venv/bin/agy-bili login
```

用手机 B 站 App 扫一下码并确认登录，之后即可在聊天中直接把 B 站链接发给 Antigravity。

## 核心 MCP 工具一览

| 工具名 | 作用 |
| :--- | :--- |
| `bili_login` | `start`（生成本地二维码）、`poll`（完成登录）、`status`、`refresh`、`logout` |
| `bili_extract` | 提取元数据、章节分段与有界字幕切片（支持 `overview` / `cursor` / `at_time` / `query`） |
| `bili_comments` | 抓取置顶、`hot`（热评）或 `latest`（最新评论）及高赞楼中楼 |
| `bili_danmaku` | 均匀采样带时间戳的弹幕时间轴 |
| `bili_media` | 按需调用 FFmpeg 提取关键帧（JPG）、时间戳拼图（`storyboard`）、轻量音频（`.m4a`）或短视频片段（`.mp4`） |
| `bili_search` | WBI 签名站内视频搜索（支持综合 / 最新 / 播放 / 收藏排序） |
| `bili_list` | 只读拉取稍后再看（`toview`）、收藏夹（`fav`）与 UP 主投稿（`user`） |
| `bili_doctor` | 检查本地登录态、WBI 签名连通性、FFmpeg 与缓存状态 |

## 隐私与合规声明

- 所有登录凭证仅存储于你个人电脑的 `~/.agy-bili/login-state.json`，请勿上传至公开仓库或贴进聊天截图。
- 本工具仅读取 B 站公开视频接口及你本人授权登录态下正常可见的字幕与评论，不涉及任何 DRM 破解、付费内容绕过或反爬验证码绕过，仅供个人学习与效率辅助使用。

## 开源许可

本项目基于 [MIT License](LICENSE) 开源发布。
