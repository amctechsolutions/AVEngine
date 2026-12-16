"""
Local footage-to-narration relevance check with the Ollama vision model (free, offline, no key).

    python3 footage_match.py "<narration line>" clip.mp4 [thumb.jpg https://.../frame.jpg ...] [--query "saturn rings"]

score(frames_or_video, line, query) samples up to 3 frames (start/middle/end of a video, or the given image
files/URLs/bytes) and, per frame, (1) asks the vision model for a BLIND caption (the narration is not shown, so it
cannot be parroted back), then (2) asks the same model, text-only, the narrow question "does a frame showing <caption>
literally show what <line> describes? 0-10". The number is parsed robustly (one retry on unparseable output) and the
MEDIAN frame score is returned.

Small vision models are unreliable, so:
  * every frame is asked separately and the median is used (one hallucinated frame cannot carry a clip);
  * describing blind and judging separately cuts yes-bias and narration leakage;
  * a frame whose blind caption shares no word with the query/line but was judged high anyway is capped at 4
    (caption "a wooden table", judged 8/10 for "Saturn's rings");
  * `stop_below` / `stop_at` let a caller skip the third frame when the first two already decide it.
"""
import base64, json, os, re, shutil, statistics, subprocess, sys, tempfile, time
from pathlib import Path

import requests

OLLAMA = os.environ.get("OLLAMA_HOST", "http://localhost:11434").rstrip("/")
MODEL = os.environ.get("FOOTAGE_MATCH_MODEL", "qwen2.5vl:3b")
TIMEOUT = float(os.environ.get("FOOTAGE_MATCH_TIMEOUT", 240))  # warm call ~5 s idle; minutes when the CPU is saturated
FRAME_W = 448
UA = {"User-Agent": "Mozilla/5.0 (compatible; avengine-footage-match/1.0)"}  # CDNs reject ffmpeg's default UA
PROMPT_VERSION = "v4-blind-strip"  # bump whenever build_prompt/parse change: it is part of the match-cache key
VIDEO_EXT = {".mp4", ".mov", ".m4v", ".webm", ".mkv"}
STOP = set("a an the of in on and with to is it its it's this that are was were be been for from at by as or but not "
           "into onto than then so just very can will would could one two three our your their there here what which who "
           "how why when where all any some more most much many also only even about over under up down out off".split())


class VisionUnavailable(Exception):
    pass


def ffmpeg_bin():
    return shutil.which("ffmpeg") or str(Path.home() / "bin" / "ffmpeg")


def _words(s):
    st = lambda w: w[:-1] if w.endswith("s") and len(w) > 3 else w
    return {st(w) for w in re.findall(r"[a-z]+", (s or "").lower()) if w not in STOP and len(w) > 2}


# ---------------------------------------------------------------- frames

def _ua_args(src):
    return ["-user_agent", UA["User-Agent"]] if str(src).startswith(("http://", "https://")) else []


def _duration(path):
    err = subprocess.run([ffmpeg_bin(), *_ua_args(path), "-i", str(path)], capture_output=True, text=True, timeout=60).stderr
    m = re.search(r"Duration:\s*(\d+):(\d+):([\d.]+)", err)
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3)) if m else None


def _grab(src, t=None):
    """One JPEG frame (FRAME_W wide) from a video path/URL at t seconds, or a re-encode of an image."""
    with tempfile.TemporaryDirectory() as td:
        out = Path(td) / "f.jpg"
        cmd = [ffmpeg_bin(), "-y", "-loglevel", "error"]
        if t is not None:
            cmd += ["-ss", f"{max(0.0, t):.2f}"]
        cmd += [*_ua_args(src), "-i", str(src), "-frames:v", "1", "-vf", f"scale={FRAME_W}:-2", "-q:v", "4", str(out)]
        subprocess.run(cmd, capture_output=True, timeout=90)
        return out.read_bytes() if out.exists() and out.stat().st_size > 0 else None


def video_frames(src, n=3, duration=None):
    """Frames at ~10%/50%/90% of a local or remote (http) video. Remote mp4s are read by range requests, so only a
    few hundred KB are pulled, not the whole clip."""
    d = duration or _duration(src) or 6.0
    pts = [0.1, 0.5, 0.9][:n] if n <= 3 else [i / (n + 1) for i in range(1, n + 1)]
    return [f for f in (_grab(src, d * p) for p in pts) if f]


