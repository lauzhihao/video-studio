# 代码镜头（code_scene）：把数量关系画准

旁白在讲数量关系时，这一镜不生图，改用代码画：柱子高度、曲线斜率、刻度位置都按真实数字算出来，每个数字在旁白念到它的那一刻出现。实现在 `studio/code_scene.py`（校验、时间、调度）、`studio/code_scene_render.mjs`（无头 Chrome 渲染）、`studio/assets/code_scenes/`（模板）。

## 1. 什么时候用

用：这一镜的旁白在讲下面四种关系之一，而且观众需要看出「差多少、涨多快、偏了多少」。

| 关系 | 模板 | 例子（已发布各期的原句） |
|---|---|---|
| 两到四组数比大小 | `compare` | 68% 愿意开车 vs 29%；Alex $440,000 vs Jordan $340,000；猜的不到 10% vs 真实值 |
| 一群人里有多少 | `proportion` | over 54% chose the Michigan trip；over 95% denied it |
| 随时间涨或跌 | `growth` | 每 9 年翻倍 $20,000 → $160,000；神奇便士第 25/28/30 天；3% 通胀 24 年吃掉一半 |
| 锚把估计拉过去 | `number_line` | 转盘停 10 → 猜 25%，停 65 → 猜 45%；挂牌 $65,900 / $83,900 → 估价 $67,811 / $75,190 |

不用：
- 只提到一个年份、人名、单个金额，没有比较或变化（"In 1975, ..."、"a $10 million contract"）。
- 情绪、场景、比喻、实验过程的镜头，照旧生图。
- 生图画不准的正是比例：复利那期第 41 镜讲「每 9 年翻倍」，生图画成四级等高台阶，看起来是线性增长。凡是比例、斜率本身就是信息的镜头，都用代码镜头。

分镜数量遵循频道配置和 `studio/editorial.py`。避免连续放置代码镜头，通常在它们之间安排叙事或图像镜头，除非内容节奏明确需要连续的数据展示。

## 2. 写法

镜头仍是 `asset_type: "image"`，加一个 `code_scene` 对象：

```json
{
  "id": 42,
  "asset_type": "image",
  "vo_en": "By year 9, you have $20,000. At year 18, it hits $40,000. Then year 27 brings $80,000. And year 36 reaches $160,000. Each step matches all previous steps combined.",
  "text_stamp": "Exponential in Linear Chunks",
  "image_file": "assets/code/scene_42.png",
  "cue_start": 42, "cue_end": 42,
  "transition_out": {"type": "fade", "duration_sec": 0.4},
  "code_scene": {
    "template": "growth",
    "title": "doubling every 9 years",
    "style": "bars",
    "stack": true,
    "points": [
      {"x": 0,  "value": 10000,  "display": "$10,000",  "label": "start"},
      {"x": 9,  "value": 20000,  "display": "$20,000",  "label": "year 9",  "at": "$20,000",  "label_at": "year 9"},
      {"x": 18, "value": 40000,  "display": "$40,000",  "label": "year 18", "at": "$40,000",  "label_at": "year 18"},
      {"x": 27, "value": 80000,  "display": "$80,000",  "label": "year 27", "at": "$80,000",  "label_at": "year 27"},
      {"x": 36, "value": 160000, "display": "$160,000", "label": "year 36", "at": "$160,000", "label_at": "year 36"}
    ],
    "note": {"text": "= all previous\nsteps combined", "at": "Each step matches"}
  }
}
```

规则：
- `image_file` 写 `assets/code/scene_XX.png`：渲染时自动写出的封面帧，X 复盘取图会用到。`prompt` 可以留空，`motion` 不用填（代码镜头自带缓慢推近）。
- `at`：这一镜 `vo_en` 里的原词短语，和 `clips[].sfx` 的写法一样，数字在念到这个短语时出现。同一短语出现两次写 `"短语#2"`；也可以写 `"start"` 或从镜头开头算的秒数。没写 `at` 的元素按顺序在开头依次出现。
- `display`：屏幕上显示的字，和旁白里的写法一字不差（`$20,000`、`68%`、`less than 10%`）。旁白里没说过的数字会被 `studio code-scene` 报出来。不带数字也可以（`true value`）。
- `value`：画图用的数，决定长短高低，必须就是 display 那个数（display `$20,000` → value `20000`，`68%` → `68`）。
- `tone`：`good`（绿）、`bad`（红）、`warn`（琥珀）、`ink`（黑），用来标出对照里的那一方。
- 文字要短：`title` 一行、6 个词以内；类别标签 4 个词以内。模板会自动缩字、换行，但字越少越清楚。

## 3. 四个模板

`python3 -m studio code-scene --templates` 打印全部参数。

### compare：2–4 根柱子

开场就显示类别名和虚线空位，每根柱子在念到它的数字时长出来。`delta` 在两根柱子之间画一条带说明的弧线箭头。

```json
{"template": "compare", "title": "Alex vs Jordan at age 60",
 "items": [
   {"label": "Alex, paid $30,000",   "value": 440000, "display": "$440,000", "tone": "good", "at": "$440,000"},
   {"label": "Jordan, paid $90,000", "value": 340000, "display": "$340,000", "at": "$340,000"}],
 "delta": {"from": 1, "to": 0, "label": "10 extra years of growth", "at": "10 extra years"}}
```

百分比对比写 `"scale_max": 100`，柱高按 0–100 算。

