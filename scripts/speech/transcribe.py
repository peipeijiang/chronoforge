"""Local-only dialogue ledger, H3 speech instructions and audio verification.

transcribe() returns a draft under plan['speech']; the author supplies target,
role, mode (onscreen/offscreen), product evidence, and resolves uncertain ASR
with confirmed=true.  Source subtitles are timed OCR or caption dictionaries,
not replacement dialogue.  Missing dialogue is unknown, never inferred silence.
prepare(plan_path, plan) returns a copy. All input line times are absolute source
seconds. Segment reports use raw clip seconds; final reports use output seconds.
No generator, translation service, voice synthesis or paid retry is called here.
"""
import array
import copy
import importlib.util
import math
import os
import re
import shutil
import subprocess
import threading
import unicodedata
from functools import lru_cache
from pathlib import Path

from scripts.speech.review import (digest, evidence_digest, is_current, manual_review,
                              measure_source, relocate, reuse_review, review, review_movie)

__all__ = ['asr_ready', 'transcribe', 'extract_sample', 'prepare', 'verify_segment',
           'verify_final', 'is_current', 'manual_review', 'evidence_digest', 'relocate', 'reuse_review']

MODEL = 'large-v3-turbo'
_MODEL_SHA = 'aff26ae408abcba5fbf8813c21e62b0941638c5f6eebfb145be0c9839262a19a'
_ASR_LOCK = threading.Lock()


@lru_cache(maxsize=2)
def _checked(path, identity):
    return digest(path) == _MODEL_SHA


def _checkpoint():
    cache = Path(os.getenv('XDG_CACHE_HOME', Path.home() / '.cache'))
    path = Path(os.getenv('CF_WHISPER_MODEL', cache / 'whisper' / (MODEL + '.pt'))).expanduser().resolve()
    stat = path.stat()
    if not path.is_file() or not _checked(path, (stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)):
        raise ValueError('Expected the official local large-v3-turbo.pt checksum')
    return path


def asr_ready():
    """Offline dependency and checkpoint check; does not initialize the model."""
    try:
        return bool(shutil.which('ffmpeg') and shutil.which('ffprobe')
                    and all(importlib.util.find_spec(x) for x in ('whisper', 'torch', 'numpy'))
                    and _checkpoint())
    except (OSError, ValueError, ImportError):
        return False


@lru_cache(maxsize=1)
def _model(checkpoint):
    import whisper
    # A model name triggers Whisper's downloader. Only pass an absolute local path.
    model = whisper.load_model(str(checkpoint), device='cpu')
    heads = getattr(whisper, '_ALIGNMENT_HEADS', {}).get(MODEL)
    if heads is not None:
        model.set_alignment_heads(heads)
    return model


def _recognize(path, language=None):
    with _ASR_LOCK:
        checkpoint = _checkpoint()
        import numpy as np
        audio = subprocess.check_output(['ffmpeg', '-nostdin', '-v', 'error', '-protocol_whitelist',
                                         'file,pipe', '-i', str(Path(path).resolve(strict=True)),
                                         '-map', '0:a:0', '-ac', '1', '-ar', '16000', '-f', 's16le', '-'])
        samples = np.frombuffer(audio, dtype='<i2').astype(np.float32) / 32768
        return _model(checkpoint).transcribe(samples, language=language, task='transcribe',
                                            word_timestamps=True, fp16=False, verbose=None)


def _span(item):
    a, b = float(item['start']), float(item['end'])
    if not 0 <= a < b < math.inf:
        raise ValueError(f'Invalid time range {a}–{b}')
    return a, b


def _normalized(text):
    return ''.join(c for c in unicodedata.normalize('NFKC', text).casefold() if c.isalnum())


def _sentences(segment):
    """Whisper may combine several spoken sentences in one decoder segment."""
    words = segment.get('words') or []
    groups, current = [], []
    for word in words:
        current.append(word)
        if re.search(r'[.!?。！？][”’"\'」』]*$', word['word'].rstrip()):
            groups.append(current)
            current = []
    if current:
        groups.append(current)
    if len(groups) < 2 or any(w.get('end', 0) <= w.get('start', 0) for w in words):
        yield segment
        return
    for group in groups:
        yield dict(segment, start=group[0]['start'], end=group[-1]['end'], words=group,
                   text=''.join(w['word'] for w in group).strip())