def _load(item):
    """bytes | image path | video path | http(s) URL | {"video": path_or_url, "duration": s} -> list of JPEG bytes."""
    if isinstance(item, (bytes, bytearray)):
        return [bytes(item)]
    if isinstance(item, dict):
        return video_frames(item["video"], duration=item.get("duration"))
    s = str(item)
    ext = Path(s.split("?")[0]).suffix.lower()
    if ext in VIDEO_EXT:
        return video_frames(s)
    if s.startswith(("http://", "https://")):
        r = requests.get(s, timeout=30, headers=UA)
        r.raise_for_status()
        raw = r.content
    else:
        raw = Path(s).read_bytes()
    # normalise size so every frame costs the same number of vision tokens
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / ("in" + (ext or ".img"))
        p.write_bytes(raw)
        return [_grab(p) or raw]


def collect_frames(frames_or_video, max_frames=3):
    items = frames_or_video if isinstance(frames_or_video, (list, tuple)) else [frames_or_video]
    out = []
    for it in items:
        try:
            out += _load(it)
        except Exception:
            continue
        if len(out) >= max_frames:
            break
    if len(out) > max_frames:  # keep start / middle / end
        idx = sorted({0, len(out) // 2, len(out) - 1})
        out = [out[i] for i in idx]
    return out[:max_frames]


# ---------------------------------------------------------------- model

def available(timeout=3):
    try:
        r = requests.get(f"{OLLAMA}/api/tags", timeout=timeout)
        names = {m.get("name") for m in r.json().get("models", [])}
        return r.ok and (MODEL in names or MODEL + ":latest" in names)
    except Exception:
        return False


def ask(prompt, image_bytes=None, num_predict=48):
    body = {"model": MODEL, "prompt": prompt, "stream": False, "keep_alive": "10m",
            "options": {"temperature": 0, "num_predict": num_predict}}
    if image_bytes is not None:
        body["images"] = [base64.b64encode(image_bytes).decode()]
    try:
        r = requests.post(f"{OLLAMA}/api/generate", timeout=TIMEOUT, json=body)
    except requests.RequestException as e:
        raise VisionUnavailable(str(e))
    if not r.ok:
        raise VisionUnavailable(f"ollama HTTP {r.status_code}")
    return r.json().get("response", "")


# Step 1 is BLIND: the narration is NOT shown to the vision call. With the line in the prompt the 3B model copied it into
# its answer (a plain mountain glacier came back as "a glacier with a blood-red stream", 10/10).
CAPTION_PROMPT = ("Describe only what is actually visible in this image, in one plain sentence of 8 to 20 words: "
                  "the main subject, its colours and the setting. Do not guess what it is used for.")


PANELS = {2: ["LEFT", "RIGHT"], 3: ["LEFT", "MIDDLE", "RIGHT"]}


def panel_prompt(n):
    names = PANELS[n]
    return (f"This image is {n} separate video frames placed side by side ({', '.join(n.lower() for n in names)}). "
            "Describe only what is actually visible in EACH frame, in 6 to 15 words each: main subject, colours, setting. "
            "Do not guess what it is used for. Reply with exactly these lines:\n" + "\n".join(f"{x}: ..." for x in names))


def parse_panels(text, n):
    """'LEFT: a red car\nMIDDLE: ...' (also '1. ...', '**Left frame:** ...') -> list of n captions, or None if the model
    did not give all n descriptions (then the caller falls back to one caption for the whole strip)."""
    keys = {"left": 0, "first": 0, "1": 0, "middle": 1, "center": 1, "centre": 1, "second": 1, "2": 1,
            "right": n - 1, "third": 2, "last": n - 1, "3": 2}
    out = [None] * n
    for ln in (text or "").splitlines():
        m = re.match(r"^\W*(left|middle|center|centre|right|first|second|third|last|[123])\b\W*(?:frame|panel|image)?\W*[:.)\-]\s*(.+)",
                     ln.strip(), re.I)
        if m:
            i = keys.get(m.group(1).lower())
            cap = m.group(2).strip(" *.")
            if i is not None and i < n and out[i] is None and cap and cap != "...":
                out[i] = cap[:200]
    if any(c is None for c in out):
        return None
    return out


def hstack(frames, height=320):
    """Tile frames side by side (ffmpeg) so ONE vision call covers all of them: the server pads every image to
    >= 1024 vision tokens, so a strip costs about the same as a single frame."""
    with tempfile.TemporaryDirectory() as td:
        ins, chains = [], []
        for i, b in enumerate(frames):
            f = Path(td) / f"{i}.jpg"
            f.write_bytes(b)
            ins += ["-i", str(f)]
            chains.append(f"[{i}:v]scale=-2:{height},setsar=1[v{i}]")
        out = Path(td) / "strip.jpg"
        fc = ";".join(chains) + ";" + "".join(f"[v{i}]" for i in range(len(frames))) + f"hstack=inputs={len(frames)}"
        subprocess.run([ffmpeg_bin(), "-y", "-loglevel", "error", *ins, "-filter_complex", fc, "-frames:v", "1", "-q:v", "4",
                        str(out)], capture_output=True, timeout=60)
        return out.read_bytes() if out.exists() and out.stat().st_size > 0 else None


def describe(image_bytes):
    """Blind caption of one frame (vision call)."""
    return re.sub(r"\s+", " ", ask(CAPTION_PROMPT, image_bytes, num_predict=60)).strip()[:200]


def build_prompt(line, query, caption):
    """Step 2 (text only, same model, no image): judge the blind caption against what the LINE describes. The stock query
    is only a hint for the key subject (the query is often the bad proxy that picked the wrong clip)."""
    hint = f"\nKey subject: {query.strip()}" if query and query.strip() else ""
    return (f'Narration line: "{line.strip()}"{hint}\n'
            f'A video frame shows: "{caption}"\n'
            "Question: does the frame literally show what the narration line describes? Judge only the frame description.\n"
            "0 = unrelated subject, 3 = same general setting but the described thing is missing, "
            "6 = shows the key subject, 10 = shows exactly what the line describes.\n"
            "Reply with one line and nothing else:\nSCORE: (a single whole number from 0 to 10)")


_NUM = r"(\d{1,3}(?:\.\d+)?)"


def parse(text):
    """-> (score 0-10 float | None, shows str). Accepts 'SCORE: 7', 'Score - 7/10', '**Score:** 7 out of 10', '70%',
    a lone number, or bare yes/no (yes=7, no=1) as a last resort."""
    # drop echoed template placeholders such as "<0-10>" or "(a single whole number from 0 to 10)"
    t = re.sub(r"<[^>]*>|\([^)]*(?:number|0-10|words)[^)]*\)", " ", (text or "")).strip()
    shows = ""
    m = re.search(r"shows?\s*[:\-]\s*(.+)", t, re.I)
    if m:
        shows = re.split(r"\n|score", m.group(1), flags=re.I)[0].strip(" *.;,")[:120]
    pats = [rf"score\W{{0,6}}{_NUM}\s*(?:/\s*10|out of 10)?", rf"{_NUM}\s*(?:/\s*10|out of 10)", rf"{_NUM}\s*%"]
    for i, p in enumerate(pats):
        m = re.search(p, t, re.I)
        if m:
            v = float(m.group(1))
            if i == 2 or (v > 10 and v <= 100):
                v = v / 10
            if 0 <= v <= 10:
                return v, shows or _strip_score(t)
    rest = re.sub(r"shows?\s*[:\-].*", "", t, flags=re.I)  # don't read numbers out of the description
    nums = [float(x) for x in re.findall(r"(?<![\d.])(\d{1,2}(?:\.\d+)?)(?![\d.])", rest) if float(x) <= 10]
    if len(nums) == 1:
        return nums[0], shows or _strip_score(t)
    low = t.lower()
    if re.match(r"^\W*yes\b", low):
        return 7.0, shows or _strip_score(t)
    if re.match(r"^\W*no\b", low):
        return 1.0, shows or _strip_score(t)
    return None, shows or _strip_score(t)


def _strip_score(t):
    return re.sub(r"\s+", " ", re.sub(r"score\W*\d+(\.\d+)?(\s*/\s*10)?", "", t, flags=re.I)).strip(" *.;,")[:120]


def sanity_cap(score, shows, line, query):
    """The blind caption shares no content word with the query or the line, yet the judge scored high: cap at 4.
    Only applied when the caption names something (>= 2 content words)."""
    if score is None or score < 6 or len(_words(shows)) < 2:
        return score, False
    if _words(shows) & (_words(query) | _words(line)):
        return score, False
    return min(score, 4.0), True


def judge(caption, line, query, retries=1):
    """Text-only judgment of one blind caption against the narration line -> per-frame dict."""
    if not caption:
        return {"score": None, "raw_score": None, "shows": "", "capped": False, "raw": ""}
    prompt = build_prompt(line, query, caption)
    raw = ""
    for attempt in range(retries + 1):
        raw = ask(prompt if attempt == 0 else prompt + "\nIMPORTANT: answer with SCORE and a number only.", None, 16)
        s, _ = parse(raw)
        if s is not None:
            s2, capped = sanity_cap(s, caption, line, query)
            return {"score": s2, "raw_score": s, "shows": caption, "capped": capped, "raw": raw[:200]}
    return {"score": None, "raw_score": None, "shows": caption, "capped": False, "raw": raw[:200]}


def score_frame(img, line, query, retries=1):
    """One frame: blind caption (vision call) + text judgment."""
    return judge(describe(img), line, query, retries)


def captions_for(frames):
    """-> (captions, mode). 2-3 frames are tiled into ONE vision call with one caption per panel ("strip"); if the
    model blends the panels, one caption for the whole strip is used ("strip-blended"); 1 frame -> "single"."""
    if len(frames) >= 2:
        strip = hstack(frames)
        if strip:
            raw = ask(panel_prompt(len(frames)), strip, num_predict=40 * len(frames))
            caps = parse_panels(raw, len(frames))
            if caps:
                return caps, "strip"
            whole = re.sub(r"(?im)^\W*(left|middle|right)\W*[:.\-]\s*", "", raw or "")
            whole = re.sub(r"\s+", " ", whole).strip()[:200]
            return ([whole] if whole else []), "strip-blended"
        return [describe(f) for f in frames], "per-frame"
    return [describe(f) for f in frames], "single"


def score(frames_or_video, line, query="", stop_below=None, stop_at=None, max_frames=3, captions=None):
    """frames_or_video: a video path/URL, an image path/URL/bytes, or a list of those.
    Returns {"score": 0-10 median over frames (None if nothing scorable), "reason": str, "model": str, "frames": [...],
    "mode": str, "seconds": float}. stop_below/stop_at: after 2 judged frames, stop early if both are below stop_below or
    both >= stop_at (the median of 3 can then no longer cross that line). Raises VisionUnavailable if Ollama cannot be
    reached or times out. captions: blind captions from an earlier call (they do not depend on the line, so callers
    can cache them per clip and skip the slow vision call entirely; only the cheap text judgment is re-run)."""
    t0 = time.time()
    if captions:
        caps, mode = list(captions), "cached-captions"
    else:
        frames = collect_frames(frames_or_video, max_frames)
        if not frames:
            return {"score": None, "reason": "no frames could be loaded", "model": MODEL, "frames": [], "mode": "none",
                    "captions": [], "seconds": 0.0}
        caps, mode = captions_for(frames)
    per = []
    for cap in caps:
        per.append(judge(cap, line, query))
        got = [p["score"] for p in per if p["score"] is not None]
        if len(got) == 2 and len(caps) > 2:
            if (stop_below is not None and max(got) < stop_below) or (stop_at is not None and min(got) >= stop_at):
                break
    got = [p["score"] for p in per if p["score"] is not None]
    if not got:
        raw = per[0]["raw"][:80] if per else ""
        return {"score": None, "reason": "unparseable model output: " + raw, "model": MODEL, "frames": per, "mode": mode,
                "captions": caps, "seconds": round(time.time() - t0, 1)}
    med = float(statistics.median(got))
    best = min(per, key=lambda p: abs((p["score"] if p["score"] is not None else 99) - med))
    reason = best["shows"] or best["raw"][:80]
    if any(p["capped"] for p in per):
        reason += " [capped: caption unrelated to query/line]"
    return {"score": round(med, 1), "reason": reason, "model": MODEL, "frames": per, "mode": mode, "captions": caps,
            "seconds": round(time.time() - t0, 1)}


if __name__ == "__main__":
    args = sys.argv[1:]
    q = ""
    if "--query" in args:
        i = args.index("--query")
        q = args[i + 1]
        del args[i:i + 2]
    if len(args) < 2:
        sys.exit(__doc__)
    line, items = args[0], args[1:]
    if not available():
        sys.exit(f"vision model {MODEL} not reachable at {OLLAMA}")
    for it in items:
        r = score(it, line, q)
        print(json.dumps({"input": it, "score": r["score"], "reason": r["reason"], "model": r["model"], "mode": r.get("mode"), "seconds": r["seconds"],
                          "frames": [(f["score"], f["shows"]) for f in r["frames"]]}))
