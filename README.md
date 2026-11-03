# Video Studio

**简体中文** · [English](#english)

按频道批量制作「火柴人讲解视频」的自动化流水线：选题调研 → 稿件 → 逐镜配音 → 视频/图片分镜 → 后处理 → 质检 → 发布 → 台账。
这是作者两个月实验的完整工程留底，现在以 MIT 协议开源。

> ⚠️ **复盘教训（请先读）**：这套流水线能把一个选题自动跑成成片，但**文案和选题必须有人审**。
> 两个月里最大的失败不是工程问题，而是让模型自己选题、自己写稿、自己通过审核——内容同质化、事实和角度不过关，量再大也没有用。
> 建议保留「方案审核」和「成片审核」两道人工关卡，不要全自动发布。

## 目录结构

| 路径 | 作用 |
|---|---|
| `studio/` | 核心库：清单（manifest）、时序、分镜生成路由、配音后处理、母带响度、字幕、SFX、拼接、质检、发布与台账 |
| `tools/` | 共享工具：选题调研、逐镜 TTS（`synth_manifest_tts.py`）、转写、人声分离、超分辅助、CDP 驱动（YouTube Studio / X）、Donut 启动器、无人值守调度 |
| `stickman-video-director/` | 火柴人分镜导演技能（来自 @CrazyKaomei，MIT，见下方致谢） |
| `.claude/skills/` | 权威技能：`sm`（生产入口）、`stickman`、`stickman-long`、`jev`、`donut-profile-manager`；其他 harness 目录由 `reference/sync-skill.sh` 生成 |
| `assets/sfx/` | CC0 转场音效库及来源/许可说明 |
| `reference/` | 图片/视频生成辅助脚本与审计笔记 |
| `registry.example/` | 私有 `registry/` 的模板：一个匿名化的频道配置 + 模型族配置 |
| `deploy/` | launchd 示例（`*.plist.example`，占位符需自行替换） |
| `AGENT-ENTRY.md` | 给 AI 代理的共享执行规则（`AGENTS.md`/`CLAUDE.md` 等只链接它） |

**不包含**：任何频道数据、账号配置、发布台账、per-video 产物（`projects/`）、抓取的第三方内容、媒体文件、凭据。这些路径已写入 `.gitignore`。

## 哪些部分可复用

- **清单驱动的流水线**：`studio/manifest.py`、`timing.py`、`stitcher.py`、`mastering.py`（R128 响度）、`subtitles.py`、`qa.py`——与具体平台无关。
- **稿件与选题质量门禁**：`script_linter.py`、`editorial.py`、`zh_slop.py`、`tools/slop-guard/`（第三方 MIT）、`tools/topic_research.py`。
- **逐镜 TTS + 实际时长回推时序** 的做法（`tools/synth_manifest_tts.py`）。
- **发布台账与撞题检测**：`studio/ledger.py`。
- **Flow / Vids 分镜思路**：视频镜头走 Google Vids / Flow，图片镜头本地渲染（`studio animate`）。
- 原生 CDP 驱动（只用 DOM/Page/Input/Network 域）的写法可作为参考。

## 运行要求

- macOS（作者环境）或 Linux；Python ≥ 3.11；Node.js ≥ 20；`ffmpeg` / `ffprobe`；可选：`yt-dlp`、`gcloud`。
- `pip install` 所需依赖（按报错补装；`tools/slop-guard/` 有自己的 `pyproject.toml`）。
- 复制 `.env.example` → `.env` 并只填你用到的项；复制 `registry.example/` → `registry/` 并编辑。
- **单账号**：浏览器驱动的步骤只使用一个账号（`VS_ACCOUNT` 或 `--profile`），没有账号池、轮换或备用账号。
- 可选：自建 GPU 机器（Whisper / 超分 / 人声分离，通过 `VS_GPU_HOST` 配置）。

```bash
python3 -m studio --help
python3 tools/synth_manifest_tts.py --help
```

## 致谢

- [@CrazyKaomei](https://x.com/CrazyKaomei) 的 [stickman-video-director](https://github.com/kaomei/stickman-video-director)（MIT）——火柴人分镜技能，本仓库 `stickman-video-director/` 目录与相关技能基于它。
- 大雷（[@AaronYiaazw](https://x.com/AaronYiaazw)）——Flow / Vids 分镜的思路。

## 免责声明

本项目包含对第三方服务（Google Flow / Vids / AI Studio、YouTube Studio、X、Donut/Wayfern 浏览器等）的**浏览器自动化**代码。
这类自动化**可能违反这些服务的使用条款**，可能导致账号受限或被封。`tools/donut_launcher.mjs` 通过标准 Chromium CDP 协议驱动开源的 Donut Browser（其 Wayfern 内核为商业版，请自行遵守其许可）。
使用者自行承担全部风险；作者不提供任何担保，也不鼓励规避平台限制。`--approval-mode unattended` 会让 AI 代理无人值守地执行（含权限跳过参数），请先阅读 `tools/auto_producer.py`。

## License

MIT © 2026 老记号 / lauzhihao。第三方组件见 `LICENSE` 末尾说明。

---

<a name="english"></a>
## English

**Video Studio** is an automated pipeline for per-channel stickman explainer videos: topic research → script → per-shot TTS → video/image storyboard → post-processing → QA → publish → ledger. It is the author's code from a two-month experiment, open-sourced under MIT.

**Post-mortem lesson:** automation is the easy part. *Topics and copy need human review.* Letting a model pick the topic, write the script and approve its own output produced homogeneous, shallow videos at scale. Keep the plan-review and final-review gates human.

**Layout:** `studio/` (core library), `tools/` (research, TTS, ASR, CDP drivers, scheduler), `stickman-video-director/` (storyboard skill by @CrazyKaomei), `.claude/skills/` (authoritative skills), `assets/sfx/` (CC0 SFX), `reference/`, `registry.example/` (anonymized channel config template), `deploy/` (launchd example).

**Reusable:** the manifest-driven timing/stitching/mastering/subtitle/QA modules, the script/topic linters, per-shot TTS with real-duration timing, the publication ledger with collision detection, and the native-CDP driver patterns.

**Setup:** Python ≥ 3.11, Node ≥ 20, ffmpeg/ffprobe. `cp .env.example .env`, `cp -r registry.example registry`, edit. Browser-driven steps use a **single** account (`VS_ACCOUNT` or `--profile`); there is no account pool or rotation. No channel data, ledgers, credentials, scraped content or media are included.

**Credits:** [@CrazyKaomei](https://x.com/CrazyKaomei)'s [stickman-video-director](https://github.com/kaomei/stickman-video-director) (MIT); 大雷 ([@AaronYiaazw](https://x.com/AaronYiaazw)) for the Flow/Vids storyboard idea.

**Disclaimer:** this repo contains browser automation of third-party services (Google Flow/Vids/AI Studio, YouTube Studio, X, the Donut/Wayfern browser). Such automation **may violate those services' terms of use** and can get accounts restricted or banned. `tools/donut_launcher.mjs` drives the open-source Donut Browser over the standard Chromium CDP protocol (its Wayfern engine is commercial; follow its license). **You use it entirely at your own risk.** The unattended mode runs AI agents with permission-bypass flags — read `tools/auto_producer.py` first.

License: MIT.
