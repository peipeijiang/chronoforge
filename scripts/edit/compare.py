"""Evidence, not an automatic judgement about appearance or speaker identity."""
from scripts.edit.media import cut_pair, probe
from scripts.gate.media import file_hash, require


def comparison(path, manifest, video, work, speech=None):
    source = manifest['source']
    original = path.parent / source['file'] if source.get('file') else None
    source_state = 'missing'
    if original and original.is_file():
        source_state = 'changed' if source.get('sha256') else 'unverified'
        if source.get('sha256') == file_hash(original):
            source_state = 'measured'
    final = probe(video)
    actual_hash = file_hash(video)
    same = manifest.get('output_sha256') == actual_hash
    if speech is not None:
        require(speech.get('sha256') == actual_hash, 'Final speech evidence does not match output')
    elif same:
        speech = manifest.get('final_speech')
    measured = source_state == 'measured'
    base = probe(original) if measured else None
    result = dict(schema='chronoforge.compare/1', revision=manifest['revision'],
                  source_status=source_state, source=base, source_sha256=source.get('sha256'),
                  output=final, output_sha256=actual_hash, output_matches_manifest=same,
                  duration_delta=round(final['duration']-base['duration'], 6) if base else None,
                  fps_delta=round(final['fps']-base['fps'], 5) if base else None,
                  speech_status=speech.get('status') if speech else 'unmeasured',
                  speech_issues=speech.get('issues', []) if speech else [],
                  manual=['product_identity_and_geometry', 'logo_legibility_and_occlusion',
                          'voice_identity_accent_and_timbre', 'lip_sync_and_environment',
                          'music_similarity', 'baked_in_text', 'action_and_cut_match'],
                  unmeasured=[], cuts=[], overlays=[], segments=[])
    if not measured:
        result['unmeasured'] += ['source_duration', 'source_fps', 'source_audio', 'source_frames']
    if not same:
        result['unmeasured'] += ['published_timeline', 'published_caption_layout', 'published_music']
        return result
    if not speech or speech.get('asr') != 'measured':
        result['unmeasured'].append('final_asr')
    if not manifest['protected_regions']:
        result['unmeasured'].append('protected_region_overlap')
    result['mix'] = dict(background=manifest['music_enabled'], volume=manifest['music_volume'],
                         source_has_music=manifest.get('source_has_music'))
    result['source_has_subtitles'] = manifest.get('source_has_subtitles')
    result['protected_regions'] = manifest['protected_regions']
    by_id = {line['id']: line for line in (speech or {}).get('lines', [])}
    result['dialogue'] = [{k: line.get(k) for k in ('id', 'segment', 'start', 'end', 'actual_start',
                           'actual_end', 'actual_text', 'text')} for line in by_id.values()]
    for item in manifest['overlays']:
        line = by_id.get(item.get('line_id'), {})
        delta = None
        if line.get('actual_start') is not None and line.get('actual_end') is not None:
            delta = [round(item[k]-line['actual_'+k], 5) for k in ('start', 'end')]
        result['overlays'].append({**item, 'final_sync_delta': delta,
                                   'target_text_equal': item['text'] == line['text'] if line.get('text') else None})
    result['cut_layout'] = 'top: source before/after; bottom: output before/after. Times are planned, not detected.'
    for i, seg in enumerate(manifest['segments']):
        result['segments'].append(dict(segment=i+1, source=seg['source'], timeline=seg['timeline'],
                                      trim=seg['trim'], actions=seg['actions'], sha256=seg['sha256'],
                                      audio=seg['media']['audio'], speech_status=seg['speech'].get('status', 'unmeasured')))
        # For a single-take film, compare a representative midpoint instead.
        points = [(seg['source'][0], seg['timeline'][0], 'boundary')] if i else []
        if len(manifest['segments']) == 1:
            points.append((seg['source'][1]/2, seg['timeline'][1]/2, 'midpoint'))
        for node in seg['actions']:
            if node.get('type') == 'cut':
                points.append((node['source_time'], node['timeline_time'], 'internal_cut'))
        for a, b, kind in points:
            cut = dict(source_time=a, timeline_time=b, kind=kind, image=None)
            result['cuts'].append(cut)
            if not measured or b is None:
                continue
            times = [max(0, a-1/max(1, base['fps'])), a, max(0, b-1/final['fps']), b]
            name = f'{path.stem}.{actual_hash[:12]}.cut{len(result["cuts"])}.jpg'
            try:
                cut_pair(original, video, times, work/name)
                cut.update(image=name, seek_seconds=times)
            except (OSError, ValueError):
                cut['error'] = 'frame_unavailable'
                result['unmeasured'].append(f'cut_{len(result["cuts"])}_frames')
    return result
