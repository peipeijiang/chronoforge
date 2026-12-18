**简体中文** · [English](README.en.md)

<p align="center"><img src="assets/logo.svg" width="108" alt="ChronoForge 清爽几何标志"></p>
<h1 align="center">ChronoForge</h1>

<p align="center"><strong>按原片节奏换品，按时间码重拍。</strong></p>

<p align="center">
  <a href="https://github.com/peipeijiang/chronoforge/actions/workflows/validate.yml"><img src="https://img.shields.io/github/actions/workflow/status/peipeijiang/chronoforge/validate.yml?branch=main&style=for-the-badge&label=timeline%20CI" alt="Timeline CI"></a>
  <a href="https://www.python.org/downloads/"><img src="https://img.shields.io/badge/Python-3.10%20%7C%203.12-2a67c0?style=for-the-badge" alt="Python 3.10 and 3.12"></a>
  <a href="SKILL.md"><img src="https://img.shields.io/badge/Codex-Skill-007f80?style=for-the-badge" alt="Codex Skill"></a>
  <a href="README.en.md"><img src="https://img.shields.io/badge/docs-ZH%20%2F%20EN-ddf7f2?style=for-the-badge&labelColor=007f80" alt="中文与 English 文档"></a>
</p>

给 Codex 一条参考片和一组商品实拍。ChronoForge 沿用原片的动作节奏，把人物、商品、场景和口播换成目标市场版本；每段都有时间码，返工不必重拍整条片。

> 用 `$chronoforge` 把这条 48 秒的随行杯广告改成墨西哥西语版：换成我上传的杯子，保留开头提问和中间 1.2 秒杯盖特写。

