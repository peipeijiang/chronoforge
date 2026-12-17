# ChronoForge

**[简体中文](README.md) · [Install](#install) · [Offline example](#offline-example) · [Skill](SKILL.md)**

Adapt a product video to your own photos and market while keeping the original gestures, camera moves and cuts. If the presenter holds the product upside down, give Codex a timestamp to remake that segment.

> Use $chronoforge to adapt this video for Mexico with my photos of the travel mug. Keep the opening question and lid close-up. Use Mexican Spanish for the dialogue.

<img src="assets/readme/timeline.svg" width="100%" alt="A 48-second timeline with six segments. Only segment 3, from 16 to 24 seconds, needs a new take.">

In a local test with simulated provider responses and real FFmpeg assembly, the first run produced six segments. Revising the third triggered **one new video request**. The other five came from the cache and the final cut still ran for 48 seconds. [See the example timeline](examples/48s.json)

## Install

Use Git, Python 3.10+, FFmpeg and ffprobe on macOS or Linux. Check for an existing installation before cloning.

```bash
git clone https://github.com/peipeijiang/chronoforge.git ~/.agents/skills/chronoforge
cd ~/.agents/skills/chronoforge
python3 -m pip install requests
```

Start a new Codex session and invoke `$chronoforge` with a reference video and photos of the target product. You can supply a portrait, location, voice sample or script. If a presenter is needed and no portrait is available, Codex offers a casting concept and asks about uploading a photo. Specify “fully automatic” to let it choose.

## Offline example

From the repository root, create a 48-second placeholder and check the timing of the example shot list without credentials.

```bash
ffmpeg -v error -n -f lavfi -i color=s=360x640:r=5:d=48 -c:v libx264 examples/reference.mp4
python3 remake.py examples/48s.json
```

Expect `48s.json MiniMax-H3 [7.5, 8.5, 8, 8, 7, 9]`. Run just the second command to repeat the check.

## How a remake works

- **Cut**　Codex marks changes of presenter or location and cuts to product-only shots. Jobs run 4–15 seconds, usually 4–10. Short inserts keep their timing within an adjacent job.
- **Replace**　Combine real photos of the same SKU. Adjust the angle if a view is missing. UpDrama Image 2.6 can supply presenter and scene references.
- **Generate**　Independent jobs run in parallel with muted source clips, selected images and optional voice samples. The default is MiniMax-H3 via Metaso.
- **Finish**　Optional voice separation and music analysis guide a Suno V6 instrumental. FFmpeg assembles and mixes clips. Remotion renders captions and stickers when needed.

Codex follows [SKILL.md](SKILL.md) to analyze the reference and write JSON. The Python runner consumes that timeline. Name each JSON separately from the original video. The output MP4 shares the JSON stem. Keep `.chronoforge/` and `assets/` in the project directory to reuse clips and references.

### Provider setup

Set credentials in the environment running Codex. Paid runs send the required reference media to the selected providers.

- **`METASO_API_KEY`**　Video generation. Choose `MiniMax-H3` (default), `happywan`, `seedance-2.0`, `seedance-2.0-mini`, `seedance-2.0-fast` or `seedance-2.5`.
- **`UPDRAMA_API_KEY` or `LK888_API_KEY`**　Optional `tt-image-2.6` images and `suno-v6` music.

<details>
<summary>Optional audio and caption dependencies</summary>

- Voice isolation and transcription use Demucs, whisper.cpp and local Whisper weights. Music analysis uses ReelCue’s `cue.py profile`. Point the [audio commands](SKILL.md) at your Python environment, tools and model files.
- Captions and stickers use Node.js, React and Remotion. The [renderer](media.py) looks for the CLI and Chrome Headless Shell under `~/.local/share/chronoforge-remotion/node_modules`. Install them with the following commands.

```bash
mkdir -p ~/.local/share/chronoforge-remotion
cd ~/.local/share/chronoforge-remotion
npm install remotion@4.0.369 @remotion/cli@4.0.369 react@19.1.0 react-dom@19.1.0
npx remotion browser ensure
```

</details>

## Revise one segment

> At 16–24 seconds the presenter covers the lid. Move their hand lower on the mug. Regenerate segment 3 only.

Edit that segment’s `prompt`, or increment its `revision` to sample again with the same prompt. Other segments reuse their cached results when their request content stays identical. Edit only `overlays` to update the captions.

Run your own prompt files from the repository root. **Using `--run` submits paid jobs.** Batch multiple files in one command.

```bash
python3 remake.py --run project/clip-01.json project/clip-02.json
```

A confirmed failure allows one retry on the same model. Check provider records before retrying an uncertain submission. [Metaso model limits and billing](https://metaso.cn/minimax-h3/api-docs/llms.txt)
