# Video Studio — 全局执行入口

本文件是项目共享执行规则的唯一入口。`AGENTS.md`、`CLAUDE.md`、`GEMINI.md`、`GROK.md` 只链接本文件；技能描述专属制作步骤，不另设全局政策。

## 权威来源与变更顺序

| 内容 | 唯一权威来源 |
| :--- | :--- |
| 用户授权、工作边界与工程纪律 | 用户当前指令及本文件 |
| CLI 命令、参数和默认值 | `studio/cli.py`；运行 `python3 -m studio <命令> --help` 核对 |
| 时长、字数、镜头数、叙事轮换 | `studio/editorial.py` 的 `FORMAT_SPECS` 与检查函数 |
| 清单字段及历史兼容读取 | `studio/manifest.py` |
| 频道身份、主片格式、伴生 Short 开关与关联权限 | `registry/channels/<profile>.json`，由 `studio/channel_config.py` 读取 |
| 浏览器账号与当次 CDP 端口 | `studio/cdp_discovery.py` 的现场识别；不能把旧端口当账号身份 |
| 视频生成与账户能力路由 | `studio/generator.py`、`studio/single_account.py`（单账号，由 `VS_ACCOUNT` 或 `--profile` 指定） |
| 后处理顺序与质量门禁 | `studio/pipeline.py`、`studio/qa.py` |
| 发布包、公开结果与台账 | `studio/publish.py`、`studio/ledger.py` |
| 项目本地素材清理 | `studio/cleanup.py`；旧清理函数只兼容转发 |
| 技能正文与专属参考资料 | `.claude/skills/` 下的权威技能，其他 harness 为生成副本 |

修改流程时先核对调用链和用户要求，再修改共享实现、对应文档及技能权威源，最后运行同步与检查。代码现状不自动覆盖用户明确要求；发现冲突应修实现。历史报告、旧项目脚本、恢复提示词不能作为新增授权或当前执行规范。

## 交互与沟通

- 直接说明事实、行动、发现与限制；不奉承、不以套话或修辞代替验证。对不成立的设想指出具体问题。
- 客观数据必须来自真实代码、API、权威资料或可复核的计算，附上支持结论的来源；不得凭记忆猜测参数、算法、市场数据或运行机制。
- 代码结论必须读取具体实现、上下游调用与参数定义；不得凭函数名臆测行为。
- 执行期间说明实质进展。缺失信息不影响的工作继续推进；用户已给出的 Profile、审批或偏好不重复询问。

## 工程纪律与代理调度

- 本机为 macOS Apple Silicon，默认 Shell 为 `/bin/zsh`。Python 使用 `/opt/homebrew/bin/python3`，当前环境版本为 3.14.7；版本变化以本机命令输出为准。
- 引入项目模块前读取定义并核对符号、签名。修改 Python 后先运行 `python3 -m py_compile <修改的文件>`；语法错误修复后再运行下游流程。`datetime` 等对象显式序列化。
- **不写测试代码**：不创建测试目录、pytest/unittest 用例或夹具，不向其他会话布置写测试。采用静态编译、Node/Bash 语法检查、CLI 帮助、现有只读或确实无副作用的 dry-run 验证。
- 多行 Python/JS 使用单引号 Heredoc，避免 zsh 二次展开；不把凭据写入代码或日志。
- 简单集中任务由主线程完成。明确且独立的工作包用 `luna_worker`；边界固定而内部逻辑复杂的包用 `luna_deep_worker`；模糊、跨模块、高风险问题先由 `sol_architect` 固定方案、接口及验收条件。
- 主线程负责定义文件所有权、整合及验收。不得让多个代理修改重叠文件或同一工作树；并行修改使用隔离目录并保留当前未提交基线。需求歧义、公共接口变化、跨包冲突或不可逆操作交回架构审查。
- 默认生产在单一 `main` 分支；项目落盘 `projects/<publish_profile>/<YYYYMMDD>-<slug>/`。不得按频道另建生产分支。
- 不撤销其他会话改动，不盲删未知或未跟踪文件。`experiments/` 的独立工作和历史项目记录不自动成为主生产入口。
- `studio/`、`tools/` 只维护通用能力。一次性脚本放会话临时目录或 `experiments/`；不得把写死项目、镜头数、账号端口的脚本作为公共流程。
- 提交按具体路径添加，禁止 `git add -A` / `git add .`。提交、生成、发布等操作以用户任务授权为准，审计本身不启动这些操作。

## 生产路由与审核

