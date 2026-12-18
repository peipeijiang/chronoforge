"""Local-only FFmpeg post. No provider imports and no browser downloads."""
from fractions import Fraction
import json
import math
import re
import subprocess

from scripts.gate.media import LOCAL, require


def _run(args, folder=None, level='error'):
    try:
        return subprocess.run(['ffmpeg', '-hide_banner', '-v', level, '-nostdin', '-xerror', *map(str, args)],
                              cwd=folder, check=True, capture_output=True)
    except subprocess.CalledProcessError as exc:
        raise ValueError('FFmpeg: ' + exc.stderr.decode(errors='replace')[-700:]) from exc


def probe(path):
    require(path.is_file() and path.stat().st_size, f'Missing/empty clip: {path}')
    try:
        fields = 'stream=codec_type,width,height,duration,avg_frame_rate,start_time:format=duration'
        info = json.loads(subprocess.check_output(['ffprobe', '-v', 'error', *LOCAL,
                          '-of', 'json', '-show_entries', fields, str(path)], stderr=subprocess.PIPE))
        video = next(s for s in info['streams'] if s['codec_type'] == 'video')
        audio = next((s for s in info['streams'] if s['codec_type'] == 'audio'), None)
        seconds = float(video.get('duration') or info['format']['duration'])
        require(0 < seconds < math.inf, 'Invalid video duration')
        result = dict(duration=seconds, width=video['width'], height=video['height'],
                      fps=round(float(Fraction(video['avg_frame_rate'])), 5), audio=audio is not None)
        if audio:
            result['audio_duration'] = float(audio.get('duration') or info['format']['duration'])
            result['audio_offset'] = float(audio.get('start_time', 0)) - float(video.get('start_time', 0))
            result['av_end_delta'] = round(result['audio_duration'] + result['audio_offset'] - seconds, 6)
        return result
    except (subprocess.CalledProcessError, KeyError, StopIteration, ValueError, ZeroDivisionError) as exc:
        raise ValueError(f'Invalid clip: {path}') from exc


def level_db(path, start, end):
    result = _run([*LOCAL, '-i', path, '-map', '0:a:0', '-af',
                   f'atrim=start={start}:end={end},volumedetect', '-f', 'null', '-'], level='info')
    match = re.search(rb'mean_volume: ([-0-9.]+) dB', result.stderr)
    return float(match.group(1)) if match else -math.inf


def render(work, paths, segments, music, volume, overlays):
    """Allocate video frames by *cumulative* boundaries, avoiding N-shot drift."""
    w, h = (segments[0]['media'][k] for k in ('width', 'height'))
    args, graph, labels = [], [], []
    has_voice = any(s['media']['audio'] and not s.get('silent_audio') for s in segments)
    for i, (path, seg) in enumerate(zip(paths, segments)):
        args += [*LOCAL, '-i', path]
        a, b = seg['trim']
        frames = round(seg['timeline'][1]*30) - round(seg['timeline'][0]*30)
        require(frames > 0, f'Empty shot {i+1}')
        # fps before trimming provides a defined 30 Hz grid even for low-fps inputs.
        graph.append(f'[{i}:v:0]setpts=PTS-STARTPTS,fps=30,trim=start_frame={round(a*30)},'
                     f'setpts=PTS-STARTPTS,scale={w}:{h}:force_original_aspect_ratio=decrease,'
                     f'pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1,tpad=stop_mode=clone:stop_duration=0.06,'
                     f'trim=end_frame={frames}[v{i}]')
        labels.append(f'[v{i}]')
        if has_voice:
            audio = seg['media']['audio'] and not seg.get('silent_audio')
            # No silent substitutes for missing sound. A trackless segment is
            # allowed only for a verified silent source and explicit no dialogue.
            src = f'[{i}:a:0]' if audio else 'anullsrc=r=48000:cl=stereo,'
            graph.append(f'{src}aresample=48000,aformat=channel_layouts=stereo,asetpts=PTS-STARTPTS,'
                         f'atrim=start={a}:end={b},asetpts=PTS-STARTPTS,'
                         f'apad=pad_dur=0.06,atrim=end_sample={round((b-a)*48000)}[a{i}]')
    graph.append(''.join(labels) + f'concat=n={len(paths)}:v=1:a=0[v]')
    video = '[v]'
    if overlays:
        graph.append('[v]ass=captions.ass[captioned]')
        video = '[captioned]'
    sound = None
    if has_voice:
        graph.append(''.join(f'[a{i}]' for i in range(len(paths))) + f'concat=n={len(paths)}:v=0:a=1[voice]')
        sound = '[voice]'
    if music:
        length = segments[-1]['timeline'][1]
        args += ['-stream_loop', '-1', *LOCAL, '-i', music]
        graph.append(f'[{len(paths)}:a:0]aresample=48000,aformat=channel_layouts=stereo,'
                     f'atrim=duration={length},asetpts=PTS-STARTPTS,volume={volume},asetnsamples=n=1024:p=0[bg]')
        if has_voice:
            # Identical framing on both sides of sidechaincompress prevents
            # scheduler-dependent last-block truncation on repeated exports.
            graph += ['[voice]asetnsamples=n=1024:p=0,asplit[direct][key]', '[bg][key]sidechaincompress=threshold=0.035:ratio=5[duck]',
                      '[direct][duck]amix=duration=first:normalize=0,alimiter=limit=0.95:latency=1:level=0[mix]']
            sound = '[mix]'
        else:
            sound = '[bg]'
    args += ['-filter_complex_threads', '1', '-filter_complex', ';'.join(graph), '-map', video]
    if sound:
        args += ['-map', sound, '-c:a', 'aac', '-b:a', '192k']
    output = work/'film.mp4'
    _run([*args, '-map_metadata', '-1', '-map_chapters', '-1', '-c:v', 'libx264', '-threads:v', '2',
          '-pix_fmt', 'yuv420p', '-r', '30', '-movflags', '+faststart', output], work)
    info = probe(output)
    require(abs(info['duration'] - segments[-1]['timeline'][1]) <= .05 and info['fps'] == 30,
            'Invalid exported duration or frame rate')
    require(info['audio'] == bool(sound) and abs(info.get('av_end_delta', 0)) <= .06, 'Exported A/V mismatch')
    return output


def cut_pair(source, output, before_after, dest):
    """A small sheet per boundary. Each row: last instant before, first after."""
    args, graph = [], []
    for i, (path, at) in enumerate(zip([source, source, output, output], before_after)):
        args += ['-ss', max(0, at), *LOCAL, '-i', path]
        graph.append(f'[{i}:v:0]trim=end_frame=1,setpts=PTS-STARTPTS,'
                     'scale=240:320:force_original_aspect_ratio=decrease,'
                     f'pad=240:320:(ow-iw)/2:(oh-ih)/2,setsar=1,format=yuv420p[p{i}]')
    graph.append('[p0][p1][p2][p3]xstack=inputs=4:layout=0_0|240_0|0_320|240_320[sheet]')
    _run([*args, '-filter_complex', ';'.join(graph), '-map', '[sheet]', '-frames:v', '1', '-q:v', '3', dest])
    require(dest.is_file() and dest.stat().st_size, 'No decodable frame at this boundary')
