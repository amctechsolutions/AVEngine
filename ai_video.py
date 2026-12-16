#!/usr/bin/env python3
"""
AI video clips (fal.ai image-to-video / text-to-video) for `"ai": true` scenes, behind a hard spend gate.

  python3 ai_video.py estimate specs/x.json [--model M] [--seconds S]
  python3 ai_video.py generate specs/x.json --scenes 2,5 --model M --max-usd 1.50 --confirm-spend [--out-dir DIR]

`estimate` is free (no network, no key). `generate` refuses, before reading any key or touching the network, unless
ALL hold: --confirm-spend given, estimate of the uncached scenes <= --max-usd, AVENGINE_NO_SPEND is not set, and the
no-spend flag (this module's NO_SPEND, or viral_custom's NO_SPEND/DRY_RUN when that module is loaded) is off.
Without --confirm-spend it prints the estimate and exits 2.

Per scene it prefers image-to-video from the scene's cached approved still (same cache viral_custom writes), else
text-to-video from the prompt. Clips are normalised to 1080x1920, 30 fps, no audio, and cached in
~/faceless_content/ai_video_cache/<id>.mp4 with a provenance record <id>.json (for AI disclosure / C2PA).
Scene numbers are 1-based, matching viral_custom's "scene i/N" logs.
"""
import argparse, base64, hashlib, json, math, os, re, shutil, subprocess, sys, tempfile, time
from datetime import datetime, timezone
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent
MODELS_FILE = ROOT / "ai_video_models.json"
IMG_CACHE = Path.home() / "faceless_content" / "image_cache"   # written by viral_custom (runpod_* and fal stills)
CACHE = Path.home() / "faceless_content" / "ai_video_cache"
QUEUE = "https://queue.fal.run"
# must equal viral_custom.STYLE: the still cache is keyed by prompt + STYLE (a test checks they match)
STYLE = ", cinematic vertical shot, dramatic lighting, 4k photorealistic, highly detailed"
MOTION = ", slow cinematic camera move, natural motion, photorealistic, vertical 9:16"
WPS = 2.6            # narration words per second (ElevenLabs at speed 1.06); used only when the spec has no timing
FADE = 0.30          # finishing.FADE: every scene but the last is extended by the crossfade
DEFAULT_SECONDS = 5.0
MIN_SECONDS = 1.0
W, H, FPS = 1080, 1920, 30
POLL_INTERVAL = 5.0
POLL_TIMEOUT = 900.0
NO_SPEND = False     # set by a caller (e.g. viral_custom --no-spend) to forbid any paid call

HERO_KEYFRAME_MODEL = "fal-ai/flux-pro/v1.1"
HERO_KEYFRAME_SIZE = {"width": 800, "height": 1440}  # max 1440px vertical ~9:16 (not 576x1024 portrait_16_9)
HERO_KEYFRAME_PRICE_USD = 0.04   # per ~1.15 MP image (~$0.04-0.05)
HERO_DEFAULT_COUNT = 3
HERO_BASE_SEEDS = (101, 202, 303)


class SpendRefused(Exception):
    """generate() would spend money and a gate said no. Nothing was submitted."""


class GenerationFailed(Exception):
    """fal reported a failed request, or the result could not be downloaded."""


class FalError(GenerationFailed):
    """fal finished the request and reported it failed (safe to resubmit later)."""


class PollTimeout(GenerationFailed):
    """The request did not complete in time (it may still bill: request id kept in <id>.pending.json)."""


# ---------- models / spec ----------

def load_models(path=None):
    return json.loads(Path(path or MODELS_FILE).read_text())


def get_model(name=None, models=None):
    models = models or load_models()
    name = name or models["default"]
    if name in ("best_quality", "quality"):
        name = models["best_quality"]
    if name not in models["models"]:
        raise SpendRefused(f"unknown model '{name}'; known: {', '.join(sorted(models['models']))}")
    return name, models["models"][name]


def allowed_seconds(m, need):
    """Smallest allowed clip length >= need. Returns (seconds, capped): capped=True when need exceeds the model max."""
    d = m["durations"]
    if d["type"] == "enum":
        vals = sorted(d["values"])
        for v in vals:
            if v + 1e-9 >= need:
                return float(v), False
        return float(vals[-1]), True
    lo, hi, step = d["min"], d["max"], d.get("step", 1)
    if need > hi + 1e-9:
        return float(hi), True
    s = max(lo, math.ceil(round(need / step, 6)) * step)
    return round(float(s), 3), False


