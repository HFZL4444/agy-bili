# agy-bili

**面向Google Antigravity、Claude Code、Codex、Cursor、Windsurf与VS Code的「100%只读·先文稿、按需看画、本地第二大脑」B站深度知识插件（`v1.0`正式稳定版）**

[![CI](https://github.com/HFZL4444/agy-bili/actions/workflows/ci.yml/badge.svg)](https://github.com/HFZL4444/agy-bili/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/agy-bili)](https://pypi.org/project/agy-bili/)
[![Release](https://img.shields.io/github/v/release/HFZL4444/agy-bili)](https://github.com/HFZL4444/agy-bili/releases)
[![Glama MCP](https://glama.ai/mcp/servers/HFZL4444/agy-bili/badges/score.svg)](https://glama.ai/mcp/servers/HFZL4444/agy-bili)
[![Listed on mcpservers.org](https://mcpservers.org/badge.svg)](https://mcpservers.org/servers/hfzl4444/agy-bili)
[![M8ven Score](https://m8ven.ai/badge/mcp/hfzl4444-agy-bili-2sjcah?v=b4ee9161f3552bac44a509740201a9b8)](https://m8ven.ai/mcp/hfzl4444-agy-bili-2sjcah?s=readme)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

[English](README.md) | 简体中文

![agy-bili 15秒核心工作流演示](docs/demo.gif)

![agy-bili 工作流架构图](docs/architecture.svg)

平时直接把`b23.tv`或`bilibili.com`链接甩给AI Agent，往往会撞上三堵墙：未登录状态下只能试看30秒且最新评论被折叠、开着国外节点或Clash TUN频繁访问B站容易触发`-352`/`412`风控、硬塞整条长视频又瞬间烧穿多模态周额度。

`agy-bili`采用**「先读文稿、按需看画、沉淀本地第二大脑」**架构，**100%只读零写操作**，全部能力克制在**9个核心MCP工具**内（懒加载常驻仅`~126Token`，空闲进程内存`~70MB`）。

---

## `v1.0`正式版核心能力全景

- **全内容自动分流与极致省流文稿引擎（`bili_extract`、`bili_series`）**：
  - 自动识别手机分享口令、`b23.tv`短链、`BV`/`av`号、多P网课（`?p=N`）、UP主合集（`ugc_season`）、动态/Opus（`t.bilibili.com`、`bilibili.com/opus/...`）、专栏文章（`cv...`）、UP主主页（`space.bilibili.com/<mid>`）与番剧公开简介风评（`bangumi/play/ep|ss`）。
  - 提取官方WBI签名AI摘要、章节、原生`tags`与游标分页字幕（`overview`/`cursor`/`at_time`/`query`）；人工上传`zh`字幕严格优先于`ai-zh`机器字幕，长视频连续翻页自动裁剪**89%**重复元数据，≥30分钟长课自动引导先读大纲。
  - 多P与合集支持`Semaphore(4)`限流并发跨集搜字幕，几秒内从40小时网课中精准定位到第几集第几分钟。
- **32px对齐去重拼图、听觉×视觉合流与零云端本地ASR（`bili_media`）**：
  - `mode="slides"`：HTTP Range-Seek跳帧采样+感知哈希（dHash）滤除黑屏与重复静止帧，合成**单张32px网格对齐高清PPT/板书拼图**，并自动附带与翻页区间精准对齐的口述原话锚点（`slide_anchors`）。
  - `mode="peaks"`：按弹幕密度与学习热词加权排布Top1/Top2主视觉拼图。
  - `mode="audio"`/`mode="podcast"`：DASH音轨默认`-c:a copy`零重编码直拷（二次复用`3.99ms`零网络请求），`podcast`模式提供`32k 16kHz`单声道纯语音省流提取（体积腰斩50%）。
  - 零门槛离线语音转写（`agy-bili setup-asr`、`transcribe="local"`）：纯标准库探测NVIDIA CUDA/Apple Silicon/CPU，主包零强制重依赖，兼容`faster-whisper`、`whisper.cpp`（自动转16kHz WAV防踩坑）与`whisper`，转写稿永久落盘`~/.agy-bili/asr_cache/`（二次命中`<1ms`，一次转写终身免算力）。
- **本地SQLite FTS5「第二大脑」与无凭证跨机迁移（`bili_list(source="vault")`、`agy-bili vault`）**：
  - 看过的字幕、标签、动态、专栏与收藏夹自动入库`~/.agy-bili/vault.db`，支持长句防零召回松弛BM25检索（严格AND→加权OR兜底）与可选本地向量RRF混合检索（`fastembed`/Ollama）。
  - 支持跨视频观点对照（`sort="compare"` / `agy-bili vault --compare`），自动按UP主与`?t=`时间戳聚合同主题多条视频。
  - 支持`agy-bili vault --export / --import`一键打包或恢复`.zip`/`.json`/Obsidian静态Markdown知识库归档（严格剔除一切Cookie与凭证并拦截ZipSlip，放心存云盘换电脑）。
- **评论区「勘误避坑雷达2.0」与图文学习包闭环（`bili_comments`、`agy-bili note`）**：
  - 连续抓取置顶、热评（自动补齐楼中楼）与最新评论，`<1ms`自动识别**勘误纠错**、**失效避坑**、**课代表总结**与**时间轴锚点**。
  - 支持一键导出内嵌PPT拼图、听觉×视觉时间轴对照、社区勘误卡、`00_课程总目录.md`双链、连载`manifest.json`增量追更与UTF-8-SIG标准Anki复习闪卡CSV，以及`agy-bili export-fav`只读收藏夹导出。
- **浅/深色自适应侧边栏、只读动态榜单流、多账号隔离与Doctor 2.0**：
  - 原生右侧边栏`[AGY Bili](sidecar://agy-bili/bili_pane/)`（及`agy-bili ui`）支持系统浅/深色自适应与手动亮暗切换、扫码登录、关注动态流（`feed`）/全站热门（`popular`）/分区榜（`rank`）、知识库多选跨视频对比提问、一键备份与系统原生剪贴板直写。
  - 支持一次扫码RSA-OAEP无感自动续期、默认绕过海外代理直连B站、`--profile` / `AGY_BILI_PROFILE`多账号只读隔离、WBI+扫码双通道Clash TUN诊断（`bili_doctor`）、统一结构化错误信封与`untrusted_content: true`防提示词注入隔离。

### 实机3×2时间戳拼图效果预览（`bili_media(mode="storyboard", count=6)`）

![6宫格时间戳拼图实测效果](docs/storyboard-demo.jpg)

---

## 快速安装

环境要求：**Python 3.10+**（如需抽帧/音频/片段提取，需`PATH`中有`ffmpeg`）。

### 1.Google Antigravity（一行命令直装，无需提前装Git）

> **关于插件市场的说明**：Antigravity自带的`Plugins → Marketplace`是Google官方合作商店，不收录个人开源插件；请直接使用下方一行命令10秒直装（即使没装Git也会自动下载官方ZIP包安装），或在第三方社区插件市场**AGY Market**中搜索`agy-bili`安装。

**Windows（PowerShell）：**
```powershell
irm https://raw.githubusercontent.com/HFZL4444/agy-bili/main/install.ps1 | iex
```

**macOS / Linux：**
```bash
curl -fsSL https://raw.githubusercontent.com/HFZL4444/agy-bili/main/install.sh | sh
```

装好后在Antigravity右侧边栏打开**AGY Bili**扫码登录一次（或运行`~/.gemini/config/plugins/agy-bili/.venv/Scripts/agy-bili login`，macOS/Linux为`.../bin/agy-bili login`），之后直接把B站链接甩进对话框即可开聊。

### 2.Claude Code / Codex / Cursor / Windsurf / VS Code MCP

```bash
# Claude Code
claude mcp add agy-bili -- uvx --from agy-bili agy-bili-mcp

# OpenAI Codex CLI
codex mcp add agy-bili -- uvx --from agy-bili agy-bili-mcp

# PyPI独立安装与本地可视化工作台
pip install -U agy-bili
agy-bili ui
```

**Cursor / Windsurf（`mcp.json`）及VS Code（`.vscode/mcp.json`将顶层键改为`"servers"`）：**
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

### 3.CLI学习包与第二大脑常用命令速查

```bash
# 批量增量导出图文Obsidian课程包 + PPT×口述对齐 + 弹幕高能 + Anki闪卡CSV
agy-bili note <课程或合集链接> --all-parts --with-slides --with-peaks --anki-csv

# 只读导出B站收藏夹（md | csv | json）
agy-bili export-fav <收藏夹ID或链接> --format md

# 本机离线语音转写硬件探测与可选安装（零云端费用）
agy-bili setup-asr

# 第二大脑跨视频观点对照 & 零凭证跨机备份/恢复
agy-bili vault "行政行为无效与撤销" --compare
agy-bili vault --export ./my-bili-vault.zip
agy-bili vault --import ./my-bili-vault.zip

# 多账号只读档案隔离 & 开启终端Tab自动补全
agy-bili --profile study doctor
agy-bili --install-completion
```

---

## `v1.0`稳定冻结MCP工具契约（共9个）

| 工具名 | 作用 |
| :--- | :--- |
| `bili_login` | 本地扫码登录生命周期（`start`、`poll`、`status`、`refresh`、`logout`） |
| `bili_extract` | 视频元数据、官方AI摘要、章节、原生`tags`与分页字幕（`overview`/`cursor`/`at_time`/`query`/`lang`），自动分流动态Opus、专栏`cv`、UP主页与番剧 |
| `bili_series` | 多P/合集全景目录（`outline`）、限流并发跨P搜字幕（`search`）与增量图文/Anki笔记导出（`export_notes`） |
| `bili_comments` | 置顶、高赞`hot`与最新`latest`评论+楼中楼+自动「勘误/避坑/课代表」高信噪比`radar` |
| `bili_danmaku` | 均匀采样带时间戳的弹幕流 |
| `bili_media` | 32px对齐去重PPT拼图`slides`（含口述锚点）、高能加权拼图`peaks`、`storyboard`、`frames`、零重编码`audio`、32k省流`podcast`、`clip`与本地离线转写`transcribe="local"` |
| `bili_search` | WBI签名站内视频搜索（支持综合/最新/播放/弹幕/收藏排序） |
| `bili_list` | 只读观看历史`history`、稍后再看`toview`、收藏夹`fav`、UP投稿`user`、关注动态`feed`、全站热门`popular`、分区榜`rank`及本地知识库`vault`（支持`sort="compare"`/`"semantic"`） |
| `bili_doctor` | WBI+扫码双通道连通性、Clash TUN/海外代理分流诊断、账号档案、FFmpeg、知识库与离线ASR硬件体检 |

---

## 隐私、安全与开源共治

- **100%只读与纯本机隐私**：登录凭证仅保存在本机`~/.agy-bili/login-state.json`（自动收紧当前用户读写权限），认证Cookie严格锁定`.bilibili.com`作用域（绝不传入FFmpeg命令行、短链跳转或站外域名），MCP导笔记目录受限于`~/.agy-bili/notes`（可通过`AGY_BILI_EXPORT_ROOTS`扩展白名单），跨机知识库备份包严格剔除一切Cookie与凭证文件；绝不包含任何写操作，绝不绕过DRM、付费墙或验证码（低核机型可通过`AGY_BILI_FFMPEG_CONCURRENCY=1..8`调节抽帧并发）。详见[SECURITY.md](SECURITY.md)与[CHANGELOG.md](CHANGELOG.md)。
- **全自动额度/内存/延迟门禁**：每次改版与CI均强制通过`python scripts/release_check.py`。欢迎阅读[CONTRIBUTING.md](CONTRIBUTING.md)参与共建。

[![agy-bili MCP server](https://glama.ai/mcp/servers/HFZL4444/agy-bili/badges/card.svg)](https://glama.ai/mcp/servers/HFZL4444/agy-bili)

## 开源许可

基于[MIT License](LICENSE)免费开源发布。