def transcribe(path, *, language=None, subtitles=(), asr=None):
    """Run source-language ASR. Optional injected ASR accepts path and returns Whisper JSON."""
    path = Path(path).resolve(strict=True)
    source_hash = digest(path)
    result = asr(path) if asr else _recognize(path, language)
    subs = [dict(s) for s in subtitles]
    lines, matched = [], set()
    for segment in (s for raw in result['segments'] for s in _sentences(raw)):
        text = segment['text'].strip()
        if not text:
            continue
        a, b = _span(segment)
        words = [{key: w[key] for key in ('word', 'start', 'end', 'probability') if key in w}
                 for w in segment.get('words', [])]
        reasons = []
        if not words or any('start' not in w or 'end' not in w or w['end'] <= w['start'] for w in words):
            reasons.append('word_timing')
        if (segment.get('avg_logprob', 0) < -0.8 or segment.get('no_speech_prob', 0) > 0.5
                or any(w.get('probability', 1) < 0.6 for w in words)):
            reasons.append('low_confidence')
        cues = []
        for i, cue in enumerate(subs):
            start, end = _span(cue)
            if start < b and end > a:
                matched.add(i)
                cues.append(cue)
        if cues and _normalized(''.join(c['text'] for c in cues)) != _normalized(text):
            reasons.append('caption_mismatch')
        lines.append(dict(id=f'L{len(lines)+1}', start=a, end=b, original=text, words=words,
                          subtitles=cues, uncertain=reasons, role=None, mode=None, target=None,
                          evidence=None, shots=[]))
    if digest(path) != source_hash:
        raise ValueError('Source changed during transcription')
    return dict(mode='dialogue' if lines else 'unknown', language=result.get('language') or language,
                model=MODEL if not asr else 'injected', source_sha256=source_hash, roles={}, lines=lines,
                unmatched_subtitles=[c for i, c in enumerate(subs) if i not in matched], ready=False)


def extract_sample(path, output, *, start=0, end=None):
    """Extract at most 15 seconds from an approved single-speaker window; never overwrite."""
    start, end = _span(dict(start=start, end=start + 15 if end is None else end))
    if not 2 <= end - start <= 15:
        raise ValueError('Voice samples must span 2–15 seconds')
    data = subprocess.check_output(['ffmpeg', '-nostdin', '-v', 'error', '-protocol_whitelist', 'file,pipe',
                                    '-i', str(Path(path).resolve(strict=True)), '-ss', str(start), '-t', str(end-start),
                                    '-map', '0:a:0', '-ac', '1', '-ar', '16000', '-f', 's16le', '-'])
    if not 64000 <= len(data) <= 480000:
        raise ValueError('Not enough usable audio for a voice sample')
    samples = array.array('h', data)
    if sum(x*x for x in samples) / len(samples) < 1074:
        raise ValueError('Silent sample: choose a clear single-speaker window')
    import wave
    with Path(output).open('xb') as f, wave.open(f, 'wb') as wav:
        wav.setparams((1, 2, 16000, 0, 'NONE', 'not compressed'))
        wav.writeframes(data)
    return str(output)


