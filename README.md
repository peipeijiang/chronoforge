**简体中文** · [English](README.en.md)

<p align="center"><img src="assets/logo.svg" width="108" alt="ChronoForge"></p>
<h1 align="center">ChronoForge</h1>

<p align="center"><strong>按原片节奏换品，按时间码重拍。</strong></p>

<p align="center">
  <a href="https://github.com/peipeijiang/chronoforge/actions/workflows/validate.yml"><img src="https://img.shields.io/github/actions/workflow/status/peipeijiang/chronoforge/validate.yml?branch=main&amp;style=for-the-badge&amp;label=timeline" alt="Timeline CI"></a>
  <a href="https://github.com/peipeijiang/chronoforge/blob/main/.github/workflows/validate.yml"><img src="https://img.shields.io/badge/Python-3.10%20%7C%203.12-245c83?style=for-the-badge" alt="Python 3.10 and 3.12"></a>
  <a href="SKILL.md"><img src="https://img.shields.io/badge/Codex-Skill-167565?style=for-the-badge" alt="Codex Skill"></a>
  <a href="README.en.md"><img src="https://img.shields.io/badge/docs-ZH%20%2F%20EN-96521e?style=for-the-badge" alt="中文 / English"></a>
</p>

给 Codex 一条参考片和一组商品实拍。ChronoForge 沿用原片的镜头节奏，把人物、商品、场景和口播换成适合目标市场的版本。剪辑师可以直接用时间码指出要修的动作。

> 用 `$chronoforge` 把这条 48 秒的随行杯广告改成墨西哥西语版。换成我上传的杯子，保留开头的提问和中间 1.2 秒的杯盖特写。

