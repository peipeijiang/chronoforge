"""Local media and transcript checks. ASR is evidence, not speaker identification."""
import array
import copy
import difflib
import hashlib
import json
import math
import re
import subprocess
import sys
import unicodedata
from datetime import datetime, timezone
from pathlib import Path

RATE = 16000
LIMITS = ['accent', 'speaker_identity', 'timbre_consistency', 'absence_of_music']


def digest(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as f:
        for block in iter(lambda: f.read(1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     allow_nan=False, separators=(',', ':')).encode()).hexdigest()


def inspect_audio(path):
    path = Path(path).resolve(strict=True)
    probe = json.loads(subprocess.check_output([
        'ffprobe', '-v', 'error', '-protocol_whitelist', 'file,pipe', '-of', 'json',
        '-show_entries', 'stream=codec_type,duration,start_time:format=duration', str(path)]))
    streams = probe['streams']
    video = next((s for s in streams if s['codec_type'] == 'video'), {})
    audio = next((s for s in streams if s['codec_type'] == 'audio'), {})
    duration = float(video.get('duration') or probe['format']['duration'])
    if not 0 < duration < math.inf:
        raise ValueError('Invalid media duration')
    offset = float(audio.get('start_time', 0)) - float(video.get('start_time', 0))
    return dict(duration=duration, audio=bool(audio), audio_offset=round(offset, 6) if audio else None)


def _pcm(path):
    samples = array.array('h')
    samples.frombytes(subprocess.check_output([
        'ffmpeg', '-nostdin', '-v', 'error', '-xerror', '-protocol_whitelist', 'file,pipe',
        '-i', str(path), '-map', '0:a:0', '-ac', '1', '-ar', str(RATE), '-f', 's16le', '-']))
    if sys.byteorder != 'little':
        samples.byteswap()
    return samples


def _db(samples, start, end):
    chunk = samples[max(0, round(start*RATE)):max(0, round(end*RATE))]
    power = sum(x*x for x in chunk) / max(1, len(chunk))
    return round(10 * math.log10(max(power, .001) / 32768**2), 2)


def measure_source(path, items, has_music):
    """Keep short-window levels, not PCM, so offline recuts can re-evaluate ambient loss."""
    info = inspect_audio(path)
    samples = _pcm(path) if info['audio'] else ()
    source_hash = digest(path)
    offset = info['audio_offset'] or 0
    for item in items:
        begin = item['begin'] - offset
        duration = item['end'] - item['begin']
        levels = [_db(samples, begin+i/20, begin+min(duration, (i+1)/20))
                  for i in range(math.ceil(duration*20))] if samples else []
        item['source_audio'] = dict(sha256=source_hash, audio=info['audio'], has_music=has_music,
                                    levels_50ms=levels, audio_offset=offset)
        item['source_silent'] = not info['audio'] or bool(levels and max(levels) < -90)
    return all(item['source_silent'] for item in items)


def _source_expectation(item, start, end):
    audio = item.get('source_audio')
    if not audio:
        return 'silent' if item.get('source_silent') else 'unknown'
    if not audio['audio']:
        return 'silent'
    levels = audio['levels_50ms'][max(0, math.floor(start*20)):math.ceil(end*20)]
    if not levels:
        return 'unknown'
    if max(levels) < -90:
        return 'silent'
    # A music-only reference may intentionally be replaced. ASR cannot separate
    # music from ambient sounds or determine the cause of a near-silent signal.
    if audio['has_music'] or max(levels) < -60:
        return 'uncertain'
    return 'audible'


def _check_ambient(report, samples):
    for window in report['windows']:
        if window['dialogue']:
            continue
        level = _db(samples, window['start'], window['end'])
        window['kept_dbfs'] = level
        if level >= -60:
            continue
        expected = window['expected_audio']
        if expected == 'audible':
            _issue(report, 'lost_ambient', 'Audible source window became silent', window, severity='fail')
        elif expected in ('unknown', 'uncertain'):
            _issue(report, 'unconfirmed_silence', 'Confirm source sound before accepting silence', window,
                   severity='unknown' if expected == 'unknown' else 'review')


def _tokens(text):
    # Separate CJK units even when Whisper groups multiple characters per word.
    text = unicodedata.normalize('NFKC', text).casefold()
    return re.findall(r'[㐀-鿿぀-ヿ]|[^\W_㐀-鿿぀-ヿ]+', text)


def _words(raw):
    if not isinstance(raw.get('segments'), list):
        raise ValueError('ASR did not return timed segments')
    result = []
    for seg in raw['segments']:
        words = seg.get('words') or [dict(word=seg['text'], start=seg['start'], end=seg['end'])]
        for word in words:
            a, b = float(word['start']), float(word['end'])
            if not 0 <= a <= b < math.inf:
                raise ValueError('Bad ASR timestamps')
            weak = (not seg.get('words') or b <= a or word.get('probability', 1) < .6
                    or seg.get('avg_logprob', 0) < -.8 or seg.get('no_speech_prob', 0) > .5)
            result.extend(dict(token=t, word=word['word'], start=a, end=b, weak=weak,
                               probability=word.get('probability'), avg_logprob=seg.get('avg_logprob'),
                               no_speech_prob=seg.get('no_speech_prob'), role=word.get('role', seg.get('role')))
                          for t in _tokens(word['word']))
    return result


def _issue(report, code, detail, line=None, *, severity='review', start=None, end=None):
    line = line or {}
    a = line.get('start', report['keep_start']) if start is None else start
    b = line.get('end', report['keep_end']) if end is None else end
    segment = line.get('segment', report.get('segment'))
    if not segment:
        segment = next((w['segment'] for w in report.get('windows', []) if w['start'] <= a < w['end']), 1)
    report['issues'].append(dict(code=code, detail=detail, severity=severity, segment=segment,
                                 line_id=line.get('id'), start=round(a, 4), end=round(b, 4)))


def _seal(report):
    levels = {i['severity'] for i in report['issues']}
    report['status'] = next((s for s in ('fail', 'unknown', 'review') if s in levels), 'pass')
    report['evidence_sha256'] = fingerprint({k: v for k, v in report.items() if k != 'evidence_sha256'})
    return report


def is_current(report, path):
    """Relocation is OK; changing media bytes, evidence or a contributing clip is not."""
    try:
        return (report.get('evidence_sha256') == fingerprint({k: v for k, v in report.items()
                                                             if k != 'evidence_sha256'})
                and digest(path) == report['sha256']
                and all(digest(s['path']) == s['sha256'] for s in report.get('sources', [])))
    except (OSError, KeyError, ValueError, TypeError):
        return False


def evidence_digest(report):
    """Hash measured evidence, independent of staging location and human decisions.

    Do not use as a substitute for is_current: the latter also checks current bytes
    and the complete sealed record, including its decision and filesystem paths.
    """
    evidence = {k: v for k, v in report.items() if k not in ('manual', 'path', 'evidence_sha256')}
    if 'manual' in report:
        evidence['status'] = 'review'
        evidence['issues'] = [x for x in report['issues'] if x['code'] != 'listening_failed']
    if 'sources' in evidence:
        evidence['sources'] = [{k: v for k, v in source.items() if k != 'path'}
                               for source in report['sources']]
    return fingerprint(evidence)


def relocate(report, path):
    """Rebind a sealed report to an identical file, without authorizing new bytes."""
    if not is_current(report, path):
        raise ValueError('Cannot relocate changed evidence or media')
    result = copy.deepcopy(report)
    result['path'] = str(Path(path).resolve())
    result['evidence_sha256'] = fingerprint({k: v for k, v in result.items() if k != 'evidence_sha256'})
    return result


def reuse_review(report, previous, path):
    """Apply only a current human decision to byte-for-byte equivalent observations."""
    manual = previous.get('manual', {})
    if (report.get('status') != 'review' or 'manual' in report
            or type(manual.get('passed')) is not bool
            or previous.get('status') != ('pass' if manual['passed'] else 'fail')
            or not is_current(report, path) or not is_current(previous, path)
            or evidence_digest(report) != evidence_digest(previous)):
        raise ValueError('Changed or unverified review evidence; listen again')
    result = copy.deepcopy(report)
    result['path'] = str(Path(path).resolve())
    result['manual'] = copy.deepcopy(manual)
    result['status'] = previous['status']
    if not manual['passed']:
        _issue(result, 'listening_failed', manual['notes'], severity='fail')
    result['evidence_sha256'] = fingerprint({k: v for k, v in result.items() if k != 'evidence_sha256'})
    return result


def manual_review(report, path, *, reviewer, notes, passed=True):
    """Attest listening to this exact report. A failed listening check cannot be waived."""
    if type(passed) is not bool:
        raise ValueError('passed must be true or false')
    if report.get('status') != 'review' or not is_current(report, path):
        raise ValueError('Only a current review report can be signed; recheck changed or failed media')
    if any(not isinstance(x, str) or not x.strip() for x in (reviewer, notes)):
        raise ValueError('Reviewer and listening notes required')
    result = copy.deepcopy(report)
    result['manual'] = dict(reviewer=reviewer, notes=notes, passed=passed, sha256=report['sha256'],
                            evidence_sha256=report['evidence_sha256'], at=datetime.now(timezone.utc).isoformat())
    result['path'] = str(Path(path).resolve())
    result['status'] = 'pass' if passed else 'fail'
    if not passed:
        _issue(result, 'listening_failed', notes, severity='fail')
    result['evidence_sha256'] = fingerprint({k: v for k, v in result.items() if k != 'evidence_sha256'})
    return result


def _silent_gap(words, index, line, samples):
    """An ASR deletion alone is not an omission. Check independent PCM evidence.

    Require measured, confident flanking words in this line, a real pause after
    allowing 150 ms boundary tolerance per side, and no audible 50 ms block in it.
    Short, low-confidence or noisy gaps remain listening items.
    """
    if not 0 < index < len(words):
        return None
    left, right = words[index-1:index+1]
    if any(w['weak'] or (w['probability'] or 0) < .9 for w in (left, right)):
        return None
    a, b = left['end'] + .15, right['start'] - .15
    if not (line['start'] <= left['start'] < a < b < right['end'] <= line['end']
            and b-a >= .2 and b <= len(samples)/RATE):
        return None
    if any(_db(samples, w['start'], w['end']) < -60 for w in (left, right)):
        return None
    peak = max(_db(samples, a+i/20, min(b, a+(i+1)/20)) for i in range(math.ceil((b-a)*20)))
    if peak < -60:
        return a, b, peak
    return None


def _match(report, words, samples):
    lines = report['lines']
    start, end = report['keep_start'], report['keep_end']
    expected, owners = [], []
    for i, line in enumerate(lines):
        tokens = _tokens(line.get('text') or '')
        owners.extend([i] * len(tokens))
        expected.extend(tokens)
    actual = [w['token'] for w in words]
    aligned = [[] for _ in lines]
    for op, i, j, a, b in difflib.SequenceMatcher(None, expected, actual, autojunk=False).get_opcodes():
        if op == 'equal':
            for src, dst in zip(range(i, j), range(a, b)):
                aligned[owners[src]].append(words[dst])
        elif op == 'insert':
            extra = words[a:b]
            if extra[-1]['end'] <= start or extra[0]['start'] >= end:
                continue
            duplicate = (actual[a:b] == actual[b:b+b-a] or
                         (a >= b-a and actual[a:b] == actual[a-(b-a):a]))
            _issue(report, 'repeated_words' if duplicate else 'unexpected_speech',
                   ' '.join(actual[a:b]), start=extra[0]['start'], end=extra[-1]['end'])
        else:
            for owner in sorted(set(owners[i:j])):
                line = lines[owner]
                internal = (op == 'delete' and 0 < i < j < len(owners)
                            and owners[i-1] == owners[j] == owner
                            and 0 < a < len(actual) and actual[a-1] == expected[i-1]
                            and actual[a] == expected[j])
                gap = _silent_gap(words, a, line, samples) if internal else None
                if gap:
                    lo, hi, peak = gap
                    _issue(report, 'missing_words',
                           f"Missing {' '.join(expected[i:j])}; silent gap, peak block {peak} dBFS",
                           line, start=lo, end=hi, severity='fail')
                else:
                    _issue(report, 'missing_words' if op == 'delete' else 'possible_misread',
                           f"Expected {' '.join(expected[i:j])}; heard {' '.join(actual[a:b])}", line)
    for line, hits in zip(lines, aligned):
        if not hits:
            # Missing ASR tokens even between reliable neighbors are insufficient
            # when the line's audio window still contains an audible signal.
            lo, hi = max(start, line['start']), min(end, line['end'])
            skipped = hi > lo and _db(samples, lo, hi) < -60
            _issue(report, 'missing_line', 'No matching timed words; listen to the full line', line,
                   severity='fail' if skipped else 'review')
            continue
        a, b = min(w['start'] for w in hits), max(w['end'] for w in hits)
        line.update(actual_start=a, actual_end=b, actual_text=' '.join(w['token'] for w in hits))
        weak = any(w['weak'] for w in hits)
        if weak:
            _issue(report, 'uncertain_asr', 'Low confidence or no reliable word timestamps', line)
        if any(w['role'] and w['role'] != line['role'] for w in hits):
            _issue(report, 'role_mismatch', 'Reported speaker differs from planned role', line)
        if max(abs(a-line['start']), abs(b-line['end'])) > .45:
            _issue(report, 'timing', f'Actual speech {a:.3f}–{b:.3f}s', line)
        if a < start-.04 or b > end+.04:
            _issue(report, 'cut_speech', f'Words {a:.3f}–{b:.3f}s outside retained window', line,
                   severity='review' if weak else 'fail', start=a, end=b)
        elif end-b < .08:
            _issue(report, 'tail_at_cut', 'Check final syllable at cut', line, start=a, end=b)
        line['speech_dbfs'] = _db(samples, a, b)
        if b > a and line['speech_dbfs'] < -60:
            _issue(report, 'silent_recognition', 'ASR timestamps have no audible signal', line,
                   severity='fail', start=a, end=b)


def _analyze(path, report, asr, silent_source):
    path = Path(path).resolve(strict=True)
    report.update(path=str(path), sha256=digest(path), unmeasured=list(LIMITS), asr='not_run')
    info = inspect_audio(path)
    report.update(info)
    a, b = report['keep_start'], report['keep_end']
    if not 0 <= a < b < math.inf:
        raise ValueError('Bad retained window')
    if b > info['duration'] + .05 or (report['level'] == 'final' and abs(info['duration']-b) > .1):
        _issue(report, 'duration', 'Retained timeline does not fit media duration', severity='fail')
    if report['mode'] == 'unknown':
        _issue(report, 'unknown_dialogue', 'No explicit dialogue record; legacy prompt is not evidence', severity='unknown')
    for line in report['lines']:
        line.update(actual_start=None, actual_end=None)
        if not line.get('text') or not line.get('role'):
            _issue(report, 'incomplete_line', 'Target text and role required', line, severity='fail')
        if line['end'] <= a or line['start'] >= b:
            _issue(report, 'removed_line', 'Planned speech lies outside the retained clip', line, severity='fail')
        elif line['start'] < a-.04 or line['end'] > b+.04:
            _issue(report, 'planned_cut', 'Check planned words at trim boundary', line)
    if not info['audio']:
        if silent_source and report['mode'] == 'none' and not report.get('music'):
            report['asr'] = 'not_applicable_no_track'
        else:
            _issue(report, 'missing_audio', 'Missing audio stream', severity='fail')
        return
    samples = _pcm(path)
    report.update(raw_dbfs=_db(samples, 0, info['duration']), kept_dbfs=_db(samples, a, b),
                  audio_duration=len(samples)/RATE)
    if abs(info['audio_offset']) > .05 or len(samples)/RATE + .05 < b:
        _issue(report, 'track_timing', 'Audio is offset or shorter than the retained video', severity='fail')
    if report['mode'] != 'unknown':
        _check_ambient(report, samples)
    if report.get('music') and report['kept_dbfs'] < -60:
        _issue(report, 'silent_mix', 'Requested soundtrack is silent', severity='fail')
    if report['lines']:
        if report['kept_dbfs'] < -60:
            _issue(report, 'silent_window', 'Expected speech but retained audio is silent', severity='fail')
        for line in report['lines']:
            lo, hi = max(a, line['start']), min(b, line['end'])
            if hi > lo and _db(samples, lo, hi) < -60:
                _issue(report, 'silent_line', 'Expected line window is silent', line, severity='fail')
            if line['end'] > len(samples)/RATE+.06:
                _issue(report, 'short_audio', 'Decoded track ends before expected words', line, severity='fail')
            _issue(report, 'listen_role', 'Check speaker, accent, timbre, delivery and unintended music', line)
    if report['mode'] == 'unknown':
        return
    if report['raw_dbfs'] < -60:
        report['asr'] = 'not_applicable_silence'
        return
    if not report['lines'] and report['kept_dbfs'] >= -60 and not report.get('music'):
        _issue(report, 'listen_background', 'Audible content: verify environment, no stray voices or music')
    try:
        raw = asr(path)
        words = _words(raw)
    except Exception as exc:
        report['asr'] = 'unavailable'
        _issue(report, 'asr_unavailable', f'ASR unavailable: {type(exc).__name__}', severity='unknown')
        return
    report.update(asr='measured', detected_language=raw.get('language'), words=words,
                  kept_words=[w for w in words if w['end'] > a and w['start'] < b])
    # Prefer a complete retained performance when the raw clip also contains a
    # discarded duplicate. Otherwise inspect the original to identify cut words.
    kept = report['kept_words']
    expected = [t for line in report['lines'] for t in _tokens(line.get('text') or '')]
    complete = [w['token'] for w in kept] == expected
    _match(report, kept if complete else words, samples)
    if digest(path) != report['sha256']:
        _issue(report, 'changed_media', 'Bytes changed during review', severity='fail')


def review(path, item, start, end, asr, silent_source):
    report = dict(level='segment', segment=item['segment'], mode=item['mode'],
                  prepared_speech=copy.deepcopy(item), plan_sha256=fingerprint(item),
                  keep_start=float(start), keep_end=float(end), lines=copy.deepcopy(item['lines']), issues=[])
    report['windows'] = [dict(segment=item['segment'], start=float(start), end=float(end),
                              dialogue=bool(item['lines']), expected_audio=_source_expectation(item, start, end))]
    if item['mode'] != 'unknown' and not item.get('ready', True):
        _issue(report, 'incomplete_plan', 'Resolve dialogue preparation issues first', severity='unknown')
    _analyze(path, report, asr, silent_source)
    return _seal(report)


def _subtitle_check(report, overlays):
    by_id = {line['id']: line for line in report['lines']}
    seen = set()
    for cue in overlays:
        ident = cue.get('line_id')
        if not ident and cue.get('kind', cue.get('type', 'subtitle')) not in ('caption', 'subtitle'):
            continue  # a sticker is not a subtitle
        line = by_id.get(ident)
        if not line:
            _issue(report, 'unbound_subtitle', 'No matching speech line', start=cue.get('start', 0), end=cue.get('end'))
            continue
        seen.add(ident)
        if cue.get('text') and _tokens(cue['text']) != _tokens(line['text'] or ''):
            _issue(report, 'subtitle_text', 'Subtitle does not match target line', line)
        a, b = line['actual_start'], line['actual_end']
        if (a is None or b is None or cue.get('start') is None or cue.get('end') is None
                or max(abs(a-cue['start']), abs(b-cue['end'])) > .25):
            _issue(report, 'subtitle_sync', 'Subtitle timing unconfirmed or offset >250 ms', line)
    for ident, line in by_id.items():
        if line.get('subtitle') is True and ident not in seen:
            _issue(report, 'missing_subtitle', 'Requested subtitle missing', line)


def review_movie(path, items, segments, overlays, music, asr):
    if len(items) != len(segments) or not items:
        raise ValueError('Expected one audio report per generated segment')
    report = dict(level='final', mode=items[0][0]['mode'], lines=[], issues=[], keep_start=0.,
                  keep_end=0., sources=[], windows=[], music=music, overlays_sha256=fingerprint(overlays))
    for (item, trim), seg in zip(items, segments):
        a, b = map(float, trim)
        offset = report['keep_end']
        report['keep_end'] = round(offset + b-a, 6)
        num = item['segment']
        window = dict(segment=num, start=offset, end=report['keep_end'],
                      dialogue=bool(item['lines']), expected_audio=_source_expectation(item, a, b))
        report['windows'].append(window)
        if (seg.get('level') != 'segment' or seg.get('segment') != num
                or seg.get('plan_sha256') != fingerprint(item)
                or (seg.get('keep_start'), seg.get('keep_end')) != (a, b)
                or not is_current(seg, seg.get('path'))):
            _issue(report, 'stale_segment', 'Recheck clip bytes, plan and retained trim', window, severity='fail')
            continue
        report['sources'].append({k: seg[k] for k in ('segment', 'path', 'sha256', 'evidence_sha256')})
        if seg['status'] != 'pass':
            for issue in seg['issues']:
                report['issues'].append(dict(issue, origin='segment', raw_start=issue['start'], raw_end=issue['end'],
                                             start=round(offset + max(0, min(b-a, issue['start']-a)), 4),
                                             end=round(offset + max(0, min(b-a, issue['end']-a)), 4)))
        for line in seg['lines']:
            start = line['actual_start'] if line['actual_start'] is not None else line['start']
            end = line['actual_end'] if line['actual_end'] is not None else line['end']
            report['lines'].append(dict(line, start=round(offset+start-a, 6), end=round(offset+end-a, 6),
                                        clip_dbfs=line.get('speech_dbfs')))
    silent_source = all(w['expected_audio'] == 'silent' for w in report['windows'])
    _analyze(path, report, asr, silent_source)
    _subtitle_check(report, overlays)
    if music:
        for line in report['lines']:
            src, mix = line.get('clip_dbfs'), line.get('speech_dbfs')
            detail = 'Listen for music masking; mixed levels do not isolate vocals'
            if src is not None and mix is not None:
                detail += f' (clip {src} dBFS, mix {mix} dBFS)'
            _issue(report, 'mix_masking', detail, line)
    return _seal(report)
