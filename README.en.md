[简体中文](README.md) · **English**

<p align="center"><img src="assets/logo.svg" width="108" alt="ChronoForge"></p>
<h1 align="center">ChronoForge</h1>

<p align="center"><strong>Turn a product video into independently editable AI clips.</strong></p>

<p align="center">
  <a href="https://github.com/peipeijiang/chronoforge/actions/workflows/validate.yml"><img src="https://img.shields.io/github/actions/workflow/status/peipeijiang/chronoforge/validate.yml?branch=main&amp;style=for-the-badge&amp;label=timeline" alt="Timeline CI"></a>
  <a href="https://github.com/peipeijiang/chronoforge/blob/main/.github/workflows/validate.yml"><img src="https://img.shields.io/badge/Python-3.10%20%7C%203.12-245c83?style=for-the-badge" alt="Python 3.10 and 3.12"></a>
  <a href="SKILL.md"><img src="https://img.shields.io/badge/Codex-Skill-167565?style=for-the-badge" alt="Codex Skill"></a>
  <a href="README.md"><img src="https://img.shields.io/badge/docs-ZH%20%2F%20EN-96521e?style=for-the-badge" alt="中文 / English"></a>
</p>

Give Codex a reference video and photos of your product. ChronoForge follows the original edit while adapting the presenter, product, location and dialogue to your market. Use a timecode to request a retake.

> Use `$chronoforge` to remake this 48-second travel mug ad in Mexican Spanish. Use my mug photos. Keep the opening question and the 1.2-second lid close-up.