**[快速开始](#快速开始) · [看第 3 段如何重做](#48-秒案例) · [分镜示例](examples/48s.json)**

## 核心技术

<picture>
  <source media="(max-width: 640px)" srcset="assets/readme/features-1.mobile.svg">
  <img src="assets/readme/features-1.svg" width="100%" alt="语义拆镜 · 沿着动作和口播找切点 · 标出人物与场景变化 · 单列纯商品特写 · 优先在句末切开 / 镜头组合 · 1.2 秒特写也能留在原位 · 把短镜头并入相邻段 · 在提示词中保留切点 · 每段独立提交与修复">
</picture>

<picture>
  <source media="(max-width: 640px)" srcset="assets/readme/features-2.mobile.svg">
  <img src="assets/readme/features-2.svg" width="100%" alt="替换资产 · 实拍决定商品长什么样 · 同款实拍拼接多视图 · 按需补人物与场景 · 复杂交互先合成入景图 / 多模态绑定 · 让每份参考各司其职 · 原片切片提供动作节奏 · 图片约束外观和场景 · 人声样本提供音色">
</picture>

<picture>
  <source media="(max-width: 640px)" srcset="assets/readme/features-3.mobile.svg">
  <img src="assets/readme/features-3.svg" width="100%" alt="音画分离 · 口播和配乐分别处理 · 分离人声并转写台词 · 分析原曲节拍与强弱 · 生成纯音乐并避让口播 / 并发生成 · 视频分段与配乐并行 · 按项目选择视频模型 · 多条视频共享工作线程 · 按时间线顺序合成">
</picture>

<picture>
  <source media="(max-width: 640px)" srcset="assets/readme/features-4.mobile.svg">
  <img src="assets/readme/features-4.svg" width="100%" alt="局部重做 · 只修需要修改的那一段 · 请求内容和版本确定缓存键 · 相同请求复用本地结果 · 改第 3 段就重做第 3 段 / 分层后期 · 改字幕时复用已生成的画面 · FFmpeg 裁切与混音 · Remotion 定时叠字 · 独立调整位置与弹入动画">
</picture>

## 工作流程

Codex 先读懂镜头并写出可编辑的 JSON。执行器把每段的静音视频、图片、音色和提示词组合成一次请求。下图中虚线表示按需执行的步骤。

```mermaid
flowchart TD
    A["原片 + 商品实拍 + 目标市场"] --> B["Codex · 标注切点与台词"]
    B -.-> C["首次缺人物图 · 询问或自动选人"]
    B -.-> D["Demucs + Whisper · 人声与转写"]
    B --> E["Codex · 逐段提示词 JSON"]
    C --> E
    D --> E
    E --> F["Python · 校验时间线"]
    F -.-> G["Image 2.6 · 补图"]
    F --> P["逐段加入无字幕画面要求"]
    G --> P
    P --> H{"视频请求有缓存？"}
    D -.-> I["ReelCue · 分析伴奏"]
    I -.-> J["Suno V6 · 纯音乐"]
    H -->|否| K["秘塔 · H3 / HappyWan / Seedance"]
    K -->|明确失败 · 重试一次| K
    K -->|状态不明| X["停止该段并核对任务"]
    H -->|是| L["合格时长的本地片段"]
    K -->|下载| L
    L --> M["FFmpeg · 顺序拼接与混音"]
    J -.-> M
    M -.-> N["Remotion · 定时叠字"]
    M -->|无需叠字| O["交付一个 MP4"]
    N --> O
    classDef plan fill:#10263d,stroke:#5d9bcc,color:#f5f9ff
    classDef gen fill:#084e49,stroke:#4bc4b1,color:#ffffff
    classDef post fill:#693613,stroke:#e59759,color:#ffffff
    class A,B,C,D,E,F,H,I,P plan
    class G,J,K,L gen
    class X,M,N,O post
```

| 阶段 | 负责方 | 产物 | 进入下一步的条件 |
| --- | --- | --- | --- |
| 读片 | Codex | 切点、动作、台词 | 从头到尾覆盖原片，保留短特写的起止时间 |
| 备图 | Codex、Image 2.6 | 真实多视图、人物与场景图 | 商品只用实拍可见的角度，生成图按用途绑定 |
| 编排 | [remake.py](remake.py) | 分段请求 | 时间线总长与原片相差不超过 0.05 秒，图片数符合模型限制 |
| 生成 | 秘塔、可选 Suno V6 | 片段与配乐缓存 | 所有必要任务均已下载，素材足够长 |
| 合成 | [FFmpeg 调用](media.py)、[Remotion 图层](overlay.jsx) | 同名 MP4 | 按顺序裁切、混音，启用字幕时完成渲染 |

## 复刻方法

一条提示词要同时回答两个问题。**原片中哪些动作必须保留？哪些外观应该替换？** 把每份参考素材的作用写清楚，模型才能区分“照着谁的动作拍”和“镜头里出现谁”。

| 输入 | 在请求里怎么用 | 随行杯示例 |
| --- | --- | --- |
| 原片 | 按时间切片，去掉声音，作为 `reference_video` | 保留举杯、转腕、俯拍和回到中景的时机 |
| 图片 | 按 `refs` 的顺序编号，作为 `reference_image` | 人物图管身份，实拍图管杯盖结构，场景图管光向 |
| 人声 | 用 `voice` 指向 `reference_audio` | 参考说话音色，按墨西哥西语新台词表演 |
| 文字 | 全局 `style` 与分段 `prompt` 合并 | 指定握杯位置、口播重音和特写结束时刻 |

普通复刻首次缺少人物照时，Codex 会询问是否上传，同时提供人物设计方案。「全自动复刻」直接根据原片和市场选人。复杂手持镜头可先用 Image 2.6 制作入景参考，真实商品图仍随段提交。如果只拍到了杯子正面，就调整机位，避免凭空设计背面的开关。

### 硬字幕怎么处理

**默认跟随原片，每条只交付一个 MP4。** 原片有字幕时，Codex 按实际口播把目标语言字幕写入 `overlays`，由 Remotion 在后期渲染。原片没有字幕时，即使有旁白也默认不加字幕。你可以在复刻指令中指定其他做法。

方案 A 直接使用带有原始画面的静音切片。[执行器](remake.py) 在每段提示词开头加入 `CLEAN_FRAME`，要求模型忽略硬字幕、标题和贴纸，自然补全遮挡区域，保留商品标识、按键和真实界面。后期保持全屏构图，避免用边框、留白或大幅裁切遮字。

在一次 C100 墨西哥西语测试中，MiniMax-H3 参考了带中文字幕的前 6.63 秒。抽查 7.29 秒原始输出时，未见中文硬字幕残留。提示词无法保证每段都消除硬字幕，发现残留时会标明时段。

## 48 秒案例

**一个镜头可以短到 1.2 秒，一个生成段可以容纳多个镜头。** 人物或场景变化、转入和转出纯商品画面时先标记切点，口播尽量在句末切。再将短镜头并入相邻段，通常每段 4–10 秒。连续动作可延长到 15 秒，超过 10 秒需在 `reason` 说明原因。

<img src="assets/readme/timeline.svg" width="100%" alt="48 秒分为 6 段，第 3 段从 16 秒到 24 秒。">

[示例时间线](examples/48s.json) 的第 3 段从第 16 秒开始。JSON 的 `end` 使用原片绝对时间，提示词里的动作从本段第 0 秒开始计时。

```json
{
  "end": 24,
  "prompt": "0–1.2秒特写杯盖，随后切回中景，食指轻敲盖面。"
}
```

如果手指挡住了杯盖，改这一段的 `prompt` 即可。想用相同提示词再拍一条，就把该段 `revision` 加 1。脚本用请求内容和版本号计算 SHA-256，按结果查找本地缓存。

| 修改内容 | 重新执行的部分 |
| --- | --- |
| 只改第 3 段的动作 | 生成这一段，再合成全片 |
| 换掉全片共用的商品图 | 使用这张图的所有视频请求 |
| 只改字幕出现的时机 | 复用视频片段，重跑本地后期 |

本地模拟测试将 48 秒拆成 6 段。修改第 3 段后，只新增 **1 次视频请求**，其余 5 段命中缓存，FFmpeg 输出仍为 48 秒。测试使用模拟服务响应，验证范围是请求复用和剪辑时长。商品外观、口型与音色还需要看片判断。

## 快速开始

在 macOS 或 Linux 上准备 Git、Python 3.10+、FFmpeg 和 ffprobe。已有同名目录时先检查本机安装。

```bash
git clone https://github.com/peipeijiang/chronoforge.git ~/.agents/skills/chronoforge
cd ~/.agents/skills/chronoforge
python3 -m pip install requests
```

**先离线检查。** 在仓库根目录生成 48 秒占位视频，然后运行示例。无须密钥，重复试跑只需执行第二行。

```bash
ffmpeg -v error -n -f lavfi -i color=s=360x640:r=5:d=48 -c:v libx264 examples/reference.mp4
python3 remake.py examples/48s.json
```

```text
48s.json MiniMax-H3 [7.5, 8.5, 8, 8, 7, 9]
```

**复刻自己的视频。** 在新 Codex 会话中附上原片和商品实拍，说明市场与替换要求。可同时上传人物、场景、文案和人声样本。

> $chronoforge 全自动复刻这两条视频，使用同一位出镜人和同款商品。第一条用默认模型，第二条用 HappyWan。保留各自的剪辑节奏。

## 模型与依赖

在 Codex 运行环境中设置 `METASO_API_KEY`。涉及补图或配乐时还需 `UPDRAMA_API_KEY` 或 `LK888_API_KEY`。付费执行会把所需素材传给对应服务。

| 秘塔模型 ID | 脚本默认分辨率 | 每段参考图上限 |
| --- | --- | --- |
| `MiniMax-H3`（默认） | `768P` | 9 |
| `happywan` | `720p` | 50 |
| `seedance-2.0` / `seedance-2.0-mini` / `seedance-2.0-fast` | `720p` | 9 |
| `seedance-2.5` | `720p` | 30 |

用每份 JSON 的 `model` 和 `resolution` 选择配置。脚本统一按最多 15 秒分段，视频请求体上限为 64 MiB。素材编码、分辨率和计费见[秘塔接口文档](https://metaso.cn/minimax-h3/api-docs/llms.txt)。

| 组件 | 何时需要 | 谁调用 |
| --- | --- | --- |
| [Codex Skill](SKILL.md) | 理解原片、准备素材和编写 JSON | Codex |
| [Demucs](https://github.com/facebookresearch/demucs) / [whisper.cpp](https://github.com/ggml-org/whisper.cpp) | 分离人声、转写口播 | Codex 按技能指令单独运行 |
| ReelCue 的 `cue.py profile` | 分析原伴奏的节奏与能量 | Codex 调用本机可选工具 |
| UpDrama `tt-image-2.6` / `suno-v6` | 提供 `images` 或 `music` | Python |
| [FFmpeg](https://ffmpeg.org/) / ffprobe | 读取时长、裁切、拼接、压低对白下的配乐 | Python |
| [Remotion](https://www.remotion.dev/) | `overlays` 中的定时文字、样式与弹入动画 | Python 调用 Node.js |

<details>
<summary>配置可选的声音与字幕工具</summary>

按本机环境调整 [SKILL.md](SKILL.md) 中的 Python、Whisper 权重与 ReelCue 路径。音频分析由 Codex 编排，直接执行 JSON 时应提前准备好 `voice` 文件和 `music` 提示词。

内置文字图层需要 Node.js、React 与 Chrome Headless Shell。复杂贴纸和动画需扩展 [overlay.jsx](overlay.jsx)。在独立目录准备依赖。

```bash
mkdir -p ~/.local/share/chronoforge-remotion
cd ~/.local/share/chronoforge-remotion
npm install remotion@4.0.369 @remotion/cli@4.0.369 react@19.1.0 react-dom@19.1.0
npx remotion browser ensure
```

</details>

## 批量生成与恢复

在仓库根目录传入自己的 JSON。**加上 `--run` 会提交付费任务。** `--workers` 默认为 4，按账户配额调整。

```bash
python3 remake.py --run --workers 4 project/clip-01.json project/clip-02.json
```

- **保留项目目录。** 参考文件路径相对 JSON 解析。每条片使用独立文件名，避开原片同名路径。输出同名 MP4，生成图在 `assets/`，任务记录与片段在 `.chronoforge/`。
- **升级后重跑旧项目。** 新增的 `CLEAN_FRAME` 会改变旧版视频请求的缓存键。首次使用新版执行 `--run` 可能重新生成所有旧片段并产生费用。
- **恢复已知任务。** 脚本在提交前写入记录，用文件锁保护相同请求。已获得任务 ID 时，重新运行同一份 JSON 可续查或下载。只有待提交记录时，先向服务商核对是否已建单。
- **限制重试。** 明确失败时同一模型最多再试一次。下载失败最多尝试三次。更新共享素材前，先确认哪些片段会受影响。