**[快速开始](#快速开始) · [看 48 秒流程](#48-秒示例) · [复制示例计划](examples/48s.json)**

## 四个核心机制

<picture>
  <source media="(max-width: 640px)" srcset="assets/readme/features-1.mobile.svg">
  <img src="assets/readme/features-1.svg" width="100%" alt="拆镜换品：按动作、口播和场景切点拆分，绑定真实商品和参考素材，输出可独立返工的时间段。">
</picture>

<picture>
  <source media="(max-width: 640px)" srcset="assets/readme/features-2.mobile.svg">
  <img src="assets/readme/features-2.svg" width="100%" alt="原生对白：转写原语和词级时码，保留现场声，按角色锚定人声，在后期对齐字幕。">
</picture>

<picture>
  <source media="(max-width: 640px)" srcset="assets/readme/features-3.mobile.svg">
  <img src="assets/readme/features-3.svg" width="100%" alt="批量预审：统一检查模型、参考、价格、预算、并发和指纹，确认整批范围后才允许付费执行。">
</picture>

<picture>
  <source media="(max-width: 640px)" srcset="assets/readme/features-4.mobile.svg">
  <img src="assets/readme/features-4.svg" width="100%" alt="局部返工：按请求指纹和依赖复用缓存，字幕和音量在本地重剪，失败时保留上一版合格成片。">
</picture>

## 48 秒示例

一个镜头可以只有 1.2 秒，一个生成段可以容纳相邻镜头。`examples/48s.json` 使用原片绝对时间的 `end`；每段提示词从该段第 0 秒计时。默认视频模型为 `MiniMax-H3`，运行器按 JSON 选择模型和分辨率；本地 FFmpeg 负责占位片、后期和对照。

```json
{
  "end": 24,
  "prompt": "0–1.2秒特写杯盖，随后切回中景，食指轻敲盖面。"
}
```

```mermaid
flowchart TD
  A[参考片 + 商品实拍] --> B[B · 转写与角色绑定<br/>Whisper 可选 / 本地证据]
  B --> C[A · 批量预审<br/>scripts/remake.py + policy.json]
  C --> D{用户确认整批指纹}
  D -->|否| C
  D -->|是| E[D · 付费执行<br/>Gate + MiniMax-H3 / 其他已配置模型]
  E --> F[C · 分段声音核验<br/>实际试听 + 机器证据]
  F -->|fail / unknown| G[停止发布，修复或重审]
  F -->|pass| H[F · 本地重剪<br/>FFmpeg / libass]
  H --> I[G · 成片对照<br/>切点、字幕、商品、音画]
  I -->|通过| J[每片一个合格 MP4]
  I -->|未通过| G
```

| 阶段 | 实际入口 | 产物 | 放行条件 |
| --- | --- | --- | --- |
| A 预审 | `scripts/remake.py --policy` | 新的预审 JSON | 错误、价格、预算、参考和范围明确 |
| B 原语 | `--transcribe`、`--sample` | 语音草稿与样本 | 复听后补齐角色、语言、音频证据 |
| C 核验 | `--review` | 分段/全片 QC 记录 | 实际试听为 `pass`；`fail`/`unknown` 阻断 |
| D 执行 | `--run --approve` | 分段视频、补图或配乐 | 用户确认已审指纹；凭据和策略已核对 |
| E 模板 | `--template`、`--apply` | 新计划 JSON | 重新绑定素材、身份和台词并预审 |
| F 重剪 | `--recut` | 本地成片与 edit 清单 | 锁定素材完整，字幕/音量修改通过核验 |
| G 对照 | `--compare` | 对照 JSON 与切点帧 | 人工检查商品、硬字幕、口型、音乐遮挡 |

预审、转写、模板、重剪和对照均可离线完成；只有 D 会向已授权供应商提交请求。失败不会自动付费重试。

## 快速开始

macOS/Linux、Python 3.10+、本地 `ffmpeg` / `ffprobe`（H.264、AAC）即可运行基础流程；字幕需要 `libass` 和字体。供应商执行额外使用 `requests`；本地转写需要 `openai-whisper`、`torch`、`numpy` 和已下载的 `large-v3-turbo.pt`。项目不自动下载依赖或权重。

下面的命令在技能根目录创建 48 秒纯色占位片，只做离线预审，不联网、不上传、不会产生付费请求：

```bash
D=$(mktemp -d)
cp examples/48s.json "$D/film.json"
ffmpeg -v error -n -f lavfi -i color=s=360x640:r=30:d=48 -c:v libx264 "$D/reference.mp4"
python3 -B scripts/remake.py "$D/film.json" --report "$D/review.json"
python3 -B -m unittest discover -s tests -p 'test_integration*'
```

预审返回 0 只表示计划完成检查，不表示可以执行。检查 `errors`、`blockers`、`warnings`、`requests`、`totals` 和 `scope`；示例策略的价格是虚构值，不能当报价。

安装时保留完整技能目录，不要只复制入口脚本。将旧命令 `python3 remake.py ...` 改为 `python3 -B scripts/remake.py ...`。在其他目录运行时，将 `CF` 设为技能根目录的绝对路径，使用 `python3 -B "$CF/scripts/remake.py" --help`。模块改从 `scripts.gate`、`scripts.speech`、`scripts.edit` 或 `scripts.legacy` 导入，不再使用 `cf_*` 名称。

### 付费执行（需额外确认）

只有用户确认预审报告的完整范围，并以报告中的指纹填入 `APPROVED` 后，才运行：

```bash
python3 -B scripts/remake.py --run --approve "$APPROVED" --policy policy.json --workers 4 film1.json film2.json
```

执行前核对当前账户价格、计费单位、服务上限、并发和素材去向。`METASO_API_KEY` 仅在已授权供应商执行环境中使用；补图或配乐还可能需要 `UPDRAMA_API_KEY` 或 `LK888_API_KEY`。不要把凭据、账单或报告提交到仓库。

## 常用操作

```bash
# 查看原片语言和词级时码；可选本地 OCR 证据
python3 -B scripts/remake.py --transcribe original.mp4 --language zh --subtitles ocr.json --out speech.json

# 导出 2–15 秒的单人音色样本
python3 -B scripts/remake.py --sample isolated.wav --start 1 --end 6 --out host.wav

# 只重审发生变化的请求
python3 -B scripts/remake.py --policy policy.json --previous batch.json --report revised.json film1.json film2.json

# 记录实际试听结论；不得代签
python3 -B scripts/remake.py --review 1 --decision "$VERDICT" --reviewer "$REVIEWER" --notes "$NOTES" film1.json
```

## 局部返工与恢复

- 改一个动作：递增该段 `revision`，只重做该段及其依赖，再合成全片。
- 改字幕、贴纸、音量或本地配乐：保留锁定素材，使用 `--recut`；无需重新生成。
- 任务状态不明：先核对供应商记录，再用 `--reconcile` 登记 `known`、`charged` 或 `refunded`；登记不是新授权。
- 限流、供应商失败或 QC 失败：停止，不自动发起新的付费尝试；保留上一版合格成片。
- 旧项目：v4 使用 `--import-jobs` 做只读清点；已有完整新缓存使用 `--adopt-cache`。迁移目标必须是旧项目外的新目录，旧库保持原样。

```bash
python3 -B scripts/remake.py --recut film1.json
python3 -B scripts/remake.py --compare film1.json
python3 -B scripts/remake.py --template film1.json --out structure.json
python3 -B scripts/remake.py --apply structure.json bindings.json --out next.json
```

## 模型、边界与完整说明

| 模型 ID | 默认分辨率 | 每段参考图上限 |
| --- | --- | --- |
| `MiniMax-H3` | `768P` | 9 |
| `happywan` | `720p` | 50 |
| `seedance-2.0` / `-mini` / `-fast` | `720p` | 9 |
| `seedance-2.5` | `720p` | 30 |

每段最多 15 秒，视频请求体上限 64 MiB。完整的 A–G 参数、字幕规则、音频证据、迁移约束和失败边界见 [SKILL.md](SKILL.md)；结构化计划见 [examples/48s.json](examples/48s.json)、[examples/dialogue.json](examples/dialogue.json) 和 [examples/policy.json](examples/policy.json)。

## 验证与限制

GitHub Actions 在 Python 3.10 和 3.12 上运行基础编译、FFmpeg 占位片和示例预审；本地完整回归可运行：

```bash
python3 -B -m unittest discover -s tests
```

模型对商品真实性、角色音色、口型、字幕残留和音乐相似度不能只靠机器判断；这些项目必须人工实看实听。仓库当前未声明开源许可证，因此不提供许可证徽章或授权承诺。
