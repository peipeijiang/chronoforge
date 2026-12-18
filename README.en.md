[简体中文](README.md) · **English**

<p align="center"><img src="assets/logo.svg" width="108" alt="ChronoForge clean geometric mark"></p>
<h1 align="center">ChronoForge</h1>

<p align="center"><strong>Remake a product video by rhythm, timecode and editable segments.</strong></p>

<p align="center">
  <a href="https://github.com/peipeijiang/chronoforge/actions/workflows/validate.yml"><img src="https://img.shields.io/github/actions/workflow/status/peipeijiang/chronoforge/validate.yml?branch=main&style=for-the-badge&label=timeline%20CI" alt="Timeline CI"></a>
  <a href="https://www.python.org/downloads/"><img src="https://img.shields.io/badge/Python-3.10%20%7C%203.12-2a67c0?style=for-the-badge" alt="Python 3.10 and 3.12"></a>
  <a href="SKILL.md"><img src="https://img.shields.io/badge/Codex-Skill-007f80?style=for-the-badge" alt="Codex Skill"></a>
  <a href="README.md"><img src="https://img.shields.io/badge/docs-ZH%20%2F%20EN-ddf7f2?style=for-the-badge&labelColor=007f80" alt="中文与 English 文档"></a>
</p>

Give Codex a reference video and real product photos. ChronoForge follows the source edit while adapting the presenter, product, location and dialogue to a target market; every segment has a timecode, so a retake does not require rebuilding the whole film.

> Use `$chronoforge` to remake this 48-second travel mug ad in Mexican Spanish: use my mug photos, keep the opening question and preserve the 1.2-second lid close-up.