**[Quick start](#quick-start) · [Retake segment 3](#the-48-second-example) · [Shot list](examples/48s.json)**

## Core techniques

<picture>
  <source media="(max-width: 640px)" srcset="assets/readme/features-1.en.mobile.svg">
  <img src="assets/readme/features-1.en.svg" width="100%" alt="Read the edit · Cut on action and speech · Mark changes of scene · Isolate product inserts · Favor sentence breaks / Group shots · Keep a 1.2 s insert in place · Group adjacent shots · Retain cuts in the prompt · Render jobs separately">
</picture>

<picture>
  <source media="(max-width: 640px)" srcset="assets/readme/features-2.en.mobile.svg">
  <img src="assets/readme/features-2.en.svg" width="100%" alt="Build references · Ground the product in real photos · Use verified SKU views · Add cast and location · Stage difficult poses / Bind references · Give each input a specific job · Video guides movement · Images define appearance · Audio guides the voice">
</picture>

<picture>
  <source media="(max-width: 640px)" srcset="assets/readme/features-3.en.mobile.svg">
  <img src="assets/readme/features-3.en.svg" width="100%" alt="Separate audio · Keep the dialogue in front · Isolate and transcribe · Analyze rhythm and energy · Duck music under speech / Run in parallel · Render separately, join in order · Select a model per film · Share workers across films · Assemble in timeline order">
</picture>

<picture>
  <source media="(max-width: 640px)" srcset="assets/readme/features-4.en.mobile.svg">
  <img src="assets/readme/features-4.en.svg" width="100%" alt="Retake one segment · Reuse clips by request fingerprint · Hash payload and revision · Reuse matching results · Revise clip 03 in isolation / Finish in layers · Edit text over cached video · Trim and mix in FFmpeg · Time text with Remotion · Adjust position and pop">
</picture>

## Workflow

Codex interprets the shots and writes editable JSON. The runner packages each muted clip, its images, a voice sample and the prompt into a single request. Dashed arrows mark optional steps.

```mermaid
flowchart TD
    A["Video + photos + market"] --> B["Codex · cuts and dialogue"]
    B -.-> C["Missing portrait · ask or auto-cast"]
    B -.-> D["Demucs + Whisper · voice and script"]
    B --> E["Codex · shot list JSON"]
    C --> E
    D --> E
    E --> F["Python · check timing"]
    F -.-> G["Image 2.6 · images"]
    F --> P["Add clean-frame instructions per clip"]
    G --> P
    P --> H{"Video cached?"}
    D -.-> I["ReelCue · music profile"]
    I -.-> J["Suno V6 · score"]
    H -->|No| K["Metaso · H3 / HappyWan / Seedance"]
    K -->|Failed · retry once| K
    K -->|Uncertain| X["Pause and reconcile"]
    H -->|Yes| L["Clips with enough footage"]
    K -->|Download| L
    L --> M["FFmpeg · trim and mix"]
    J -.-> M
    M -.-> N["Remotion · text overlays"]
    M -->|No overlays| O["Deliver one MP4"]
    N --> O
    classDef plan fill:#10263d,stroke:#5d9bcc,color:#f5f9ff
    classDef gen fill:#084e49,stroke:#4bc4b1,color:#ffffff
    classDef post fill:#693613,stroke:#e59759,color:#ffffff
    class A,B,C,D,E,F,H,I,P plan
    class G,J,K,L gen
    class X,M,N,O post
```

| Stage | Owner | Output | Ready when |
| --- | --- | --- | --- |
| Read the edit | Codex | Cuts, actions and dialogue | The whole source is covered, including short inserts |
| Prepare images | Codex, Image 2.6 | Product views, presenter and location | Product angles come from real photos and each image has a role |
| Plan jobs | [remake.py](remake.py) | Segment requests | The timeline matches the source within 0.05 s and image counts fit the model |
| Render | Metaso, optional Suno V6 | Cached clips and score | Required files have downloaded and clips have enough footage |
| Assemble | [FFmpeg calls](media.py), [Remotion layers](overlay.jsx) | Matching MP4 | Clips are trimmed and mixed, and any captions have rendered |

## What to keep and what to replace

**Which actions should stay? Which details should change?** Assigning a role to each reference lets the prompt distinguish the performance to follow from the person or product to show.

| Input | Request binding | Travel mug example |
| --- | --- | --- |
| Source | Muted segment as `reference_video` | Keep the lift, wrist turn, overhead shot and cut back to the presenter |
| Images | Numbered `reference_image` inputs in `refs` order | Use the portrait for identity, real mug for lid geometry and room for lighting |
| Voice | `voice` supplies `reference_audio` | Use the speaker’s vocal tone with new Mexican Spanish dialogue |
| Text | Global `style` plus segment `prompt` | Specify grip, emphasis and the exact end of the close-up |

When a portrait is missing, Codex offers a casting concept and asks whether you want to upload a photo. Request a “fully automatic remake” to let it choose from the reference and market. For complex hand contact, Image 2.6 can stage the pose alongside the real product photos. If only the front is visible, adjust the camera angle to avoid inventing a switch on the back.

### Handling burned-in captions

**By default, each remake follows the source caption style and delivers one MP4.** If the source has captions, Codex times the target-language text to the actual speech and writes it to `overlays` for Remotion. If the source has no captions, narration alone does not trigger them. You can override either choice in your request.

Approach A uses the muted source clip with its original pixels. The [runner](remake.py) prepends `CLEAN_FRAME` to each prompt. It asks the model to ignore burned-in captions, titles and stickers, reconstruct the covered area and preserve product markings, controls and real interfaces. Postproduction keeps the full frame and avoids hiding text with borders, padding or aggressive cropping.

In one Mexican Spanish C100 test, MiniMax-H3 used a 6.63-second reference with Chinese captions. Sampled frames of the 7.29-second raw output showed no remaining Chinese captions. Prompting alone cannot guarantee this for every clip. The skill calls for reporting timestamps if text remains.

## The 48-second example

**A shot can last 1.2 seconds. A generation job can contain several shots.** Mark changes in cast or location and both edges of each product insert. Favor sentence endings for dialogue. Group short shots into adjacent jobs, usually 4–10 seconds. Continuous actions can run up to 15 seconds. Explain any segment over 10 seconds in `reason`.

<img src="assets/readme/timeline.svg" width="100%" alt="Six segments covering 48 seconds. The third spans seconds 16 to 24.">

The third segment in the [example timeline](examples/48s.json) starts at 16 seconds. The `end` field uses the source clock. Action cues start at zero inside each job. The original prompt asks for a 1.2-second lid close-up, then a medium shot of the presenter tapping the lid.

```json
{
  "end": 24,
  "prompt": "0–1.2秒特写杯盖，随后切回中景，食指轻敲盖面。"
}
```

If a finger obscures the lid, change only this segment’s `prompt`. To sample another take with identical instructions, increment its `revision`. The runner hashes the request body and revision with SHA-256 to locate a cached result.

| Change | Work repeated |
| --- | --- |
| Edit the gesture in segment 3 | Render that clip and reassemble |
| Replace a shared product photo | Render every segment referencing that image |
| Adjust caption timing | Reuse the video clips and run local postproduction |

In a local test with six segments, revising the third triggered **one new video request**. Five clips came from cache and FFmpeg produced a 48-second cut. Simulated responses tested reuse and timing. Product fidelity, lip sync and voice matching require visual and audio review.

## Quick start

Use Git, Python 3.10+, FFmpeg and ffprobe on macOS or Linux. Check for an existing installation before cloning.

```bash
git clone https://github.com/peipeijiang/chronoforge.git ~/.agents/skills/chronoforge
cd ~/.agents/skills/chronoforge
python3 -m pip install requests
```

**Check a timeline offline.** From the repository root, create a 48-second placeholder and run the example without credentials. Repeat just the second line for subsequent checks.

```bash
ffmpeg -v error -n -f lavfi -i color=s=360x640:r=5:d=48 -c:v libx264 examples/reference.mp4
python3 remake.py examples/48s.json
```

```text
48s.json MiniMax-H3 [7.5, 8.5, 8, 8, 7, 9]
```

**Remake your own video.** Attach the source and product photos in a new Codex session. Specify the market and replacements. You can supply a portrait, location photo, script and voice sample.

> $chronoforge Make fully automatic remakes of both videos with the same presenter and product. Use the default model for the first and HappyWan for the second. Preserve each edit’s rhythm.

## Models and dependencies

Set `METASO_API_KEY` in the Codex environment. For images or music, also set `UPDRAMA_API_KEY` or `LK888_API_KEY`. Paid runs send the required references to the selected providers.

| Metaso model ID | Runner default | Images per job |
| --- | --- | --- |
| `MiniMax-H3` (default) | `768P` | 9 |
| `happywan` | `720p` | 50 |
| `seedance-2.0` / `seedance-2.0-mini` / `seedance-2.0-fast` | `720p` | 9 |
| `seedance-2.5` | `720p` | 30 |

Set `model` and `resolution` per JSON file. The runner caps each job at 15 seconds and each video request body at 64 MiB. [Metaso media requirements, resolutions and billing](https://metaso.cn/minimax-h3/api-docs/llms.txt)

| Component | Purpose | Invoked by |
| --- | --- | --- |
| [Codex Skill](SKILL.md) | Analyze the source, prepare references and write JSON | Codex |
| [Demucs](https://github.com/facebookresearch/demucs) / [whisper.cpp](https://github.com/ggml-org/whisper.cpp) | Isolate and transcribe speech | Codex in separate steps |
| ReelCue’s `cue.py profile` | Analyze tempo and energy | Codex using an optional local tool |
| UpDrama `tt-image-2.6` / `suno-v6` | Generate `images` or `music` when requested | Python |
| [FFmpeg](https://ffmpeg.org/) / ffprobe | Probe, trim, concatenate and duck music under speech | Python |
| [Remotion](https://www.remotion.dev/) | Render timed text, styling and pop animations from `overlays` | Python via Node.js |

<details>
<summary>Configure optional audio and caption tools</summary>

Adjust Python, Whisper weights and ReelCue paths in [SKILL.md](SKILL.md) for your machine. Codex orchestrates audio analysis. Prepare the `voice` file and `music` prompt before running JSON directly.

The built-in text layer needs Node.js, React and Chrome Headless Shell. Extend [overlay.jsx](overlay.jsx) for complex stickers and motion. Install the dependencies in their own directory.

```bash
mkdir -p ~/.local/share/chronoforge-remotion
cd ~/.local/share/chronoforge-remotion
npm install remotion@4.0.369 @remotion/cli@4.0.369 react@19.1.0 react-dom@19.1.0
npx remotion browser ensure
```

</details>

## Batch execution and recovery

Run your own JSON files from the repository root. **Adding `--run` submits paid jobs.** Adjust `--workers` to your quota. The default is 4.

```bash
python3 remake.py --run --workers 4 project/clip-01.json project/clip-02.json
```

- **Keep the project directory.** Paths resolve relative to the JSON file. Give each film a separate name, distinct from its source. The MP4 shares the JSON stem. Generated images live in `assets/`, while task records and clips live in `.chronoforge/`.
- **Rerunning older projects.** Adding `CLEAN_FRAME` changes the video request cache keys. The first `--run` after upgrading may regenerate all clips from the previous version and incur charges.
- **Resume known tasks.** The runner records intent before submission and locks identical requests. With a task ID, rerun the same JSON to resume polling or downloading. If only a pending record exists, reconcile it with the provider first.
- **Bound retries.** A confirmed failure allows one more attempt with the same model. Downloads get up to three attempts. Check which clips use a shared asset before replacing it.