def priced_seconds(m, bill):
    """Seconds the estimate charges for. Conservative: billing granularity is unverified, so models that take a float
    duration are priced on ceil(requested + documented overrun) (MiniMax output can run ~0.7 s long)."""
    if m.get("duration_format") == "float":
        return float(math.ceil(bill + m.get("overrun_seconds", 0.0) - 1e-9))
    return bill


def scene_seconds(spec, idx):
    """(seconds, method) the picture of scene idx (0-based) must cover."""
    segs = spec["segments"]
    s = segs[idx]
    last = idx == len(segs) - 1
    for k in ("seconds", "duration"):
        if isinstance(s.get(k), (int, float)) and s[k] > 0:
            return float(s[k]), "spec"
    words = len((s.get("text") or "").split())
    if not words:
        return DEFAULT_SECONDS, "default"
    return round(max(words / WPS, MIN_SECONDS) + (0.0 if last else FADE), 2), "words"


def ai_scenes(spec):
    return [i for i, s in enumerate(spec.get("segments", [])) if s.get("ai")]


def still_for(seg):
    """Pinned photo (`seg['image']`) or cached approved still for this segment, or None."""
    img = seg.get("image")
    if img:
        p = Path(str(img)).expanduser()
        if p.is_file():
            return p
    p = seg.get("prompt") or ""
    h = hashlib.sha256((p + STYLE).encode()).hexdigest()[:16]
    for c in (IMG_CACHE / f"runpod_{h}.jpg", IMG_CACHE / f"{h}.jpg"):
        if c.exists() and c.stat().st_size > 10000:
            return c
    return None


def video_prompt(seg):
    return seg.get("video_prompt") or ((seg.get("prompt") or seg.get("text") or "") + MOTION)


def file_hash(p):
    return hashlib.sha256(Path(p).read_bytes()).hexdigest() if p else None


def hero_scene_index(spec):
    """Return 0-based index of the single `"hero": true` segment, or None. Refuses >1 hero scene."""
    if isinstance(spec, (str, Path)):
        spec = json.loads(Path(spec).read_text())
    hits = [i for i, s in enumerate(spec.get("segments", [])) if s.get("hero")]
    if len(hits) > 1:
        raise SpendRefused(f"at most 1 hero scene allowed per video (found scenes {[h + 1 for h in hits]})")
    return hits[0] if hits else None


def hero_cache_path(prompt, seed, model=HERO_KEYFRAME_MODEL):
    key = json.dumps([model, prompt, int(seed), HERO_KEYFRAME_SIZE], sort_keys=True)
    h = hashlib.sha256(key.encode()).hexdigest()[:16]
    return IMG_CACHE / f"hero_{h}.jpg"