### proportion：一群人里有多少

大号百分数，加 20 个小人（每个 5%）或 100 个点（`"icon": "dot"`，每个 1%）按比例填色。可以放 1 组或左右 2 组。小人按 5% 取整（54% 画 11 个），要画精确比例就用点阵。

```json
{"template": "proportion", "title": "Would you pick the worse trip?",
 "groups": [{"value": 54, "display": "54%", "label": "chose the $100 Michigan trip", "tone": "bad", "at": "54%"}]}
```

### growth：随时间变化

- `"style": "bars"`：每个时间点一根柱子。`"stack": true` 时（数值不能减少），每根新柱子 = 上一根整根滑过来，再把新增部分用强调色落在上面，「每一步等于之前所有步之和」一眼就能看出来。
- `"style": "line"`：曲线在念到每个点时正好到达这个点。点之间默认按指数插值（`"curve": "exponential"`，要求全部 > 0），线性变化写 `"curve": "linear"`。
- `baseline`：一条灰色虚线对照（比如「手提箱 $1,000,000」、线性直觉的估计）。
- `note`：给某个点加括注（默认最后一个点）。

```json
{"template": "growth", "title": "the magic penny", "style": "line", "curve": "exponential",
 "points": [
   {"x": 1,  "value": 0.01,       "display": "a penny",    "label": "day 1"},
   {"x": 10, "value": 5.12,       "display": "$5.12",      "label": "day 10"},
   {"x": 20, "value": 5242.88,    "display": "$5,242",     "label": "day 20"},
   {"x": 25, "value": 167772.16,  "display": "$160,000",   "label": "day 25", "at": "$160,000",   "label_at": "day 25"},
   {"x": 28, "value": 1342177.28, "display": "$1,342,177", "label": "day 28", "at": "$1,342,177", "label_at": "day 28"},
   {"x": 30, "value": 5368709.12, "display": "$5,368,709", "label": "day 30", "at": "$5,368,709", "label_at": "day 30"}],
 "baseline": {"label": "the suitcase: $1,000,000", "points": [{"x": 1, "value": 1000000}, {"x": 30, "value": 1000000}],
              "at": "curve goes vertical"}}
```

### number_line：锚和估计

一条或两条共用刻度的数轴。`anchor` 是插在线上方的红旗，`estimate` 是线下方的绿色标记，同一行里有锚也有估计时，自动画一条琥珀色弧线从锚指向估计。

```json
{"template": "number_line", "title": "A toy wheel moved the guesses",
 "min": 0, "max": 100, "min_display": "0%", "max_display": "100%",
 "rows": [{"label": "wheel stopped on 10"}, {"label": "wheel stopped on 65"}],
 "markers": [
   {"row": 0, "value": 10, "display": "10",  "kind": "anchor",   "at": "stop on 10"},
   {"row": 0, "value": 25, "display": "25%", "kind": "estimate", "label": "median guess", "at": "25%"},
   {"row": 1, "value": 65, "display": "65",  "kind": "anchor",   "at": "on 65"},
   {"row": 1, "value": 45, "display": "45%", "kind": "estimate", "label": "median guess", "at": "45%"}]}
```

## 4. 检查、审片、渲染

1. 写完分镜：`python3 -m studio code-scene projects/<slug>`。它会校验参数，列出每个 `at` 解析到的秒数和时间来源，并报出旁白里没说过的数字。有 `[x]` 就改，全部 ok 再往下走。
2. 时间来源显示 `estimate` 时，说明还没有 `whisper_words.json`，数字只能按字母数估时间。先跑 Whisper：
   ```bash
   python3 tools/remote_whisper.py projects/<slug>/voiceover.mp3 --out projects/<slug>/whisper_words.json
   ```
   Whisper 只依赖定稿旁白，所以有代码镜头的项目在 Phase 4 之前就跑，不用等到 Phase 7。
3. 出审片联系表：`python3 -m studio code-scene projects/<slug> --stills`，每镜写出 `out/code_scenes/scene_XX_sheet.jpg`（开场、每个节拍后 0.6 秒、结尾各一帧）。把路径列给 Operator 看，Agent 不自己点评画面。
4. 渲染：照常跑 `python3 -m studio animate projects/<slug>`，代码镜头和图片镜头一起出片，输出同名 `clips/clip{N}.mp4`。检查实际渲染文件的分辨率、帧率和时长；不要从模板或请求参数推断输出规格。按当前 `studio sr` 门禁对测得尺寸决定是否处理；当前生图与超分流程会跳过代码镜头。
5. 环境：本机要有 Node ≥ 22 和 Google Chrome（其他路径用 `STUDIO_CHROME` 指定）。4 路并行时，4 个代码镜头约 2 分钟渲完（2026-09-28 实测）。

## 5. 画面约束（模板已处理，写参数时别绕开）

- 代码镜头的字幕安全带由 `studio/code_scene.py` 的 `SUBTITLE_BAND_TOP_RATIO` 控制；不要复制旧的固定像素行号。其它字幕样式按 `tools/subtitle_styles.py` 和输出尺寸处理。
- 纸色自动取自前后相邻的生图镜头，切换时不跳色。要统一指定就在 manifest 顶层写 `"code_style": {"paper": "#F6EFDD"}`。
- 字体是 Patrick Hand（OFL，随仓库打包），接近生图里的手写字。
