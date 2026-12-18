"""Offline subtitles: one libass renderer for measurement and final frames.

Overlay times are output seconds unless line_id binds them to measured speech.
Protected rectangles use normalized [left, top, width, height]. Unsupported CSS
is rejected rather than silently measuring one layout and rendering another.
"""
import math
import re
import subprocess
from pathlib import Path

from scripts.edit.template import number, span
from scripts.gate.media import require


_STYLE = {'top', 'left', 'width', 'color', 'fontSize', 'fontWeight', 'textAlign', 'fontFamily'}
_COLORS = dict(white='ffffff', black='000000', yellow='ffff00', red='ff0000', blue='0000ff',
               orange='ffa500', green='008000', pink='ffc0cb')


def _px(value, size):
    if isinstance(value, str) and re.fullmatch(r'\d+(?:\.\d+)?(?:%|px)', value):
        return float(value[:-1])*size/100 if value.endswith('%') else float(value[:-2])
    return number(value, 'CSS pixels or percentage')


def _color(value):
    rgb = _COLORS.get(str(value).lower(), str(value).lstrip('#'))
    if len(rgb) == 3:
        rgb = ''.join(c*2 for c in rgb)
    require(re.fullmatch('[0-9a-fA-F]{6}', rgb), 'Use #rrggbb overlay colors')
    return '&H00' + rgb[4:] + rgb[2:4] + rgb[:2]


def _time(seconds):
    ticks = round(seconds*100)
    return f'{ticks//360000}:{ticks//6000%60:02}:{ticks//100%60:02}.{ticks%100:02}'


def align(plan, segments):
    """Never synthesize subtitles from dialogue; only time authored cues."""
    observed = {}
    for seg in segments:
        offset = seg['timeline'][0] - seg['trim'][0]
        for line in seg['speech'].get('lines', []):
            if line.get('actual_start') is not None and line.get('actual_end') is not None:
                require(line['id'] not in observed, 'Ambiguous line_id')
                observed[line['id']] = (round(offset + line['actual_start'], 6),
                                        round(offset + line['actual_end'], 6), line['text'])
    overlays = []
    for item in plan.get('overlays', []):
        row = dict(item, timing='authored')
        if 'line_id' in row:
            key = row['line_id']
            require(key in observed, f'No measured speech timing for subtitle {key}')
            row['start'], row['end'], text = observed[key]
            row.setdefault('text', text)
            row['timing'] = 'measured'
        span([row['start'], row['end']], 'overlay', segments[-1]['timeline'][1])
        require(math.ceil(30*row['end']-1e-7) > math.ceil(30*row['start']-1e-7), 'Overlay shorter than a frame')
        overlays.append(row)
    return overlays


def _cue(item, index, w, h):
    style = item.get('style', {})
    require(isinstance(style, dict) and not set(style)-_STYLE, f'Unsupported overlay style #{index+1}')
    require(item.get('kind', 'subtitle') in ('subtitle', 'sticker'), 'Unknown overlay kind')
    require(type(item.get('pop', False)) is bool, 'pop must be boolean')
    text = item.get('text')
    require(isinstance(text, str) and text.strip() and not re.search(r'[\x00-\x09\x0b-\x1f]', text),
            f'Empty or invalid overlay text #{index+1}')
    # Escape literal user copy, never accept ASS control codes or style lines.
    text = text.replace('\\', '\\⁠').replace('{', r'\{').replace('}', r'\}').replace('\n', r'\N')
    top = _px(style.get('top', '65%'), h)
    left = _px(style.get('left', '8%'), w)
    width = _px(style.get('width', '84%'), w)
    require(0 <= top < h and 0 <= left < w and 0 < width <= w and left+width <= w+.001,
            'Overlay outside canvas')
    font = style.get('fontFamily', 'Arial')
    require(isinstance(font, str) and re.fullmatch(r'[\w .-]{1,80}', font), 'Use a single local font family')
    size = _px(style.get('fontSize', min(w*.062, h*.085)), w)
    require(4 <= size <= h*.25, 'Invalid overlay font size')
    bold = -1 if style.get('fontWeight', 'bold') in ('bold', 'bolder', 600, 700, 800, 900) else 0
    color = _color(style.get('color', 'white'))
    outline = max(1, round(size*.095, 2))
    align_code = {'left': 7, 'center': 8, 'right': 9}.get(style.get('textAlign', 'center'))
    require(align_code, 'Invalid overlay text alignment')
    x = left + (align_code-7)*width/2
    style_row = (f'Style: S{index},{font},{size:.2f},{color},&H00FFFFFF,&H00000000,&H00000000,'
                 f'{bold},0,0,0,100,100,0,0,1,{outline},0,{align_code},{round(left)},{round(w-left-width)},0,1')
    pop = r'\fscx70\fscy70\t(0,120,\fscx110\fscy110)\t(120,190,\fscx100\fscy100)' if item.get('pop') else ''
    payload = f'{{\\pos({x:.2f},{top:.2f}){pop}}}{text}'
    return style_row, payload


