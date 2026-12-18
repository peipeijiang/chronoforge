import json, os, shutil, subprocess
from pathlib import Path
from tempfile import TemporaryDirectory


def ff(*args):
    subprocess.run(["ffmpeg", "-v", "error", "-xerror", "-nostdin", *map(str, args)], check=True)


def probe(path):
    return json.loads(subprocess.check_output(["ffprobe", "-v", "error", "-of", "json",
        "-show_entries", "stream=codec_type,width,height,duration:format=duration", path]))


def duration(path):
    data = probe(path)
    video = next(s for s in data["streams"] if s["codec_type"] == "video")
    return float(video.get("duration", data["format"]["duration"]))


def finish(output, clips, music, overlays):
    if output.exists() and not (output.parent / ".chronoforge" / output.name).is_symlink():
        raise FileExistsError(f"Choose another prompt filename to protect {output}")
    with TemporaryDirectory(dir=output.parent) as folder:
        work = Path(folder)
        inputs, graph, labels = [], [], []
        width, height = None, None
        for i, (path, seconds) in enumerate(clips):
            streams = probe(path)["streams"]
            video = next(s for s in streams if s["codec_type"] == "video")
            if duration(path) + 0.05 < seconds:
                raise ValueError(f"Short clip {i+1}")
            if not width:
                width, height = video["width"], video["height"]
            inputs.extend(["-i", path])
            audio = f"[{i}:a]" if any(s["codec_type"] == "audio" for s in streams) else "anullsrc,"
            graph.append(f"[{i}:v]scale={width}:{height},setsar=1,fps=30,trim=duration={seconds},setpts=PTS-STARTPTS[v{i}]")
            graph.append(f"{audio}aresample=48000,aformat=channel_layouts=stereo,apad,atrim=duration={seconds},asetpts=PTS-STARTPTS[a{i}]")
            labels.append(f"[v{i}][a{i}]")
        graph.append("".join(labels) + f"concat=n={len(clips)}:v=1:a=1[v][a]")
        sound = "[a]"
        if music:
            inputs.extend(["-stream_loop", "-1", "-i", music])
            graph += ["[a]asplit[voice][key]", f"[{len(clips)}:a]volume=0.23[bg]",
                      "[bg][key]sidechaincompress=threshold=0.035:ratio=5[duck]",
                      "[voice][duck]amix=duration=first:normalize=0,alimiter=limit=0.95[mix]"]
            sound = "[mix]"
        public = work / "public"
        public.mkdir()
        cut = public / "cut.mp4"
        ff(*inputs, "-filter_complex", ";".join(graph), "-map", "[v]", "-map", sound,
           "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-movflags", "+faststart", cut)
        if overlays:
            modules = Path.home() / ".local/share/chronoforge-remotion/node_modules"
            (work / "node_modules").symlink_to(modules)
            shutil.copy(Path(__file__).resolve().parent.parent / "overlay.jsx", work)
            config = dict(width=width, height=height, frames=round(duration(cut)*30), overlays=overlays)
            (work / "config.json").write_text(json.dumps(config))
            cut = work / "render.mp4"
            browser = next(modules.glob(".remotion/chrome-headless-shell/*/*/chrome-headless-shell"))
            subprocess.run([modules / ".bin/remotion", "render", "overlay.jsx", "Film", cut,
                            f"--browser-executable={browser}", "--log=error", "--concurrency=3"], cwd=work, check=True)
        marker = output.parent / ".chronoforge" / output.name
        if not marker.is_symlink():
            marker.symlink_to(Path("..") / output.name)
        os.replace(cut, output)
    print(output, flush=True)