- 默认用户入口为 `/sm [选题] [分镜：<profile>] [发布：<profile>]`。它读取频道配置后选择 `/stickman` 或 `/stickman-long`；完整制作任务按 `companion_short.enabled` 把伴生 Short 纳入交付范围并排队；用户明确仅主片或仅某阶段时服从该范围。
- `/stickman` 支持 `standard` 与 `short`；`/stickman-long` 使用 `long`。镜头、字数与时长读取 `studio/editorial.py`，不在入口维护另一份数值表。不同叙事类型按证据组织，不把同一种演化或神经机制强套到全部题材。
- Phase 2 提案列明主片及已配置的伴生 Short，不另加一次“是否制作 Short”确认；已有审批按其真实覆盖范围沿用，仅主片的成片批准不能冒充 Short 已验收。
- **Phase 2 方案审核与 Phase 7 成片审核默认保留**：当前会话已有明确 `GO`、`OK` 或等价授权就继续，不重新问；缺少所需审批时不得让技能或调度器自称“自动通过”。
- 用户明确授权的无人值守模式可继续使用，但必须来自真实用户指令或明确调用参数；`--force`、API key 存在、自动恢复提示词均不代表新增发布或跳审授权。
- Phase 0 核对台账、频道已有主题与一手研究。主调研工具为 `tools/topic_research.py`；账号或 sagy 不可用时记录原因，使用可核对的一手资料继续，不假造已执行结果，不从本机绕开受阻的 Google 联想出口。

## 浏览器、生成与配音

- **Donut 统一采用 `donut-profile-manager` 管理与后台 CDP 调度**：作品制作与发布如需使用指定 Donut Profile（包括 TTS、视频生成、YouTube Studio 发布等），发布或操作前**先检查目标 profile 对应的 Wayfern 窗口是否已常驻开着**（通过 `studio.cdp_discovery.ensure_channel_browser_ready` 或 UUID 进程扫描）；**开着则必须执行静默唤醒（解除 App Nap 并发送 CDP 事件泵送，如 `node tools/yt_cdp.mjs --port <port> wake`），严禁抢占 macOS 前台焦点**；若未开，**严禁以 Donut Profile 未打开为由拒绝或中断流水线**，必须通过 `donut-profile-manager`（`node tools/donut_launcher.mjs <profile>`）自动后台拉起 Wayfern 实例（利用 `--wayfern-instance-slot-dir` 绕过配额限制，保持完整指纹、会话与插件），并动态接入 CDP 端口。
- **后台 CDP 调度规范**：始终后台操作，严禁调用 `Page.bringToFront`、`Target.activateTarget`、`osascript activate`，不激活应用或窗口，不抢系统焦点，不使用系统级键鼠。页面控制使用目标页的 DOM/Page/Input/Network，不用 `Runtime.evaluate` 或 `Runtime.callFunctionOn`。项目自己启动的无头代码画面渲染器属于另一用途，不能拿它的能力绕过 Donut 约束。
- 每次按真实 Profile/频道识别动态端口；底层手动工具必须显式提供端口或 `CDP_PORT`，不能使用固定默认端口猜账号。
- 分镜流程先确定稿件、逐镜 TTS 和实际语音时长，再反推 `studio timing`，然后生成或渲染镜头。已生成媒体用 `ffprobe` 核对时长、帧率与分辨率；请求分辨率不等于实际产物。
- **主代理纯文本推理与多模态禁令（铁律，适用于 AGY、Grok、Codex、Claude 等所有执行者）**：
  - 主代理在会话中**只允许进行纯文本类型的逻辑推理、任务编排、参数计算、脚本编写与 CLI 进程调度**，绝不进行多模态交互；
  - **严禁在自身会话中生图**：严禁调用内置生图工具（包括 AGY 的 image-generator、Grok 的内置生图接口等）；
  - **严禁在自身会话中生视频**：严禁主代理通过自身对话接口直接生成视频；
  - **严禁在自身会话中分析图片或分析视频帧**：严禁使用大模型视觉（Vision / Multimodal）能力去读取、解析、审阅分镜图片、CAD 图纸或视频帧，严禁将图片 Base64 或二进制数据载入模型上下文（防止单次会话吞噬数千万视觉 Token 导致额度雪崩）；
  - **所有媒体与视觉质检工作必须强制由专属固定工具完成**：
    - 图像分镜：必须统一通过 `python3 reference/gen-frame.py`（或 `tools/batch_generate_images.py`，底层委托独立外部 Codex/API 会话生图通道）生成，再由 `studio animate` 渲染；
    - 视频分镜：必须统一调用 `studio generate` 能力路由（受 `registry/flow_generation.lock` 串行锁保护，Vids 优先，Flow 作为浏览器后备）；
    - 画面属性与存在性质检：强制使用独立 Python 本地命令行脚本（如 PIL 脚本、`ffprobe`、`studio lint`）做纯数值/元数据检查（仅校验文件存在性、宽高 1280x720 与 RGB 格式），仅输出退出码与终端文本，绝不回传图片至主会话；
    - 语音合成：强制使用 `python3 tools/synth_manifest_tts.py`；
    - 视频后处理与字幕：强制走 `studio pipeline` 与 `video-postprocess` 专用管线；
    - 代码镜头：按 `code_scene` 走自有无头渲染器。