**[Quick start](#quick-start) · [See the 48-second flow](#the-48-second-example) · [Copy the example plan](examples/48s.json)**

## Four core mechanisms

<picture>
  <source media="(max-width: 640px)" srcset="assets/readme/features-1.en.mobile.svg">
  <img src="assets/readme/features-1.en.svg" width="100%" alt="Segment and replace: cut on action, dialogue and scene changes, bind real product references, and output independently editable time segments.">
</picture>

<picture>
  <source media="(max-width: 640px)" srcset="assets/readme/features-2.en.mobile.svg">
  <img src="assets/readme/features-2.en.svg" width="100%" alt="Native dialogue: transcribe source speech with word timestamps, preserve production sound, anchor voices by role, and align captions in postproduction.">
</picture>

<picture>
  <source media="(max-width: 640px)" srcset="assets/readme/features-3.en.mobile.svg">
  <img src="assets/readme/features-3.en.svg" width="100%" alt="Batch preflight: check models, references, rates, budgets, concurrency and fingerprints before a confirmed batch can run.">
</picture>

<picture>
  <source media="(max-width: 640px)" srcset="assets/readme/features-4.en.mobile.svg">
  <img src="assets/readme/features-4.en.svg" width="100%" alt="Local retakes: reuse cache by request fingerprint and dependencies, recut captions or levels locally, and retain the last passing film on failure.">
</picture>

## The 48-second example

A shot can last 1.2 seconds while one generation job contains adjacent shots. `examples/48s.json` uses source-clock `end` values; action prompts start at zero inside each segment. The default video model is `MiniMax-H3`; each JSON plan selects its model and resolution, while local FFmpeg handles fixtures, postproduction and comparison.

```json
{
  "end": 24,
  "prompt": "0–1.2秒特写杯盖，随后切回中景，食指轻敲盖面。"
}
```

```mermaid
flowchart TD
  A[Reference video + product photos] --> B[B · Speech and cast<br/>Optional Whisper / local evidence]
  B --> C[A · Batch preflight<br/>scripts/remake.py + policy.json]
  C --> D{User confirms full fingerprint}
  D -->|No| C
  D -->|Yes| E[D · Paid execution<br/>Gate + MiniMax-H3 / configured model]
  E --> F[C · Segment audio review<br/>Listening + machine evidence]
  F -->|fail / unknown| G[Stop publication; fix or review again]
  F -->|pass| H[F · Local recut<br/>FFmpeg / libass]
  H --> I[G · Film comparison<br/>Cuts, captions, product, sync]
  I -->|pass| J[One approved MP4 per film]
  I -->|fail| G
```

| Stage | Actual entry point | Output | Pass condition |
| --- | --- | --- | --- |
| A Preflight | `scripts/remake.py --policy` | New preflight JSON | Errors, rates, budget, references and scope are explicit |
| B Speech | `--transcribe`, `--sample` | Speech draft and sample | Role, language and audio evidence are confirmed by listening |
| C Review | `--review` | Segment/final QC record | Actual listening yields `pass`; `fail`/`unknown` blocks |
| D Execution | `--run --approve` | Video, image or music jobs | User confirms the reviewed fingerprint; credentials and policy are checked |
| E Template | `--template`, `--apply` | New plan JSON | Assets, identity and dialogue are rebound and preflighted |
| F Recut | `--recut` | Local film and edit record | Locked assets exist; caption/level changes pass review |
| G Compare | `--compare` | Comparison JSON and cut frames | Product, burned-in text, lip sync and music masking are inspected |

Preflight, transcription, templates, recuts and comparisons can run offline; only D submits to an authorized provider. A failure never triggers an automatic paid retry.

## Quick start

Use macOS/Linux, Python 3.10+, and local `ffmpeg` / `ffprobe` with H.264 and AAC. Captions require `libass` and fonts. Provider execution additionally uses `requests`; local transcription requires `openai-whisper`, `torch`, `numpy` and a downloaded `large-v3-turbo.pt`. The project does not download dependencies or weights automatically.

The following commands create a 48-second solid-color fixture in the skill root. They perform offline preflight only: no network, upload or paid request is involved.

```bash
D=$(mktemp -d)
cp examples/48s.json "$D/film.json"
ffmpeg -v error -n -f lavfi -i color=s=360x640:r=30:d=48 -c:v libx264 "$D/reference.mp4"
python3 -B scripts/remake.py "$D/film.json" --report "$D/review.json"
python3 -B -m unittest discover -s tests -p 'test_integration*'
```

Exit code 0 means that the plan finished preflight, not that execution is authorized. Inspect `errors`, `blockers`, `warnings`, `requests`, `totals` and `scope`; the sample policy prices are invented and are not quotes.

Install the complete skill directory, not just the entry script. Replace `python3 remake.py ...` with `python3 -B scripts/remake.py ...`. From another working directory, use `python3 -B "$CF/scripts/remake.py" --help`, where `CF` is the absolute path to the skill root. Import from `scripts.gate`, `scripts.speech`, `scripts.edit` or `scripts.legacy` instead of the old `cf_*` modules.

### Paid execution (requires separate confirmation)

Only after the user confirms the full scope in the preflight report and supplies its fingerprint as `APPROVED` should you run:

```bash
python3 -B scripts/remake.py --run --approve "$APPROVED" --policy policy.json --workers 4 film1.json film2.json
```

Before execution, verify current account rates, billing units, service limits, concurrency and destinations. Use `METASO_API_KEY` only in an authorized provider environment; image or music jobs may also need `UPDRAMA_API_KEY` or `LK888_API_KEY`. Never commit credentials, billing records or reports.

## Common operations

```bash
# Inspect source-language speech and word timestamps; OCR evidence is optional
python3 -B scripts/remake.py --transcribe original.mp4 --language zh --subtitles ocr.json --out speech.json

# Export a 2–15 second single-speaker sample
python3 -B scripts/remake.py --sample isolated.wav --start 1 --end 6 --out host.wav

# Recheck only changed requests
python3 -B scripts/remake.py --policy policy.json --previous batch.json --report revised.json film1.json film2.json

# Record a real listening verdict; never sign off by assumption
python3 -B scripts/remake.py --review 1 --decision "$VERDICT" --reviewer "$REVIEWER" --notes "$NOTES" film1.json
```

## Local retakes and recovery

- Change one action: increment that segment’s `revision`, rerun the segment and its dependencies, then reassemble.
- Change captions, stickers, levels or local music: keep locked takes and use `--recut`; no new generation is required.
- If a task state is unclear: verify the provider record first, then reconcile `known`, `charged` or `refunded`; reconciliation is not new authorization.
- For rate limits, provider failures or failed QC: stop, never start another paid attempt automatically, and retain the last passing film.
- For old projects: use `--import-jobs` for a read-only v4 inventory; use `--adopt-cache` only when the complete modern cache is present. The migration target must be a new directory outside the old project; keep the old store unchanged.

```bash
python3 -B scripts/remake.py --recut film1.json
python3 -B scripts/remake.py --compare film1.json
python3 -B scripts/remake.py --template film1.json --out structure.json
python3 -B scripts/remake.py --apply structure.json bindings.json --out next.json
```

## Models, boundaries and full reference

| Model ID | Default resolution | Images per segment |
| --- | --- | --- |
| `MiniMax-H3` | `768P` | 9 |
| `happywan` | `720p` | 50 |
| `seedance-2.0` / `-mini` / `-fast` | `720p` | 9 |
| `seedance-2.5` | `720p` | 30 |

Each segment is capped at 15 seconds and each video request body at 64 MiB. See [SKILL.md](SKILL.md) for the complete A–G parameters, caption rules, audio evidence, migration constraints and failure boundaries. Structured plans are available in [examples/48s.json](examples/48s.json), [examples/dialogue.json](examples/dialogue.json) and [examples/policy.json](examples/policy.json).

## Verification and limitations

GitHub Actions runs basic compilation, an FFmpeg fixture and example preflight on Python 3.10 and 3.12; run the complete local regression with:

```bash
python3 -B -m unittest discover -s tests
```

A model cannot establish product fidelity, voice identity, lip sync, burned-in caption removal or music similarity by machine checks alone; inspect and listen to those items manually. The repository currently declares no open-source license, so this README provides no license badge or licensing promise.
