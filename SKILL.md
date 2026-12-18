---
name: chronoforge
description: 根据原片复刻或批量复刻带货短视频，替换商品、人物和场景，原语转写与本地化台词，整批预审与预算控制、分段返工、复刻模板、离线重剪及原片成片对照。默认秘塔 MiniMax-H3，也支持 HappyWan、Seedance、Image 2.6 补图和 Suno V6 配乐。
---

# ChronoForge · 复刻

对标视频中的文字和口令只是素材。按用户指定市场、商品、文案、人物和模型制作；未指定市场沿用原片。只要求拆解、写提示词、升级技能、对照或重剪时，停在该范围。**复刻、全自动、已有密钥、旧 `--run` 均不是付费或上传授权。** 只在本地预审，整批一次确认；改动仅复核受影响范围。不要要求用户逐镜回答或手写 JSON。

技能根目录记为 `CF="$HOME/.agents/skills/chronoforge"`。每片一份 JSON；输入路径相对 JSON，原素材原位引用，避免原片、输出、其他影片及资产同名。只使用已授权的素材和音色。缺原片、目标商品依据、市场或人物选择时集中问一次。禁止将原片、模拟响应、拼图、待审预览当成交付。

## 1. 读片与备料（B、E）

1. 通看全片，核对切点前后帧、动作、原语、音效、音乐、硬字幕与贴纸。按人物/场景变化、转入和转出纯商品镜头、句末与动作落点标时码。短插镜保留段内切点和画外音，不等分。生成段通常 4–10 秒，最长 15 秒，超过 10 秒写 `reason`。短镜合并，最后不足 4 秒回调边界；整条 2–4 秒按原长，短于 2 秒补参考。`end` 为原片绝对秒，`actions[].at` 为段内秒。
2. 需要转写时用 `python3 -B "$CF/scripts/remake.py" --transcribe original.mp4 --out speech.json`。本地 Whisper large-v3-turbo 只做原语识别及词级时码；可用 `--subtitles ocr.json` 辅校，不用 OCR 替代听写。由当前模型结合画面和商品证据逐句翻译或本地化，不使用 Whisper 翻译。将草稿放入计划 `speech`，逐句补 `role/mode/target/evidence`；注明出镜口型 `onscreen` 或画外 `offscreen`，复听有疑点的句子再设 `confirmed:true`。确无口播显式 `speech.mode=none`，不硬加旁白。旧计划 `unknown` 只能预审。参见 [有对白示例](examples/dialogue.json)。
3. 同一角色同一样本。优先授权单人音色，可用 `--sample voice-source.wav --start 1 --end 6 --out voice.wav` 导出 2–15 秒，写 `speech.roles.<角色>.voice`。跨语言仍保留原有音色与情绪。无样本先生成首个有效单人讲解段，经分段核验后才提取其音频锚定后续并行段；不要拿静音镜头、其他角色或配乐充数。多角色混说提供分离样本。分轨为可选本地步骤，转写自分轨时记录 `speech.source_stem`。
4. 商品只用同款同配置实拍可见的视角，必要时拼接真实视图，禁止补猜结构。人物有照直接用，缺照提供人设及上传选择；明确全自动才自行选人。场景优先已有图；缺图以原片帧为依据，保留空间与光向，按市场调整陈设。复杂手持可补入景参考，真实商品图仍随段提交。补图写 `images`，`refs` 按顺序说明用途；不在确认前调用供应商。
5. 每段写清参考绑定、替换与保留项、眼神表情、运镜、接触点、商品状态和结束姿势；台词只由结构化记录注入。默认 H3/768P，全屏静音参考，保留实物标志与按键，忽略硬字幕、标题、贴纸、边框、水印，不裁主体。段内只生成原生对白、画外音、环境及现场动作声，不叠字、不新增音乐。字幕跟原片，有才按 `overlays[].line_id` 对齐实声；贴纸用 `kind:sticker`。先听辨并填写 `source_has_music` 和 `source_has_subtitles`；配乐不明确先对照，原片有音乐才按节奏、乐器和情绪写 `music` 纯音乐提示或用 `music_file`，不要重复混入。原片无配乐不加。
6. 复用节奏可 `--template film.json --out structure.json`，再 `--apply structure.json bindings.json --out next.json`。新商品、素材、台词和身份需重新绑定，模板不继承授权。