def estimate_hero_keyframes(spec, count=HERO_DEFAULT_COUNT, seed_offset=0, model=HERO_KEYFRAME_MODEL):
    """Free estimate for generating `count` hero keyframe candidate stills via FLUX 1.1 Pro."""
    if isinstance(spec, (str, Path)):
        spec = json.loads(Path(spec).read_text())
    idx = hero_scene_index(spec)
    if idx is None:
        return {"model": model, "scene": None, "prompt": "", "candidates": [], "total_usd": 0.0, "due_usd": 0.0}
    seg = spec["segments"][idx]
    prompt = (seg.get("prompt") or seg.get("text") or "") + STYLE
    seeds = [HERO_BASE_SEEDS[k % len(HERO_BASE_SEEDS)] + int(seed_offset) * 1000 + (k // len(HERO_BASE_SEEDS)) * 17
             for k in range(int(count))]
    cands = []
    for k, sd_val in enumerate(seeds, 1):
        cp = hero_cache_path(prompt, sd_val, model)
        cached = cp.exists() and cp.stat().st_size > 1000
        cands.append({
            "index": k,
            "seed": sd_val,
            "cache_path": str(cp),
            "cached": cached,
            "usd": round(HERO_KEYFRAME_PRICE_USD, 4),
        })
    return {
        "model": model,
        "scene": idx + 1,
        "prompt": prompt,
        "candidates": cands,
        "total_usd": round(sum(c["usd"] for c in cands), 4),
        "due_usd": round(sum(c["usd"] for c in cands if not c["cached"]), 4),
    }


def _fal_generate_still(model, prompt, seed, key):
    """Generate one high-res vertical still via fal queue API. Returns raw image bytes."""
    payload = {
        "prompt": prompt,
        "image_size": HERO_KEYFRAME_SIZE,
        "num_images": 1,
        "seed": int(seed),
        "enable_safety_checker": True,
    }
    job = submit(model, payload, key)
    res = poll(job, key, interval=2.0, timeout=300.0)
    imgs = (res.get("images") or []) if isinstance(res, dict) else []
    url = imgs[0].get("url") if imgs and isinstance(imgs[0], dict) else None
    if not url:
        raise GenerationFailed("hero keyframe result has no images[0].url")
    r = requests.get(url, timeout=120)
    r.raise_for_status()
    return r.content


def generate_hero_keyframes(spec_path, out_dir, max_usd, confirm_spend=False, count=HERO_DEFAULT_COUNT,
                            seed_offset=0, model=HERO_KEYFRAME_MODEL, still_fn=None, log=print):
    """Generate up to `count` FLUX 1.1 Pro hero keyframe candidates behind the same spend gate as generate().
    Writes `<out_dir>/hero/cand_{1..N}.jpg` and `<out_dir>/hero/hero.json`.
    """
    est = estimate_hero_keyframes(spec_path, count=count, seed_offset=seed_offset, model=model)
    why = no_spend_reason()
    if why:
        raise SpendRefused(f"no-spend: {why}")
    if est["scene"] is None or not est["candidates"]:
        raise SpendRefused("spec has no hero: true scene")
    if not confirm_spend:
        raise SpendRefused(f"estimate ${est['due_usd']:.2f}: pass confirm_spend=True / --confirm-spend to spend it")
    if max_usd is None or not isinstance(max_usd, (int, float)) or max_usd <= 0:
        raise SpendRefused("max_usd must be a positive number")
    if est["due_usd"] > max_usd + 1e-9:
        raise SpendRefused(f"estimate ${est['due_usd']:.2f} is over the budget ${max_usd:.2f}")

    todo = [c for c in est["candidates"] if not c["cached"]]
    key = _load_fal_key() if (todo and still_fn is None) else None
    if todo and still_fn is None and not key:
        raise SpendRefused("no fal key available from the repo's key loader")

    IMG_CACHE.mkdir(parents=True, exist_ok=True)
    hero_dir = Path(out_dir) / "hero"
    hero_dir.mkdir(parents=True, exist_ok=True)

    fn = still_fn or _fal_generate_still
    records = []
    for c in est["candidates"]:
        cp = Path(c["cache_path"])
        if c["cached"]:
            log(f"📦 [Hero still cache hit] cand_{c['index']} (seed {c['seed']})")
        else:
            log(f"🎨 hero cand_{c['index']}: {model} seed={c['seed']} ≈ ${c['usd']:.3f}")
            try:
                raw = fn(model, est["prompt"], c["seed"], key)
                if not raw or len(raw) < 100:
                    raise GenerationFailed("hero keyframe image too small")
                cp.write_bytes(raw)
            except GenerationFailed:
                raise
            except Exception as e:
                raise GenerationFailed(f"hero cand_{c['index']}: {type(e).__name__}: {_redact(e, key)[:300]}")
        dst = hero_dir / f"cand_{c['index']}.jpg"
        shutil.copy2(cp, dst)
        sha = file_hash(dst)
        records.append({
            "index": c["index"],
            "seed": c["seed"],
            "file": str(dst),
            "cache_path": str(cp),
            "sha256": sha,
            "cost_usd": 0.0 if c["cached"] else c["usd"],
            "usd_estimate": c["usd"],
            "cached": c["cached"],
        })

    doc = {
        "scene": est["scene"],
        "model": model,
        "prompt": est["prompt"],
        "spec": str(spec_path),
        "created": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "total_usd": round(sum(r["cost_usd"] for r in records), 4),
        "candidates": records,
    }
    (hero_dir / "hero.json").write_text(json.dumps(doc, indent=2))
    # Append-only spend log so re-rolls never overwrite prior rounds' estimated spend
    if doc["total_usd"] > 0:
        ledger_p = hero_dir / "hero_ledger.jsonl"
        entry = {"created": doc["created"], "scene": doc["scene"], "model": doc["model"],
                 "total_usd": doc["total_usd"], "spec": doc["spec"],
                 "seeds": [r["seed"] for r in records if not r["cached"]]}
        with open(ledger_p, "a", encoding="utf-8") as fp:
            fp.write(json.dumps(entry) + "\n")
    return doc


def clip_id(model_name, prompt, img_hash, seconds, take=1):
    if int(take) == 1:
        key = json.dumps([model_name, prompt, img_hash, round(float(seconds), 3)])
    else:
        key = json.dumps([model_name, prompt, img_hash, round(float(seconds), 3), int(take)])
    return hashlib.sha256(key.encode()).hexdigest()[:16]


def _plan(spec, model_name, m, idxs, seconds=None, takes=1, seed_offset=0, source_image_override=None):
    rows = []
    n_takes = max(1, int(takes))
    for i in idxs:
        seg = spec["segments"][i]
        need, how = (float(seconds), "override") if seconds else scene_seconds(spec, i)
        bill, capped = allowed_seconds(m, need)
        img = Path(source_image_override) if source_image_override else still_for(seg)
        mode = "i2v" if img and m["endpoints"].get("i2v") else "t2v"
        if not m["endpoints"].get(mode):
            mode = None
        prompt = video_prompt(seg)
        for t_idx in range(n_takes):
            take_num = 1 + int(seed_offset) + t_idx
            cid = clip_id(model_name, prompt, file_hash(img), bill, take=take_num)
            cached = (CACHE / f"{cid}.mp4").exists() and (CACHE / f"{cid}.json").exists()
            rows.append({"scene": i + 1, "take": take_num, "label": seg.get("label", ""), "need_seconds": need,
                         "seconds_from": how, "seconds": bill, "capped": capped, "model": model_name, "mode": mode,
                         "endpoint": m["endpoints"].get(mode) if mode else None, "resolution": m.get("resolution"),
                         "source_image": str(img) if img else None, "prompt": prompt, "id": cid, "cached": cached,
                         "usd": round(priced_seconds(m, bill) * m["price_per_second_usd"], 4)})
    return rows


def estimate(spec, model=None, seconds=None, scenes=None, takes=1, seed_offset=0, source_image_override=None):
    """Cost of the spec's ai scenes (or `scenes`, 1-based). Free: no network, no key.
    total_usd = every listed scene; due_usd = only scenes not already cached (what generate would spend)."""
    if isinstance(spec, (str, Path)):
        spec = json.loads(Path(spec).read_text())
    name, m = get_model(model)
    idxs = ai_scenes(spec) if scenes is None else [n - 1 for n in scenes]
    for i in idxs:
        if not 0 <= i < len(spec.get("segments", [])):
            raise SpendRefused(f"scene {i + 1} does not exist (spec has {len(spec.get('segments', []))})")
    rows = _plan(spec, name, m, idxs, seconds, takes=takes, seed_offset=seed_offset,
                 source_image_override=source_image_override)
    return {"model": name, "price_per_second_usd": m["price_per_second_usd"], "resolution": m.get("resolution"),
            "scenes": rows, "total_usd": round(sum(r["usd"] for r in rows), 4),
            "due_usd": round(sum(r["usd"] for r in rows if not r["cached"]), 4),
            "verify": m.get("verify", [])}


# ---------- spend gate ----------

def no_spend_reason():
    if os.environ.get("AVENGINE_NO_SPEND", "").strip().lower() not in ("", "0", "false", "no"):
        return "AVENGINE_NO_SPEND is set"
    if NO_SPEND:
        return "ai_video.NO_SPEND is set"
    mains = [sys.modules.get("viral_custom")]
    mm = sys.modules.get("__main__")   # `python3 viral_custom.py ...` registers the renderer as __main__
    if mm is not None and str(getattr(mm, "__file__", "") or "").endswith("viral_custom.py"):
        mains.append(mm)
    for vc in mains:
        if vc is not None and (getattr(vc, "NO_SPEND", False) or getattr(vc, "DRY_RUN", False)):
            return "viral_custom no-spend/dry-run is on"
    return None


def check_gate(est, max_usd, confirm_spend):
    """Raise SpendRefused unless spending est['due_usd'] is allowed. Order: flags, confirm, budget, sanity."""
    why = no_spend_reason()
    if why:
        raise SpendRefused(f"no-spend: {why}")
    if not est["scenes"]:
        raise SpendRefused("no ai scenes to generate")
    bad = [r["scene"] for r in est["scenes"] if not r["mode"]]
    if bad:
        raise SpendRefused(f"model {est['model']} has no usable endpoint (no text-to-video and no cached still) for scenes {bad}")
    if not confirm_spend:
        raise SpendRefused(f"estimate ${est['due_usd']:.2f}: pass confirm_spend=True / --confirm-spend to spend it")
    if max_usd is None or not isinstance(max_usd, (int, float)) or max_usd <= 0:
        raise SpendRefused("max_usd must be a positive number")
    if est["due_usd"] > max_usd + 1e-9:
        raise SpendRefused(f"estimate ${est['due_usd']:.2f} is over the budget ${max_usd:.2f}")


# ---------- fal queue ----------

def _load_fal_key():
    from ai_video_engine import load_keys   # same loader viral_custom.fal_image uses
    return load_keys().get("fal")


def _redact(text, key):
    text = str(text)
    return text.replace(key, "***") if key else text


def build_payload(m, row):
    sec = row["seconds"]
    fmt = m.get("duration_format", "int")
    dur = {"string": str(int(sec)), "int": int(sec), "float": float(sec), "s_suffix": f"{int(sec)}s"}[fmt]
    p = {"prompt": row["prompt"], "duration": dur}
    if m.get("resolution"):
        p["resolution"] = m["resolution"]
    p.update(m.get("audio", {}))          # audio OFF: the narration is ours, and audio doubles some prices
    p.update(m.get("extra_input", {}))
    if row["mode"] == "i2v":
        img = Path(row["source_image"])
        cap = m.get("max_image_bytes")
        if cap and img.stat().st_size > cap:
            raise GenerationFailed(f"still {img.name} is over the model's {cap} byte limit")
        p[m.get("image_field", "image_url")] = "data:image/jpeg;base64," + base64.b64encode(img.read_bytes()).decode()
        if m.get("i2v_aspect_ratio"):
            p["aspect_ratio"] = m["i2v_aspect_ratio"]
    elif m.get("t2v_aspect_ratio"):
        p["aspect_ratio"] = m["t2v_aspect_ratio"]
    return p


def _app_base(endpoint):
    return f"{QUEUE}/{'/'.join(endpoint.split('/')[:2])}"


def submit(endpoint, payload, key, timeout=60):
    r = requests.post(f"{QUEUE}/{endpoint}", json=payload, timeout=timeout,
                      headers={"Authorization": f"Key {key}", "Content-Type": "application/json"})
    if r.status_code >= 400:
        raise GenerationFailed(f"submit HTTP {r.status_code}: {_redact(r.text[:300], key)}")
    j = r.json()
    if not j.get("request_id"):
        raise GenerationFailed("submit returned no request_id")
    base = _app_base(endpoint)
    j.setdefault("status_url", f"{base}/requests/{j['request_id']}/status")
    j.setdefault("response_url", f"{base}/requests/{j['request_id']}")
    j.setdefault("cancel_url", f"{base}/requests/{j['request_id']}/cancel")
    return j


def poll(job, key, interval=POLL_INTERVAL, timeout=POLL_TIMEOUT, sleep=None, clock=None):
    """Wait for COMPLETED, then return the result JSON. Raises GenerationFailed / PollTimeout."""
    sleep, clock = sleep or time.sleep, clock or time.monotonic
    hdr = {"Authorization": f"Key {key}"}
    t0 = clock()
    while True:
        r = requests.get(job["status_url"], headers=hdr, timeout=30)
        if r.status_code == 404:
            raise FalError(f"request {job.get('request_id')} not found at fal (cancelled or expired)")
        if r.status_code >= 400 and r.status_code != 202:
            raise GenerationFailed(f"status HTTP {r.status_code}: {_redact(r.text[:300], key)}")
        st = r.json()
        s = st.get("status")
        if s == "COMPLETED":
            if st.get("error"):
                raise FalError(f"fal error ({st.get('error_type')}): {_redact(st['error'], key)[:300]}")
            res = requests.get(job["response_url"], headers=hdr, timeout=60)
            if res.status_code >= 400:
                raise GenerationFailed(f"result HTTP {res.status_code}: {_redact(res.text[:300], key)}")
            return res.json()
        if s not in ("IN_QUEUE", "IN_PROGRESS"):
            raise GenerationFailed(f"unexpected status {s!r}")
        if clock() - t0 > timeout:
            code = None
            try:
                code = requests.put(job["cancel_url"], headers=hdr, timeout=30).status_code
            except Exception:
                pass
            if code in (200, 404):   # removed from the queue before it ran (or unknown): nothing billed, nothing to resume
                raise FalError(f"request {job['request_id']} not started after {timeout:.0f}s; cancelled (HTTP {code})")
            raise PollTimeout(f"request {job['request_id']} not complete after {timeout:.0f}s (cancel HTTP {code}; "
                              "may still finish and bill: a rerun resumes it)")
        sleep(interval)


def download(url, dest):
    """Fetch the output video. The CDN URL gets NO Authorization header."""
    with requests.get(url, stream=True, timeout=300) as r:
        if r.status_code >= 400:
            raise GenerationFailed(f"download HTTP {r.status_code}")
        with open(dest, "wb") as f:
            for chunk in r.iter_content(1 << 20):
                f.write(chunk)
    if Path(dest).stat().st_size < 1000:
        raise GenerationFailed("downloaded video is empty")


def ffmpeg_bin():
    return shutil.which("ffmpeg") or str(Path.home() / "bin" / "ffmpeg")


def normalise(src, dst, seconds, ff=None):
    """1080x1920 (cover-crop), 30 fps, exactly `seconds` (last frame held if short), no audio, H.264 yuv420p."""
    vf = (f"scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},fps={FPS},setsar=1,"
          f"tpad=stop_mode=clone:stop_duration={seconds:.3f}")
    frames = int(round(seconds * FPS))
    cmd = [ff or ffmpeg_bin(), "-y", "-loglevel", "error", "-i", str(src), "-vf", vf, "-frames:v", str(frames),
           "-an", "-c:v", "libx264", "-preset", "medium", "-crf", "18", "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(dst)]
    subprocess.run(cmd, check=True)
    return Path(dst)


def cached_clip_for(spec, scene_num, model=None, takes=1):
    """Pure cache lookup (no spend gate, no network). Returns (mp4, prov, model_name) if cached, else None."""
    try:
        est = estimate(spec, model=model, scenes=[int(scene_num)], takes=takes)
    except SpendRefused:
        est = {"scenes": []}
    for r in est.get("scenes", []):
        if r.get("cached"):
            mp4, prov = CACHE / f"{r['id']}.mp4", CACHE / f"{r['id']}.json"
            if mp4.is_file() and prov.is_file():
                return mp4, prov, est["model"]
    # Fallback: scan CACHE provenance for a clip generated for this spec+scene (e.g. via --source-image override)
    slug = (spec or {}).get("slug") if isinstance(spec, dict) else None
    if slug and CACHE.is_dir():
        matches = []
        for prov in CACHE.glob("*.json"):
            if prov.name.endswith(".pending.json"):
                continue
            try:
                doc = json.loads(prov.read_text())
            except (OSError, ValueError):
                continue
            if int(doc.get("scene") or 0) != int(scene_num):
                continue
            sp = doc.get("spec") or ""
            if Path(sp).stem != slug:
                continue
            if model and doc.get("model") != model:
                continue
            mp4 = prov.with_suffix(".mp4")
            if mp4.is_file():
                matches.append((str(doc.get("created") or ""), mp4, prov, doc.get("model")))
        if matches:
            matches.sort(key=lambda x: x[0], reverse=True)
            _, mp4, prov, mname = matches[0]
            return mp4, prov, mname
    return None


def _probe_duration(src, ff=None):
    err = subprocess.run([ff or ffmpeg_bin(), "-hide_banner", "-i", str(src)], capture_output=True, text=True).stderr
    m = re.search(r"Duration: (\d+):(\d+):([\d.]+)", err)
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3)) if m else None


