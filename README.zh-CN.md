# agy-bili

**面向 Google Antigravity、Claude Code 与 Codex 的「100% 只读 · 先文稿、按需看画」B 站深度阅读插件（Python / MCP）**

[![CI](https://github.com/HFZL4444/agy-bili/actions/workflows/ci.yml/badge.svg)](https://github.com/HFZL4444/agy-bili/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/agy-bili)](https://pypi.org/project/agy-bili/)
[![Release](https://img.shields.io/github/v/release/HFZL4444/agy-bili)](https://github.com/HFZL4444/agy-bili/releases)
[![Glama MCP](https://glama.ai/mcp/servers/HFZL4444/agy-bili/badges/score.svg)](https://glama.ai/mcp/servers/HFZL4444/agy-bili)
[![Listed on mcpservers.org](https://mcpservers.org/badge.svg)](https://mcpservers.org/servers/hfzl4444/agy-bili)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

[English](README.md) | 简体中文

![agy-bili 15秒核心工作流演示](docs/demo.gif)

![agy-bili 工作流架构图](docs/architecture.svg)

平时直接把 `b23.tv` 或 `bilibili.com` 链接甩给 AI Agent，往往会撞上三堵墙：未登录状态下只能试看 30 秒且评论区被折叠、开着国外节点代理频繁访问 B 站容易触发 `-352` / `-412` 限流、直接喂整条视频又极其烧多模态额度。

`agy-bili` 借鉴 `dsh-bilibili` 的「先读文稿、按需看画」思路，用纯 Python 为 **Google Antigravity**（同时兼容标准 MCP 客户端）打造了一套省流、稳健的 B 站视频阅读工作流：

- **默认 B 站直连（防海外代理风控）**：API 与 FFmpeg 拉流默认绕过系统海外代理（`trust_env=False`），开着 Clash / VPN 用 AI 也不容易撞 B 站限流；如需改走代理，可随时通过环境变量 `AGY_BILI_PROXY=system` 或 `AGY_BILI_PROXY=http://127.0.0.1:7897` 切换。
- **一次扫码，长期自动续期**：调用 B 站官方 Web 二维码登录，将 `SESSDATA`、`bili_jct` 与 `refresh_token`（`ac_time_value`）仅保存在本机 `~/.agy-bili/login-state.json`，每次调用自动静默检测并通过 RSA-OAEP-SHA256 `cookie/refresh` 无感续期，彻底告别 F12 抠 Cookie 和反复重登。
- **官方AI摘要、游标分页字幕与动态/专栏直读（`bili_extract`）**：自动识别手机分享文案、`b23.tv`短链、`BV`/`av`号、多P分集（`?p=2`）、动态/Opus（`t.bilibili.com`、`bilibili.com/opus/...`）与专栏文章（`bilibili.com/read/cv...`）；视频自动附带B站官方AI摘要、章节与多语种字幕（支持`overview`/`cursor`/`at_time`/`query`），动态与专栏自动提取正文、配图与最新评论勘误。
- **多P网课与合集播单引擎（`bili_series`）**：兼容单BV多P视频、UP主合集（`ugc_season`/`collectiondetail`）与系列播单（`seriesdetail`），支持低Token全景目录、限流并发跨P搜字幕（`Semaphore(4)`+复用本地缓存，秒定位到第几P第几秒），以及一键批量导出整套Obsidian双链笔记目录（自动生成`00_课程总目录.md`）。
- **热评与最新评论避坑雷达（`bili_comments`）**：支持连续翻页（最高 50 条）抓取置顶评论、高赞热评（自动并发补齐热评接口省略的楼中楼回复）与**按最新时间排序的评论**，帮 AI 一眼揪出“教程已失效 / 某步有暗坑”的真实反馈。
- **Antigravity原生可视化侧边栏（`sidecars/bili_pane/`）与本地工作台（`agy-bili ui`）**：直接在Antigravity右侧辅助栏打开`[AGY Bili](sidecar://agy-bili/bili_pane/)`，可视化扫码登录、卡片流浏览观看历史/稍后再看/收藏夹、速览官方AI摘要与最新评论避坑雷达、预览高能6宫格故事板并一键导出Obsidian笔记；纯Python标准库本地回环服务+CSRF令牌校验，零Node依赖。
- **极致省Token视觉压缩引擎与可选离线ASR（`bili_media`）**：
  - `mode="slides"`（PPT翻页/镜头切变去重抽帧）：通过HTTP Range-Seek采样并用感知哈希（dHash）自动滤除黑屏与重复静止帧，把无字幕PPT网课、板书或游戏配装攻略浓缩成**单张32px Patch对齐故事板**。
  - `mode="peaks"`（弹幕高能权重拼图）：Top1/Top2高能帧自动放大占主视觉、其余帧紧凑排布，32px网格对齐+2px深色净缝，清晰看字还极致省多模态额度。
  - `mode="storyboard"`/`frames`/`clip`/`audio`（音频支持可选`transcribe="local"`自动探测本机`faster-whisper`/`whisper-cli`离线转写，零重依赖）。
- **零依赖本地SQLite FTS5私人知识库（`bili_list(source="vault")` / `agy-bili vault`）**：看过的视频字幕、动态、专栏与浏览过的收藏夹自动沉淀至`~/.agy-bili/vault.db`（支持中文二字组BM25检索），二轮复习毫秒级只捞TopK命中原句，彻底告别重复拉取与整章回灌（可用`AGY_BILI_VAULT=0`关闭或侧边栏一键清空）。
- **UP主空间雷达、番剧优雅只读与安全门禁**：支持直贴`space.bilibili.com/<mid>`看投稿/合集/动态，支持`bangumi/play/ep|ss`只读看公开简介与风评（绝不绕过DRM/付费）；外部文本统一标注`untrusted_content: true`防Prompt注入，FFmpeg拉流强校验CDN白名单，常驻9个MCP工具总Schema描述由`scripts/guard_publish.py`死守≤2.8KB。
- **只读站内搜索、免复制链接看历史、稍后再看与笔记导出（`bili_search`、`bili_list`、`agy-bili note`）**：
  - 支持直接让 AI 搜 B 站视频（按综合/最新/播放量/收藏排序）并串联字幕与最新评论避坑。
  - 支持读取本人**最近观看历史（`history`）**（看完视频连链接都不用复制，直接说“总结我刚才看的视频”）、**稍后再看（`toview`）**、**收藏夹（`fav`）**与指定 **UP 主近期投稿（`user`）**。
  - CLI 支持 `agy-bili note <链接> -o note.md` 一键导出带 YAML 头信息、B 站官方 AI 摘要、章节导航、完整时间轴文稿与精选评论的 Obsidian / Notion 笔记。
- **「第二大脑」跨视频对照、勘误避坑雷达2.0与只读动态/榜单流（`v0.9.0`）**：
  - 零新增MCP工具直接扩展`bili_list`：`source="feed"`（已关注UP主最新视频动态流）、`source="popular"`（全站综合热门）与`source="rank"`（全站及知识/科技/游戏等分区榜），并零额外请求采集视频原生`tags`写入本地知识库。
  - `vault.db`升级长句防零召回松弛BM25检索（严格AND→加权OR兜底）、可选本地语义向量RRF钩子，以及跨视频观点对照矩阵（`bili_list(source="vault", sort="compare", query=...)` / `agy-bili vault --compare`），自动按UP主与`?t=`时间戳聚合同主题视频片段。
  - 评论区升级「勘误避坑雷达2.0」：自动提取`勘误纠错`、`失效避坑`、`课代表总结`与时间轴锚点，在`bili_comments`、侧边栏和Obsidian导出笔记中醒目呈现；侧边栏「知识库看板」支持按类型筛选并多选2~5条已读视频一键复制跨视频对比提问词。
- **零门槛本地ASR闭环、听觉×视觉时间轴合流、多账号隔离与Doctor 2.0（`v0.8.0`）**：
  - 新增硬件自适应离线转写向导`agy-bili setup-asr`（纯标准库探测NVIDIA CUDA/Apple Silicon/CPU，主包零强制重依赖，兼容`faster-whisper`、`whisper.cpp`与OpenAI`whisper`），转写稿永久落盘`~/.agy-bili/asr_cache/`并自动接管后续`bili_extract`/搜索/笔记，实现“一次转写、终身免算力”毫秒直出。
  - `mode="slides"`与Obsidian图文笔记支持PPT翻页×口述原话时间轴精准合流；DASH音频默认`-c:a copy`零重编码直拷提速3–5倍，并新增32k 16kHz单声道`mode="podcast"`纯音频省流模式。
  - 新增多账号只读档案隔离（`--profile <name>` / `AGY_BILI_PROFILE`）、`bili_doctor` WBI+扫码双通道与Clash TUN/海外出口自检，并修复B站人工上传`zh`字幕严格优先于`ai-zh`空耳字幕。
- **图文一体学习包、连载增量追更、Anki闪卡与只读收藏夹导出（`v0.7.0`）**：
  - 导出单视频或整套多P/合集笔记时，可选`--with-slides`自动内嵌去重PPT板书拼图、`--with-peaks`标记🔥高能弹幕考点、`--anki-csv`生成UTF-8-SIG标准Anki复习闪卡CSV。
  - 连载课程导出目录自动维护`manifest.json`，UP主更新新分P后再次导出自动跳过已同步集数、只增量补拉新增分P并刷新`00_课程总目录.md`。
  - 支持`agy-bili export-fav <收藏夹ID或链接> --format md|csv|json`一键将B站收藏夹导出为Obsidian索引表、CSV或JSON。
- **统一结构化错误信封与全自动额度/内存/速度门禁**：
  - 全部9个MCP工具统一输出`{"ok":false,"error_code":...,"retryable":bool,"error":...,"repair_hint":...}`，减少大模型异常重试浪费Token。
  - 每次本地改版与CI均执行`python scripts/release_check.py`，硬性把关Token载荷、进程RSS、峰值堆内存与缓存/检索速度。
- **零门槛自动引导与 100% 只读安全**：自带自动引导启动器（`scripts/run_mcp.py`），即使通过 `git clone` 或 AGY Market 直接从 GitHub 链接安装也能首次启动自动建好隔离 `.venv`；绝不包含点赞、投币、评论等写操作，常驻路由规则 `rules/AGENTS.md` 不足 500 字节。

### 实机 3×2 时间戳拼图抽帧效果预览（`bili_media(mode="storyboard", count=6)`）

![6 宫格时间戳拼图实测效果](docs/storyboard-demo.jpg)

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

**全主流AI客户端一键接入（Claude Code / Codex / Cursor / Windsurf）：**
```bash
# Claude Code
claude mcp add agy-bili -- uvx --from agy-bili agy-bili-mcp

# OpenAI Codex CLI
codex mcp add agy-bili -- uvx --from agy-bili agy-bili-mcp

# PyPI安装与CLI学习包导出
pip install -U agy-bili
agy-bili note <课程链接> --all-parts --with-slides --with-peaks --anki-csv
agy-bili export-fav <收藏夹ID或链接> --format md
agy-bili ui
```

Cursor/Windsurf通用`mcp.json`配置：
```json
{
  "mcpServers": {
    "agy-bili": {
      "command": "uvx",
      "args": ["--from", "agy-bili", "agy-bili-mcp"]
    }
  }
}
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
| `bili_extract` | 提取视频元数据、章节与有界字幕（`overview`/`cursor`/`at_time`/`query`），自动分流解析动态/Opus与专栏（`cv`） |
| `bili_series` | 多P/合集/播单全景目录、限流并发跨P搜字幕，以及整套课程批量导出Obsidian双链笔记 |
| `bili_comments` | 抓取视频、动态/Opus与专栏的置顶、`hot`（热评）或`latest`（最新评论）及高赞楼中楼 |
| `bili_danmaku` | 均匀采样带时间戳的弹幕时间轴 |
| `bili_media` | 按需调用FFmpeg提取弹幕高能拼图（`peaks`）、均匀时间戳拼图（`storyboard`）、关键帧（JPG）、轻量音频（`.m4a`）或短视频片段（`.mp4`） |
| `bili_search` | WBI 签名站内视频搜索（支持综合 / 最新 / 播放 / 收藏排序） |
| `bili_list` | 只读拉取观看历史（`history`）、稍后再看（`toview`）、收藏夹（`fav`）与 UP 主投稿（`user`） |
| `bili_doctor` | 检查本地登录态、WBI 签名连通性、FFmpeg 与缓存状态 |

## 隐私与合规声明

- 所有登录凭证仅存储于你个人电脑的 `~/.agy-bili/login-state.json`，请勿上传至公开仓库或贴进聊天截图。
- 本工具仅读取 B 站公开视频接口及你本人授权登录态下正常可见的字幕与评论，不涉及任何 DRM 破解、付费内容绕过或反爬验证码绕过，仅供个人学习与效率辅助使用。

## 参与贡献与开源许可

欢迎阅读[CONTRIBUTING.md](CONTRIBUTING.md)提交Issue或PR，本地验证直接运行`python scripts/release_check.py`。

本项目基于[MIT License](LICENSE)开源发布。
