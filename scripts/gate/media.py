"""Local-only inputs and the legacy ChronoForge on-the-wire request format."""
import base64
import hashlib
import json
import math
import mimetypes
import subprocess
from dataclasses import dataclass
from pathlib import Path

H3 = 'MiniMax-H3'
MODELS = {H3: 9, 'happywan': 50, 'seedance-2.5': 30,
          'seedance-2.0': 9, 'seedance-2.0-mini': 9, 'seedance-2.0-fast': 9}
RATIOS = {'9:16', '16:9', '1:1', '4:3', '3:4', '21:9'}
MIB = 1024 ** 2
LIMIT = 64 * MIB
# Restrict both protocols and demuxers: no playlists, concat manifests or URL fetches.
LOCAL = ('-protocol_whitelist', 'file,pipe', '-format_whitelist',
         'mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,avi,flv,mpeg,mpegts,wav,mp3,aac,flac,ogg,'
         'image2,image2pipe,png_pipe,jpeg_pipe,webp_pipe,mjpeg')


def digest(data):
    return hashlib.sha256(data).hexdigest()


def file_hash(path):
    h = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(MIB), b''):
            h.update(block)
    return h.hexdigest()


def require(condition, message):
    if not condition:
        raise ValueError(message)


def text(value, name):
    require(isinstance(value, str) and value.strip() and '\x00' not in value, f'Invalid {name}')
    return value


def ff(path, *args, seek=None):
    before = [] if seek is None else ['-ss', str(seek)]
    subprocess.run(['ffmpeg', '-v', 'error', '-xerror', '-nostdin', *before, *LOCAL,
                    '-i', str(path), *map(str, args)], check=True, stderr=subprocess.PIPE)


def inspect_media(path, kind, minimum=0, *, decode=True):
    require(path.is_file() and path.stat().st_size, f'Missing/empty {kind}: {path}')
    try:
        info = json.loads(subprocess.check_output([
            'ffprobe', '-v', 'error', *LOCAL, '-of', 'json', '-show_entries',
            'stream=codec_type,codec_name,width,height,duration:format=duration,format_name',
            str(path)], stderr=subprocess.PIPE))
        track = 'audio' if kind in ('music', 'voice') else 'video'
        stream = next(s for s in info['streams'] if s['codec_type'] == track)
        if kind == 'image':
            require(stream['codec_name'] in ('png', 'mjpeg', 'webp') and
                    info['format']['format_name'] in ('png_pipe', 'jpeg_pipe', 'webp_pipe', 'image2', 'mjpeg'),
                    f'Expected PNG/JPEG/WebP: {path}')
            require(0 < stream['width'] * stream['height'] <= 64_000_000, f'Invalid image size: {path}')
            duration = 0
        else:
            duration = float(stream.get('duration') or info['format']['duration'])
            require(math.isfinite(duration) and duration > 0 and duration + .05 >= minimum,
                    f'Short/invalid {kind}: {path}')
            if kind == 'voice':
                require(2 <= duration <= 15, f'Voice must be 2–15 seconds: {path}')
            if kind == 'video':
                require(stream['codec_name'] not in ('png', 'mjpeg', 'webp') or
                        'mov' in info['format']['format_name'], f'Expected video: {path}')
        if decode:
            ff(path, '-map', '0:a:0' if track == 'audio' else '0:v:0', '-f', 'null', '-')
        return duration
    except (KeyError, StopIteration, subprocess.CalledProcessError, json.JSONDecodeError) as exc:
        raise ValueError(f'Invalid {kind}: {path}') from exc


class AnchorUnavailable(ValueError):
    """An existing clip can still be reviewed but cannot supply a voice sample."""


@dataclass(frozen=True)
class Asset:
    kind: str
    name: str
    path: Path = None
    sha256: str = None
    dependency: str = None
    seconds: float = 0

    def describe(self):
        return dict(kind=self.kind, name=self.name, sha256=self.sha256,
                    dependency=self.dependency, seconds=self.seconds)

    def read(self, resolved, folder):
        path = self.path
        if self.dependency:
            path, expected = resolved[self.dependency]
            require(file_hash(path) == expected, f'Changed dependency: {self.name}')
            if self.kind == 'voice':
                # The only accepted synthetic sample is audio taken from the pinned anchor.
                sample = folder / 'anchor.wav'
                try:
                    ff(path, '-map', '0:a:0', '-t', self.seconds, '-ar', 16000,
                       '-ac', 1, '-c:a', 'pcm_s16le', sample)
                    inspect_media(sample, 'voice')
                except (subprocess.CalledProcessError, ValueError) as exc:
                    raise AnchorUnavailable(f'No usable audio in {self.name}') from exc
                path = sample
        require(path.stat().st_size <= LIMIT, f'Oversize reference: {self.name}')
        data = path.read_bytes()
        if self.sha256:
            require(digest(data) == self.sha256, f'Changed asset: {self.name}')
        if self.kind == 'image':
            require(len(data) <= 30 * MIB, f'Oversize image: {self.name}')
        if self.kind == 'voice':
            require(len(data) <= 15 * MIB, f'Oversize voice: {self.name}')
        mime = mimetypes.guess_type(path.name)[0]
        require(mime and mime.startswith({'voice': 'audio'}.get(self.kind, self.kind) + '/'),
                f'Unsupported file extension: {self.name}')
        return f'data:{mime};base64,' + base64.b64encode(data).decode(), digest(data)


def body_for(request, resolved, folder, voice=None):
    """Preserve JSON key order and spacing: old cache keys hash these exact bytes."""
    data = request.payload
    refs, hashes = [], []
    used = 0
    for asset in request.assets:
        if asset.dependency and asset.dependency not in resolved:
            refs.append(None)
            continue
        uri, sha = asset.read(resolved, folder)
        if asset.kind == 'voice' and voice is not None:
            require(file_hash(Path(voice)) == sha, 'Unapproved voice override')
        hashes.append(sha)
        used += len(uri)
        require(used <= LIMIT, 'Compress references below 64 MiB')
        refs.append(uri)
    if voice is not None:
        require(sum(a.kind == 'voice' for a in request.assets) == 1, 'Unexpected voice override')
    if request.kind == 'video':
        content = [dict(type='text', text=data['prompt'])]
        for asset, uri in zip(request.assets, refs):
            kind = 'audio' if asset.kind == 'voice' else asset.kind
            field = kind + '_url'
            content.append({'type': field, field: {'url': uri}, 'role': 'reference_' + kind})
        payload = dict(model=data['model'], content=content, ratio=data['ratio'],
                       duration=data['duration'], resolution=data['resolution'])
    else:
        params = dict(data['params'])
        if refs:
            params['images'] = refs
        payload = dict(model=data['model'], prompt=data['prompt'], params=params)
    body = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode()
    require(len(body) <= LIMIT, 'Request exceeds 64 MiB')
    if None in refs:
        return None, None, hashes
    return body, digest(str(request.revision).encode() + body), hashes
