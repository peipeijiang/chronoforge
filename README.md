# ChronoForge

**[English](README.en.md) · [安装](#安装) · [离线试跑](#离线试跑) · [Skill 规则](SKILL.md)**

把一条带货参考片换成你的商品和目标市场，保留原片的动作、运镜和剪辑节奏。某一段商品拿反了？告诉 Codex 时间点，只重做那一段。

> 用 $chronoforge 复刻这条视频。产品换成我上传的随行杯，面向墨西哥市场。保留开头的提问和杯盖特写，口播用墨西哥西语。

<img src="assets/readme/timeline.svg" width="100%" alt="48 秒示例分成 6 段。第 3 段从第 16 秒到第 24 秒，其余 5 段可复用。">

在 48 秒的本地模拟测试中，首次生成分为 6 段。修改第 3 段后，脚本只发起 **1 次新的视频请求**，复用另 5 段并重新合成 48 秒的视频。测试使用模拟接口和真实 FFmpeg，验证了缓存与剪辑逻辑。 [查看示例时间线](examples/48s.json)

## 安装

需要 Git、Python 3.10+、FFmpeg 和 ffprobe。以下命令适用于 macOS 和 Linux，已有同名目录时请先检查本地版本。

```bash
git clone https://github.com/peipeijiang/chronoforge.git ~/.agents/skills/chronoforge
cd ~/.agents/skills/chronoforge
python3 -m pip install requests
```

在新会话中调用 `$chronoforge`。附上参考视频和目标商品实拍，按需添加人物照、场景图、音色或文案。首次缺少人物素材时，Codex 会询问是否上传，并给出人物设计方案。说「全自动复刻」即可让它直接按原片与目标市场准备人物。

## 离线试跑

在仓库根目录运行以下命令。FFmpeg 生成一段 48 秒的纯色占位视频，脚本读取对应的分段提示词，检查时长和覆盖范围。全程无需密钥。

```bash
ffmpeg -v error -n -f lavfi -i color=s=360x640:r=5:d=48 -c:v libx264 examples/reference.mp4
python3 remake.py examples/48s.json
```

预期输出为 `48s.json MiniMax-H3 [7.5, 8.5, 8, 8, 7, 9]`。生成占位视频后，重复检查只需运行第二行。

## 从参考片到成片

- **拆镜**　Codex 识别人物、场景变化和纯商品镜头。每段 4–15 秒，优先 4–10 秒。短特写并入相邻段，保留段内切点。
- **换品**　用同款实拍拼多视图。缺背面图就调整机位。需要补人物或场景时调用 UpDrama Image 2.6。
- **生成**　每段使用原片静音切片、对应图片和可选音色。独立段并发生成，默认秘塔 MiniMax-H3。
- **配乐与后期**　按需分离人声、分析伴奏，用 Suno V6 生成纯音乐。FFmpeg 剪辑混音，有字幕或贴纸时启用 Remotion。

Codex 按 [SKILL.md](SKILL.md) 分析原片并编写 JSON。Python 入口执行已有时间线。每条片使用独立的 JSON 文件名，与原视频分开，输出同名 MP4。保留项目目录里的 `.chronoforge/` 缓存和 `assets/`，便于复用片段和素材。

### 生成配置

在运行 Codex 的环境中设置相应密钥。付费执行会将生成所需的参考素材发给对应服务。

- **`METASO_API_KEY`**　秘塔视频生成，默认 `MiniMax-H3`，可指定 `happywan`、`seedance-2.0`、`seedance-2.0-mini`、`seedance-2.0-fast` 或 `seedance-2.5`。
- **`UPDRAMA_API_KEY` 或 `LK888_API_KEY`**　需要 `tt-image-2.6` 补图或 `suno-v6` 配乐时使用。

<details>
<summary>可选的音频与字幕依赖</summary>

- 人声分离和转写使用 Demucs、whisper.cpp 及本地 Whisper 模型。伴奏分析复用 ReelCue 的 `cue.py profile`。按本机安装位置调整 [音频命令](SKILL.md) 中的 Python、权重和工具路径。
- 字幕与贴纸需要 Node.js、React 和 Remotion。当前 [后期脚本](media.py) 从 `~/.local/share/chronoforge-remotion/node_modules` 查找 CLI 和 Chrome Headless Shell。可运行以下命令准备本地依赖。

```bash
mkdir -p ~/.local/share/chronoforge-remotion
cd ~/.local/share/chronoforge-remotion
npm install remotion@4.0.369 @remotion/cli@4.0.369 react@19.1.0 react-dom@19.1.0
npx remotion browser ensure
```

</details>

## 单独修一段

> 第 16–24 秒，手指挡住了杯盖。把手移到杯身下半部，只重做第 3 段。

只改对应段的 `prompt`。如果沿用原提示词重新抽样，把这一段的 `revision` 加 1。其他请求内容和缓存保持一致时，脚本会复用已经下载的结果。只改 `overlays` 就能重新渲染字幕。

已有自己的提示词文件时，可在仓库根目录直接执行。**加上 `--run` 会提交付费任务**，支持多个文件一起运行。

```bash
python3 remake.py --run project/clip-01.json project/clip-02.json
```

明确失败的任务最多在原模型上重试一次。提交结果不明时先核对服务商任务记录。模型规格与计费见[秘塔接口文档](https://metaso.cn/minimax-h3/api-docs/llms.txt)。