def _script(rows, width, height, sample):
    header = (f'[Script Info]\nScriptType: v4.00+\nPlayResX: {width}\nPlayResY: {height}\n'
              'WrapStyle: 0\nScaledBorderAndShadow: yes\n[V4+ Styles]\n'
              'Format: Name,Fontname,Fontsize,PrimaryColour,SecondaryColour,OutlineColour,BackColour,'
              'Bold,Italic,Underline,StrikeOut,ScaleX,ScaleY,Spacing,Angle,BorderStyle,Outline,Shadow,'
              'Alignment,MarginL,MarginR,MarginV,Encoding')
    styles, events = [header], ['[Events]', 'Format: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text']
    for i, row in enumerate(rows):
        style, text = _cue(row, i, width, height)
        styles.append(style)
        a, b = (i*.36, (i+1)*.36) if sample else (row['start'], row['end'])
        events.append(f'Dialogue: {i},{_time(a)},{_time(b)},S{i},,0,0,0,,{text}')
    return '\n'.join(styles + events) + '\n'


def _boxes(folder, rows, w, h):
    # Render 9 frames per layer: full pop animation + settled position. Alpha
    # includes antialiasing, outline and wrapped lines, independent of color.
    (folder/'sample.ass').write_text(_script(rows, w, h, True), encoding='utf-8')
    filters = (f'color=black:s={w}x{h}:r=25,format=rgba,colorchannelmixer=aa=0,'
               'ass=sample.ass:alpha=1,alphaextract,bbox=min_val=1,metadata=mode=print:file=boxes.txt')
    p = subprocess.run(['ffmpeg', '-nostdin', '-v', 'warning', '-f', 'lavfi', '-i', filters,
                        '-frames:v', str(9*len(rows)), '-f', 'null', '-'], cwd=folder, capture_output=True)
    require(not p.returncode, 'Offline subtitles need FFmpeg libass/alphaextract/bbox: ' + p.stderr.decode(errors='replace')[-400:])
    require(b'failed to find any fallback' not in p.stderr.lower(), 'Missing local subtitle glyphs')
    groups = [[] for _ in rows]
    for block in (folder/'boxes.txt').read_text().split('frame:')[1:]:
        index = int(block.split()[0])//9
        if index < len(rows):
            box = dict(re.findall(r'lavfi.bbox.(\w+)=(\d+)', block))
            if box:
                groups[index].append(tuple(int(box[k]) for k in ('x1', 'y1', 'x2', 'y2')))
    for i, group in enumerate(groups):
        require(group, f'No visible glyphs in overlay {i+1}')
        yield [fn(col) for fn, col in zip((min, min, max, max), zip(*group))]


def _intersects(a, b):
    return a[0] <= b[2] and b[0] <= a[2] and a[1] <= b[3] and b[1] <= a[3]


def layout(folder, rows, regions, w, h):
    protected = []
    for rect in regions:
        require(isinstance(rect, list) and len(rect) == 4, 'Expected normalized protected_regions [x,y,w,h]')
        x, y, rw, rh = (number(v, 'protected_regions') for v in rect)
        require(0 <= x < x+rw <= 1 and 0 <= y < y+rh <= 1, 'Invalid protected region')
        protected.append((x*w, y*h, (x+rw)*w, (y+rh)*h))
    if not rows:
        return
    for i, box in enumerate(_boxes(Path(folder), rows, w, h)):
        require(box[0] >= .05*w and box[2] < .95*w and box[1] >= .06*h and box[3] < .86*h,
                f'Overlay {i+1} exceeds safe area; shorten, resize or move it')
        require(not any(_intersects(box, rect) for rect in protected), f'Overlay {i+1} covers protected product region')
        row = rows[i]
        for other in rows[:i]:
            if row['start'] < other['end'] and row['end'] > other['start']:
                require(not _intersects(box, other['bbox']), f'Overlay {i+1} overlaps another layer')
        row['bbox'] = box
    (Path(folder)/'captions.ass').write_text(_script(rows, w, h, False), encoding='utf-8')