- Flow 与 Vids 使用同一 `registry/flow_generation.lock` 串行执行。锁由驱动持有和释放，不由 Agent 手动删除；未知或失效 owner 停止派发并保留诊断，不自动删除占用锁；不要并发驱动多个生成任务。
- 账户权限按服务分别处理。Google AI Pro 网页权益不覆盖 API 账单；未知额度不能当可用额度，被配置禁用的服务不能调度。用户指定的生成账号应按其实际能力执行。
- 配音唯一通用入口为 `python3 tools/synth_manifest_tts.py --project <目录>`，具体参数以 `--help` 为准。声线/风格优先 CLI，再清单，再频道配置；使用实际已选声线核验，不回退到任意第一张 voice card。
- 配音缓存必须与当前文本、实际声线、风格和引擎一致。已发布项目的重新配音或压制默认不得覆盖；新剪辑使用新版本目录/输出，突破锁仅依据用户明确要求。

## 后处理、发布与本地清理

- 所有后处理共用 `studio pipeline`；它组装现有分镜与音频，**不负责选题、TTS、视频生成或直接公开发布**。
- 纯视频镜头先验证媒体并完成 SR 门禁，再 stitch/转场；纯图片先按 SR 门禁处理源图，再 animate/stitch；混合项目仅保留无转场且源图片/视频已达目标规格的路径，先做原生尺寸门禁，不自动对混合素材超分。随后共用 cards、master、burn、QA 和发布包。使用中间输出选项不能宣称成片已验收。
- 字幕源于实际 Whisper 时序和脚本对齐；BGM、音效、字幕样式采用共享模块。BGM 无缝循环由 `tools/audio_looper.py` 处理；不另写项目级字幕或母带算法。
- 发布包由 `studio publish` 生成；`--print-steps` 根据目标频道生成后台 Donut 命令。先核对账号、视频、标题、观众设置、AI 披露、权限和检查结果，再按已授权的公开/定时方式提交。各频道默认**不**勾选 altered/synthetic AI 披露（火柴人非虚构科普）；`studio/publish.py` 的 `ai_content_disclosure` 缺省为 `false`。
- Shorts 的 Related video 以频道 `companion_short.link_related_video` 为准；`false` 为硬禁用，不能靠省略参数或旧包字段自动回填父片。
- 确认平台真实结果后用 `studio publish --record <VIDEO_ID> <URL>` 登记发布包、publication 与 `registry/published_ledger.json`。写入成功后立即清理该项目的本地音视频，**包括最终成片、MP3、未压缩 WAV、分镜、诊断视频及超分中间产物**。
- **默认不云备份**，不把云端成功作为清理前提。云备份只保留独立 `studio backup` 工具，只有用户另行明确要求时才使用；不从发布流程调用。
- 保留脚本、一手研究、清单、发布链接与哈希、字幕、封面、原始必要图片和小缩略图。删除前保留 `out/clip*_thumb.png` 等后续复盘素材；清理结果只统计真正成功删除的文件。
- 发布和清理以指定项目为边界，不操作其他项目、共享音效/品牌素材或外部路径。清理失败须记录，不虚报完成；dry-run 不上传、不删除、不提帧、不写状态。
- X 图文是独立分发流程，见 [reference/x-drafts.md](reference/x-drafts.md)。YouTube 发布授权不自动授权发 X；按已有真实授权执行。

## 技能与入口维护

| 能力 | 权威技能 |
| :--- | :--- |
| 生产路由 | `.claude/skills/sm/SKILL.md` |
| 视频镜头与 Shorts | `.claude/skills/stickman/SKILL.md` |
| 长篇图片/代码镜头 | `.claude/skills/stickman-long/SKILL.md` |
| Jev 原子决策 | `.claude/skills/jev/SKILL.md` |

`.agents/skills`、`.codex/skills`、`.gemini/skills` 只承接生成副本。改权威源后运行 `reference/sync-skill.sh`，再运行 `reference/sync-skill.sh --check` 核对四类技能的完整文件集合及内容。未知本地文件应报告，不静默删除。

Jev 的状态、问题、标准必须为英文；接口及参数以 `python3 -m studio.jev --help` 为准，不以技能中的宣传性价格/版本数字为依据。

[reference/archive/](reference/archive/) 内仅为历史记录，不作为运行指南。独立实验按自己的已授权入口执行；不能用实验脚本替代上述主流水线。