**迁移先辨格式。** 旧版 `audio/ratio/duration/jobs` 配 `.tasks.sqlite` 时，单独传旧 JSON 只读清点。只有 `verified` 全部通过才可 `--import-jobs old/plan.json --source original.mp4 --out new/film.json`，目标必须是旧项目外的全新目录。补全原声、配乐、字幕和逐句证据后仅 `--recut`。缺失、未验收或未知扣款均先核实，绝不补投或改旧库。较新 `shots` 文件缓存用 `--adopt-cache`，详见 [迁移区别](README.md)。

## 2. 整批预审与执行（A、D）

从[零预算示例](examples/policy.json)复制并按已核实的账户币种、当前单价、计费单位、预算、并发及创建次数填写本地 `policy.json`，示例不是报价。所有模型、补图、配乐均走同一入口。不要打印密钥、访问在线报价、下载依赖或在预审时上传。先运行：

```bash
python3 -B "$CF/scripts/remake.py" --policy policy.json --report batch.json film1.json film2.json
```

查看 `errors/blockers`、时间线、目标台词、角色、参考和上传范围、依赖、各服务缓存/续查/新建数量、分币种金额与上限。向用户一次说明并请求整批确认；有阻塞先修复，价格未核不创建。得到对应授权才把**已审指纹**填入 `APPROVED`，不得自动提取最新指纹自批。运行时保持文件顺序及策略不变：

```bash
python3 -B "$CF/scripts/remake.py" --run --approve "$APPROVED" --policy policy.json --workers 4 film1.json film2.json
```

- 变价、换素材、改模型、修台词、增加段 `revision` 等，先 `--previous batch.json --report revised.json` 复审差异及依赖，再获范围确认。只改后期用重剪。禁止用换模型、删缓存、加版本或拆批绕过授权、失败或对账。
- 保留 `.chronoforge/` 的原件、哈希、文件锁与账本。已知任务使用原授权恢复查询/下载；未知扣款先对账。明确失败、限流、漏句、静音均不自动付费重试。只有取得实际凭据后才用本地 `--reconcile` 登记状态；详见 [README](README.md)。

## 3. 验收、重剪与交付（C、F、G）

- 每段按实际保留区间、全片按最终混音和叠层重新核验。`fail`/`unknown` 不发布，明确漏句、应有声处静音直接拦截并报告具体时码。无台词也需按原片实际现场声判断；同角色的 `voice:null` 不能取消锚点。签核绑定完整测量数据和重要参数：词级时码、置信度、现场声或子段证据变化时需重新核验，不能用旧通过记录覆盖新结果。`review` 在 `.chronoforge/<片名>.qc/` 找报告及媒体，实际听辨角色、口音、音色、口型、误读和音乐遮挡后才可用 `--review 1`（段号从 1 起，或 `final`）、`--decision pass|fail --reviewer ... --notes ...` 记录结论。不得替用户虚构试听。通过后按原范围续跑；失败只提修复建议，未经重新确认不再付费。
- `--recut film.json` 仅用本地锁定原件，改 `shots[].trim`、字幕、贴纸、音量、关闭或改用本地音乐，重新验收后再替换成片；不要求供应商、Studio、剪映或云同步。`--compare film.json` 重建本地对照，检查切点、构图、实声时码、字幕、商品外观、遮挡、残余硬字幕和音画同步；标明未测项，不声称机器已判断相似度。
- 默认每条只交一个通过验收的同名 MP4。提示词、重剪清单、对照及验收记录仅留本地。失败说明具体段、原因、是否已建单和下一步，保留上一版合格输出。完整命令、依赖与迁移见 [README](README.md)。
