"""Run one or more Codex-authored, reusable shot lists. No paid POST without --run."""
import argparse, base64, fcntl, hashlib, json, math, mimetypes, os, time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from contextlib import suppress
from tempfile import TemporaryDirectory
import requests
from media import ff, finish, duration

H3 = "MiniMax-H3"
CLEAN_FRAME = (
    "【全段画面要求】生成全屏实拍画面。视频1仅参考动作、表情、构图、运镜、切点和节奏。"
    "忽略参考素材中后期叠加的中文及其他语言的硬字幕、标题、价格标签、贴纸和装饰边框。"
    "在原字幕位置自然延续被遮挡的手部、商品和背景纹理，保持主体比例与完整构图。"
    "对白和旁白只通过声音表达，全程无字幕、无文字叠层。保留商品实物的品牌、型号、按键标记与真实界面。\n"
)
MODELS = {H3: 9, "happywan": 50, "seedance-2.5": 30,
          "seedance-2.0": 9, "seedance-2.0-mini": 9, "seedance-2.0-fast": 9}
META = "https://metaso.cn/api/minimax/v2/"
UP = "https://api.lk888.ai/v1/media/"


def uri(path):
    mime = mimetypes.guess_type(path.name)[0]
    return f"data:{mime};base64," + base64.b64encode(path.read_bytes()).decode()


def generate(cache, payload, suffix, revision=0):
    video = payload["model"] in MODELS
    key = os.getenv("METASO_API_KEY") if video else os.getenv("UPDRAMA_API_KEY") or os.getenv("LK888_API_KEY")
    body = json.dumps(payload, ensure_ascii=False).encode()
    if video and len(body) > 64 * 1024**2:
        raise ValueError("Compress references below 64 MiB")
    fingerprint = hashlib.sha256(str(revision).encode() + body).hexdigest()
    output = cache / (fingerprint + suffix)
    with (cache / fingerprint).open("a+") as log:
        fcntl.flock(log, fcntl.LOCK_EX)
        log.seek(0)
        events = log.read().splitlines()

        def record(event):
            log.write(event + "\n")
            log.flush()
            os.fsync(log.fileno())
            events.append(event)

        if output.exists() and output.stat().st_size:
            return output
        if not key:
            raise ValueError("Missing credential for " + payload["model"])
        headers = {"Authorization": "Bearer " + key, "Content-Type": "application/json"}
        while events.count("failed") < 2:
            if not events or events[-1] == "failed":
                record("pending")
                url = META + "video_generation" if video else UP + "generate"
                if video:
                    headers["Idempotency-Key"] = fingerprint + str(events.count("failed"))
                response = requests.post(url, headers=headers, data=body, timeout=120)
                if response.status_code in (400, 422):
                    record("failed")
                    continue
                response.raise_for_status()
                result = response.json()
                task = (result.get("data") or result).get("task_id")
                if task:
                    record(str(task))
            if (task := events[-1]) == "pending":
                raise RuntimeError("Uncertain submission, reconcile " + str(log.name))
            url = META + "query/video_generation/" + task if video else UP + "status?task_id=" + task
            response = requests.get(url, headers=headers, timeout=40)
            response.raise_for_status()
            status = response.json()
            data = status["task"] if video else status
            state = data["status" if video else "state"]
            if state == "failed":
                record("failed")
            elif state in ("succeeded", "success"):
                link = data["content"]["url"] if video else data["result_url"]
                for attempt in range(3):
                    try:
                        download = requests.get(link, timeout=120)
                        download.raise_for_status()
                        if not download.content:
                            raise IOError("Empty media")
                        part = output.with_suffix(".part")
                        part.write_bytes(download.content)
                        part.replace(output)
                        return output
                    except (requests.RequestException, IOError):
                        if attempt == 2:
                            raise RuntimeError("Resume download for " + task) from None
            elif state in ("pending", "queued", "running", "processing", "submitted"):
                time.sleep(8)
            else:
                raise RuntimeError("Unknown status for " + task)
    raise RuntimeError("Two failed attempts for " + fingerprint)