def _assign(lines, items, problems):
    ids = set()
    for line in sorted(lines, key=lambda x: float(x['start'])):
        a, b = _span(line)
        ident = line.get('id')
        if not isinstance(ident, str) or not ident.strip() or ident in ids:
            raise ValueError('Each speech line needs a unique string id')
        ids.add(ident)
        spans = [s for s in items if s['begin'] < b and s['end'] > a]
        if not spans or b > items[-1]['end'] + .05:
            raise ValueError(f'{ident}: outside the source timeline')
        line['segments'] = [s['segment'] for s in spans]
        if not line.get('shots'):
            line['shots'] = line['segments']
        # A sentence straddling a cut has ONE owner. Relocate it into that clip
        # rather than generating duplicate dialogue or guessing a translated split.
        owner = max(spans, key=lambda s: min(b, s['end']) - max(a, s['begin']))
        line['segment'] = owner['segment']
        length = owner['end'] - owner['begin']
        start = max(0, min(a - owner['begin'], length - (b-a)))
        if b-a > length + .001:
            problems.append(f'{ident}: split the line explicitly at a word boundary')
        for key in ('role', 'original', 'target'):
            if not isinstance(line.get(key), str) or not line[key].strip():
                problems.append(f'{ident}: missing {key}')
        if not line.get('evidence'):
            problems.append(f'{ident}: missing product evidence (or explicit non-claim rationale)')
        if line.get('mode') not in ('onscreen', 'offscreen'):
            problems.append(f'{ident}: specify onscreen or offscreen')
        if line.get('uncertain') and line.get('confirmed') is not True:
            problems.append(f'{ident}: confirm uncertain transcription')
        entry = dict(line, source_start=a, source_end=b, start=round(start, 6),
                     end=round(min(length, start + b-a), 6), text=line.get('target'))
        if any(x['role'] == entry.get('role') and x['end'] > start + .001 for x in owner['lines']):
            problems.append(f'{ident}: overlapping lines for one role after assigning cut')
        entry.setdefault('role', None)
        owner['lines'].append(entry)


def _bind_voices(plan, items, problems):
    speech = plan['speech']
    roles = speech.get('roles', {})
    samples = {r: v.get('voice') for r, v in roles.items() if v.get('voice')}
    speakers = {line['role'] for item in items for line in item['lines'] if line['role']}
    if len(speakers) == 1 and plan.get('voice'):
        samples.setdefault(next(iter(speakers)), plan['voice'])
    # A later explicitly assigned sample can also be used by earlier appearances.
    for item, shot in zip(items, plan['shots']):
        names = list(dict.fromkeys(l['role'] for l in item['lines'] if l['role']))
        item['roles'] = names
        if sum([bool(shot.get('voice')), bool(shot.get('voices')), shot.get('voice_anchor') is not None]) > 1:
            raise ValueError('Do not mix voice, voices and voice_anchor')
        given = shot.get('voices') or ([shot['voice']] if shot.get('voice') else [])
        if given and names:
            if not isinstance(given, list) or len(given) != len(names):
                raise ValueError('Map each speaker to one sample in first-appearance order')
            for name, sample in zip(names, given):
                if samples.setdefault(name, sample) != sample:
                    raise ValueError(f'Conflicting voice samples for {name}')
    anchors = {}
    for i, (item, shot) in enumerate(zip(items, plan['shots'])):
        names = item['roles']
        requested = shot.pop('voice_anchor', None)
        # Explicit null can suppress a legacy fallback, never the dependency of a
        # known speaker. A failed first take must block later appearances too.
        item['voice_disabled'] = not names
        shot.pop('voices', None)
        shot['voice'] = None
        audio = {}
        if names:
            paths = list(dict.fromkeys(samples[n] for n in names if n in samples))
            if len(paths) > 3:
                raise ValueError('Maximum three voice samples per segment')
            if paths:
                if requested is not None:
                    raise ValueError('Cannot mix voice samples and pending anchors')
                if len(paths) == 1:
                    shot['voice'] = paths[0]
                else:
                    shot['voices'] = paths
                audio = {n: paths.index(samples[n])+1 for n in names if n in samples}
            if len(names) == 1 and not paths:
                name = names[0]
                anchor = anchors.get(name)
                if requested is not None and (type(requested) is not int or requested != anchor):
                    raise ValueError('Voice anchor must be an earlier single-speaker clip of this role')
                if anchor is not None:
                    shot['voice_anchor'] = anchor
                    audio[name] = 1
                else:
                    anchors[name] = i
            elif requested is not None:
                raise ValueError('Cannot anchor several speakers to one sample')
            elif len(audio) < len(names):
                problems.append(f'Segment {i+1}: provide individual samples for multiple speakers')
        item['audio'] = audio
        if not item['lines']:
            instruction = '本段无对白或旁白；只保留环境声与操作音，不加配乐。'
        else:
            locale = '，'.join(str(speech[k]) for k in ('market', 'target_language') if speech.get(k))
            instruction = (f'目标市场与语言：{locale}。' if locale else '') + '以下是本段唯一原生台词，只读一次，不加字幕或配乐。'
            for line in item['lines']:
                role = line['role']
                kind = '出镜同步口型' if line.get('mode') == 'onscreen' else '画外音'
                voice = f'仅参考音频{audio[role]}的音色' if role in audio else '保持该角色统一音色'
                description = roles.get(role, {}).get('description', '')
                instruction += (f"\n{line['start']:.3f}–{line['end']:.3f}秒 {role}（{kind}，{voice}，"
                                f"{description}）：{line['text'] or '【待本地化】'}")
        base = shot.get('prompt', '')
        prior = shot.get('speech', {}).get('instruction', '')
        if prior and base.endswith('\n' + prior):
            base = base[:-len(prior)-1]
        item['instruction'] = instruction
        shot['prompt'] = base + '\n' + instruction


