# 转场音效素材库

2026-09-24 下载，共 113 个原始音效。两套来源均在作者发布页标注 CC0；未自行合成音效。下载包、原始音频、授权说明和 SHA-256 清单保存在本目录。

| 素材包 | 作者 | 数量 | 来源 |
| --- | --- | --- | --- |
| Swishes Sound Pack | artisticdude | 13 个 WAV | [OpenGameArt](https://opengameart.org/content/swishes-sound-pack) |
| Interface Sounds | Kenney | 100 个 OGG | [Kenney](https://kenney.nl/assets/interface-sounds) |

Swishes 作者在来源页评论说明使用摄像机录音、衣架和木棍制作声音。Kenney 包含点击、弹出、收拢、数字故障等声音。

CC0 允许复制、修改及商用，无需事先请求许可；参见 [CC0 说明](https://creativecommons.org/publicdomain/zero/1.0/)。来源、作者和授权仍留档，便于复核。

## 已暂停的试听声音

| 流水线名称 | 原始文件 | 建议用途 |
| --- | --- | --- |
| `whoosh` | `swishes/swishes/swish-9.wav` | 滑动、擦除、覆盖、方向切换 |
| `pop` | `kenney-interface/Audio/maximize_003.ogg` | 开合、挤压、推进揭示 |
| `snap` | `kenney-interface/Audio/click_001.ogg` | 短促强调、切片点缀；是点击声，不是 glitch |
| `drop` | `kenney-interface/Audio/drop_004.ogg` | 收束、暗场、落下 |

Operator 已要求这些音效暂不进入正式作品。4 类试听声音已从生产注册表 `assets/sfx/sources.json` 移出，校准信息保存在 `audition-sources.json`；生产只保留原有自制 `ding`。全部 113 个素材、授权记录及已完成样片保留供试听。

不要重新登记为生产音效，也不要把试听的事件计划或音轨复制到正式项目；需 Operator 后续明确重新启用。

## 试听与复核

- `tmp/transition-preview-all-20260924/out/transitions-all-58-preview-sfx.mp4`：58 种转场全量试听，每次换镜配音，仅供选型。
- 同项目的 `out/sfx_events.json`：显式锁定的试听计划，声音峰值对齐视觉转场中点；不要复制到正式视频沿用。
- `catalog.json`：每个原始音频的路径、时长、采样率、声道及 SHA-256，以及两个下载包的原始 URL 和哈希。
- `licenses/`：下载时保存的来源页文本。
- `kenney-interface/License.txt`：原包附带的 CC0 授权说明。

生产注册表移出试听素材后，原 `studio sfx` 重渲命令会跳过这些声音。保留现有试听成片，不为重渲样片恢复全局生产注册。