def run(path, pool, paid):
    plan = json.loads(path.read_text())
    root = path.parent
    cache = root / ".chronoforge"
    model = plan.get("model", H3)
    ratio = plan.get("ratio", "9:16")
    source = root / plan["source"]
    if source.resolve() == path.with_suffix(".mp4").resolve():
        raise ValueError("Name the prompt separately from the source video")
    length = duration(source)
    segments = []
    start = 0
    for shot in plan["shots"]:
        end = shot["end"]
        seconds = round(end - start, 6)
        if not min(4, length) - 0.001 <= seconds <= 15 or seconds > 10 and not shot.get("reason"):
            raise ValueError(f"Review cut {start}–{end} and explain any hold over 10s")
        refs = shot.get("refs", plan.get("refs", {}))
        if len(refs) > MODELS[model]:
            raise ValueError("Too many images")
        segments.append((start, seconds, shot, refs))
        start = end
    if length < 2 or not segments or abs(length - start) > 0.05:
        raise ValueError("Cover source exactly once")
    print(path.name, model, [s[1] for s in segments], flush=True)
    if not paid:
        return
    if not os.getenv("METASO_API_KEY"):
        raise ValueError("Missing METASO_API_KEY")
    cache.mkdir(exist_ok=True)
    assets = {}
    for name, image in plan.get("images", {}).items():
        params = dict(aspect_ratio=image.get("ratio", ratio), resolution="2K")
        if image.get("inputs"):
            params["images"] = [uri(assets.get(p, root / p)) for p in image["inputs"]]
        assets[name] = generate(cache, dict(model="tt-image-2.6", prompt=image["prompt"], params=params), ".png")

        alias = root / "assets" / (Path(name).stem + "-" + assets[name].stem[:10] + ".png")
        alias.parent.mkdir(exist_ok=True)
        with suppress(FileExistsError):
            os.link(assets[name], alias)

    def render(segment):
        begin, seconds, shot, refs = segment
        with TemporaryDirectory() as folder:
            clip = Path(folder) / "ref.mp4"
            ff("-ss", begin, "-i", source, "-t", seconds, "-vf", "scale=720:-2,fps=30",
               "-an", "-c:v", "libx264", "-pix_fmt", "yuv420p", clip)
            labels = [f"图片{i}用于{role}" for i, role in enumerate(refs, 1)]
            prompt = CLEAN_FRAME + f"原片{begin}–{shot['end']}秒。替换来源：{'，'.join(labels)}。"
            prompt += plan.get("style", "") + shot["prompt"]
            prompt += "锁定替换身份与商品，禁止还原旧主体、拼图、字幕、贴纸、水印和配乐。"
            files = [("image", assets.get(p, root / p)) for p in refs.values()] + [("video", clip)]
            voice = shot.get("voice", plan.get("voice"))
            if voice:
                files.append(("audio", root / voice))
                prompt += "音频1只参考说话音色，按新台词表演。"
            content = [dict(type="text", text=prompt)]
            for kind, file in files:
                field = kind + "_url"
                content.append({"type": field, field: {"url": uri(file)}, "role": "reference_" + kind})
            payload = dict(model=model, content=content, ratio=ratio, duration=max(4, math.ceil(seconds)),
                           resolution=plan.get("resolution", "768P" if model == H3 else "720p"))
            return generate(cache, payload, ".mp4", shot.get("revision", 0))

    music = None
    if plan.get("music"):
        music = pool.submit(generate, cache, dict(model="suno-v6", prompt=plan["music"],
                            params=dict(mv="v6", make_instrumental="instrumental")), ".mp3")
    jobs = [pool.submit(render, segment) for segment in segments]
    clips = [(job.result(), s[1]) for job, s in zip(jobs, segments)]
    finish(path.with_suffix(".mp4"), clips, music.result() if music else None, plan.get("overlays", []))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("files", nargs="+", type=Path)
    parser.add_argument("--run", action="store_true")
    parser.add_argument("--workers", type=int, default=4)
    args = parser.parse_args()
    with ThreadPoolExecutor(args.workers) as pool, ThreadPoolExecutor(args.workers) as films:
        results = [films.submit(run, p.resolve(), pool, args.run) for p in args.files]
        for result in results:
            result.result()