def prepare(plan_path, plan):
    """Build a JSON-safe working copy. A false speech.ready blocks paid generation."""
    plan = copy.deepcopy(plan)
    speech = plan.setdefault('speech', {})
    lines = speech.setdefault('lines', [])
    mode = speech.setdefault('mode', 'dialogue' if lines else 'unknown')
    if mode not in ('dialogue', 'none', 'unknown') or (lines and mode != 'dialogue'):
        raise ValueError('Expected dialogue with lines, explicit none, or unknown')
    problems = []
    if mode == 'unknown' or (mode == 'dialogue' and not lines):
        problems.append('Confirm dialogue lines or explicitly set speech.mode=none')
    if speech.get('unmatched_subtitles') and speech.get('subtitles_confirmed') is not True:
        problems.append('Confirm unmatched source subtitles')
    if speech.get('source_sha256'):
        source = Path(plan_path).parent / speech.get('source_stem', plan['source'])
        if digest(source) != speech['source_sha256']:
            problems.append('Transcription belongs to different source bytes')
    source = Path(plan_path).parent / plan['source'] if plan.get('source') else None
    speech['source_silent'] = False
    items, begin = [], 0.0
    for i, shot in enumerate(plan['shots'], 1):
        _, end = _span(dict(start=begin, end=shot['end']))
        item = dict(segment=i, begin=begin, end=end, mode=mode, lines=[])
        items.append(item)
        begin = end
    _assign(lines, items, problems)
    if mode != 'unknown':
        _bind_voices(plan, items, problems)
        if source and source.is_file() and any(not item['lines'] for item in items):
            silent = measure_source(source, items, plan.get('source_has_music') is True)
            speech['source_silent'] = silent and mode == 'none'
    for shot, item in zip(plan['shots'], items):
        item['ready'] = not problems
        item['source_silent'] = item.get('source_silent', False) and mode == 'none'
        shot['speech'] = item
    speech.update(ready=not problems, problems=problems)
    return plan


def _context(plan_path, plan, index):
    if 'speech' not in plan['shots'][index]:
        plan = prepare(plan_path, plan)
    shot = plan['shots'][index]
    data = shot['speech']
    return data, shot.get('trim') or (0, round(data['end']-data['begin'], 6))


def verify_segment(plan_path, plan, index, path, *, keep_start=None, keep_end=None, asr=None):
    """index is zero-based. Defaults to the very same [in,out] trim as the editor."""
    item, (a, b) = _context(plan_path, plan, index)
    return review(path, item, a if keep_start is None else keep_start, b if keep_end is None else keep_end,
                  asr or _recognize, item.get('source_silent', False))


def verify_final(plan_path, plan, path, segments, *, overlays=None, music=None, asr=None):
    """segments are the ordered reports from verify_segment, not raw clip paths."""
    if any('speech' not in s for s in plan['shots']):
        plan = prepare(plan_path, plan)
    items = [_context(plan_path, plan, i) for i in range(len(plan['shots']))]
    return review_movie(path, items, segments, plan.get('overlays', []) if overlays is None else overlays,
                        bool(plan.get('music')) if music is None else bool(music),
                        asr or _recognize)