def fit_clip(src, seconds, dst, ff=None):
    """Cut/extend a cached clip to a scene's exact length (for the renderer).
    If the clip is notably shorter than `seconds` (>0.5s gap), ping-pong (forward + reverse)
    keeps smooth 30 fps motion instead of freezing the last frame."""
    src_dur = _probe_duration(src, ff=ff)
    if src_dur and src_dur + 0.5 < float(seconds):
        frames = int(round(float(seconds) * FPS))
        fc = (f"[0:v]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},fps={FPS},setsar=1,split[f][r];"
              f"[r]reverse[rv];[f][rv]concat=n=2:v=1:a=0,tpad=stop_mode=clone:stop_duration={seconds:.3f}[v]")
        cmd = [ff or ffmpeg_bin(), "-y", "-loglevel", "error", "-i", str(src), "-filter_complex", fc,
               "-map", "[v]", "-frames:v", str(frames), "-an", "-c:v", "libx264", "-preset", "medium",
               "-crf", "18", "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(dst)]
        subprocess.run(cmd, check=True)
        return Path(dst)
    return normalise(src, dst, seconds, ff)


# ---------- generate ----------

def generate(spec_path, scenes, model, max_usd, confirm_spend=False, out_dir=None, poll_interval=POLL_INTERVAL,
             poll_timeout=POLL_TIMEOUT, sleep=None, clock=None, log=print, takes=1, seed_offset=0,
             source_image_override=None, seconds=None):
    """Generate AI clips for `scenes` (1-based; None = all ai scenes). Returns list of {scene, take, clip, provenance, cached}.
    Every refusal happens before the key is read or any HTTP call is made."""
    spec = json.loads(Path(spec_path).read_text())
    if scenes is not None:
        scenes = [int(n) for n in scenes]
        not_ai = [n for n in scenes if 0 < n <= len(spec.get("segments", [])) and not (spec["segments"][n - 1].get("ai") or spec["segments"][n - 1].get("hero"))]
        if not_ai:
            raise SpendRefused(f"scenes {not_ai} are not marked \"ai\": true or \"hero\": true in the spec")
    est = estimate(spec, model, seconds=seconds, scenes=scenes, takes=takes, seed_offset=seed_offset,
                   source_image_override=source_image_override)
    check_gate(est, max_usd, confirm_spend)
    name, m = get_model(model)
    todo = [r for r in est["scenes"] if not r["cached"]]
    key = _load_fal_key() if todo else None
    if todo and not key:
        raise SpendRefused("no fal key available from the repo's key loader")
    CACHE.mkdir(parents=True, exist_ok=True)
    out = []
    for r in est["scenes"]:
        mp4, meta = CACHE / f"{r['id']}.mp4", CACHE / f"{r['id']}.json"
        if r["cached"]:
            log(f"📦 [AI video cache hit] scene {r['scene']} ({r['id']})")
        else:
            pending = CACHE / f"{r['id']}.pending.json"
            try:
                if pending.exists():   # an earlier run paid for this request: resume it, never resubmit
                    job = json.loads(pending.read_text())
                    log(f"↻ scene {r['scene']}: resuming fal request {job['request_id']}")
                else:
                    log(f"🎬 scene {r['scene']}: {name} {r['mode']} {r['seconds']:g}s ≈ ${r['usd']:.3f}")
                    job = submit(r["endpoint"], build_payload(m, r), key)
                    pending.write_text(json.dumps({k: job.get(k) for k in ("request_id", "status_url", "response_url", "cancel_url")}))
                res = poll(job, key, interval=poll_interval, timeout=poll_timeout, sleep=sleep, clock=clock)
                url = ((res.get("video") or {}).get("url")) if isinstance(res, dict) else None
                if not url:
                    raise GenerationFailed("result has no video.url")
                with tempfile.TemporaryDirectory() as td:
                    raw = Path(td) / "raw.mp4"
                    download(url, raw)
                    normalise(raw, mp4, r["seconds"])
            except FalError as e:   # finished and failed: forget the request so a later run may resubmit
                pending.unlink(missing_ok=True)
                raise FalError(f"scene {r['scene']}: {_redact(e, key)}")
            except GenerationFailed as e:  # timeout / download / HTTP: keep <id>.pending.json so a rerun resumes, not re-pays
                raise type(e)(f"scene {r['scene']}: {_redact(e, key)}")
            except Exception as e:  # never let a stray exception carry the key out
                raise GenerationFailed(f"scene {r['scene']}: {type(e).__name__}: {_redact(e, key)[:300]}")
            prov = {"id": r["id"], "model": name, "endpoint": r["endpoint"], "mode": r["mode"], "prompt": r["prompt"],
                    "seconds": r["seconds"], "resolution": r["resolution"], "usd_estimate": r["usd"],
                    "created": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    "source_image": r["source_image"], "source_image_sha256": file_hash(r["source_image"]),
                    "request_id": job.get("request_id"), "spec": str(spec_path), "scene": r["scene"],
                    "take": r.get("take", 1), "ai_generated": True, "provider": "fal.ai"}
            meta.write_text(json.dumps(prov, indent=2))
            pending.unlink(missing_ok=True)
        item = {"scene": r["scene"], "take": r.get("take", 1), "id": r["id"], "clip": str(mp4),
                "provenance": str(meta), "cached": r["cached"], "seconds": r["seconds"]}
        if out_dir:
            Path(out_dir).mkdir(parents=True, exist_ok=True)
            suffix = f"_t{r['take']}" if int(takes) > 1 or int(seed_offset) > 0 else ""
            item["scene_clip"] = str(fit_clip(mp4, r["need_seconds"], Path(out_dir) / f"ai_s{r['scene']}{suffix}.mp4"))
        out.append(item)
    return out


# ---------- CLI ----------

def print_estimate(est, spec_name="", out=print):
    out(f"{spec_name}  model={est['model']} @ ${est['price_per_second_usd']}/s ({est['resolution'] or 'default res'}, audio off)")
    if not est["scenes"]:
        out("  no \"ai\": true scenes")
    for r in est["scenes"]:
        flag = " CAPPED (scene longer than model max: hold/loop needed)" if r["capped"] else ""
        out(f"  scene {r['scene']:>2} {r['label'][:18]:<18} need {r['need_seconds']:>5.2f}s ({r['seconds_from']}) -> bill {r['seconds']:>5g}s "
            f"{r['mode'] or 'NO ENDPOINT':<4} ${r['usd']:.3f}{' (cached)' if r['cached'] else ''}{flag}")
    out(f"  total ${est['total_usd']:.2f}   due (uncached) ${est['due_usd']:.2f}")


def main(argv=None):
    ap = argparse.ArgumentParser(description="AI video clips for ai:true scenes (fal.ai), behind a spend gate")
    sub = ap.add_subparsers(dest="cmd", required=True)
    e = sub.add_parser("estimate")
    e.add_argument("spec")
    e.add_argument("--model")
    e.add_argument("--seconds", type=float)
    e.add_argument("--scenes", help="1-based comma list (default: all ai scenes)")
    e.add_argument("--takes", type=int, default=1)
    e.add_argument("--seed-offset", type=int, default=0)
    e.add_argument("--source-image")
    e.add_argument("--json", action="store_true")
    g = sub.add_parser("generate")
    g.add_argument("spec")
    g.add_argument("--scenes", help="1-based comma list (default: all ai scenes)")
    g.add_argument("--model")
    g.add_argument("--seconds", type=float)
    g.add_argument("--takes", type=int, default=1)
    g.add_argument("--seed-offset", type=int, default=0)
    g.add_argument("--source-image")
    g.add_argument("--max-usd", type=float)
    g.add_argument("--confirm-spend", action="store_true")
    g.add_argument("--out-dir")
    he = sub.add_parser("hero-estimate")
    he.add_argument("spec")
    he.add_argument("--count", type=int, default=HERO_DEFAULT_COUNT)
    he.add_argument("--seed-offset", type=int, default=0)
    he.add_argument("--json", action="store_true")
    hk = sub.add_parser("hero-keyframes")
    hk.add_argument("spec")
    hk.add_argument("--out-dir", required=True)
    hk.add_argument("--count", type=int, default=HERO_DEFAULT_COUNT)
    hk.add_argument("--seed-offset", type=int, default=0)
    hk.add_argument("--max-usd", type=float)
    hk.add_argument("--confirm-spend", action="store_true")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "estimate":
            scenes = [int(x) for x in a.scenes.split(",") if x.strip()] if a.scenes else None
            est = estimate(a.spec, a.model, a.seconds, scenes=scenes, takes=a.takes,
                           seed_offset=a.seed_offset, source_image_override=a.source_image)
            if a.json:
                print(json.dumps(est, indent=2))
            else:
                print_estimate(est, Path(a.spec).name)
            return 0
        if a.cmd == "hero-estimate":
            est = estimate_hero_keyframes(a.spec, count=a.count, seed_offset=a.seed_offset)
            if a.json:
                print(json.dumps(est, indent=2))
            else:
                print(f"{Path(a.spec).name}  hero scene={est['scene']} model={est['model']} total=${est['total_usd']:.2f} due=${est['due_usd']:.2f}")
            return 0
        if a.cmd == "hero-keyframes":
            est = estimate_hero_keyframes(a.spec, count=a.count, seed_offset=a.seed_offset)
            if not a.confirm_spend:
                print(f"✋ not generating: add --confirm-spend and --max-usd to spend ${est['due_usd']:.2f}")
                return 2
            doc = generate_hero_keyframes(a.spec, a.out_dir, a.max_usd, confirm_spend=True,
                                          count=a.count, seed_offset=a.seed_offset)
            print(f"✅ hero keyframes written: {len(doc['candidates'])} candidates (${doc['total_usd']:.2f})")
            return 0
        scenes = [int(x) for x in a.scenes.split(",") if x.strip()] if a.scenes else None
        est = estimate(a.spec, a.model, seconds=a.seconds, scenes=scenes, takes=a.takes,
                       seed_offset=a.seed_offset, source_image_override=a.source_image)
        print_estimate(est, Path(a.spec).name)
        if not a.confirm_spend:
            print("✋ not generating: add --confirm-spend and --max-usd to spend the 'due' amount above")
            return 2
        for item in generate(a.spec, scenes, a.model, a.max_usd, confirm_spend=True, out_dir=a.out_dir,
                             takes=a.takes, seed_offset=a.seed_offset, source_image_override=a.source_image,
                             seconds=a.seconds):
            print(f"  ✅ scene {item['scene']} take {item['take']}: {item['clip']}{' (cache)' if item['cached'] else ''}")
        return 0
    except SpendRefused as ex:
        print(f"✋ refused: {ex}", file=sys.stderr)
        return 3
    except GenerationFailed as ex:
        print(f"❌ {ex}", file=sys.stderr)
        return 4


if __name__ == "__main__":
    sys.exit(main())
