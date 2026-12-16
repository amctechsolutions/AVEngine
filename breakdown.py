#!/usr/bin/env python3
"""
How was this reel / Short / ad made?  VIDEO-BREAKDOWN-12, 2026-12-12.

  python3 breakdown.py "https://youtube.com/shorts/XXXX"                 # analyze -> breakdown.json + keyframes
  python3 breakdown.py ~/Downloads/ad.mp4 --max-frames 8                 # local file
  python3 breakdown.py "https://www.instagram.com/reel/XXXX" --cookies chrome
  python3 breakdown.py --make-my-version <slug> --topic "Why dams hum"   # new Short draft with the same beats
  python3 breakdown.py --make-my-version <slug> --ad --product-facts facts.txt --topic "Acme kettle"

Analyze:
  1. Transcript: get_script.py (captions first, else faster-whisper on this Mac).
  2. Cuts: ffmpeg scene detection -> shot list (start, end, one small keyframe each).
  3. Shots + on-screen text: the LOCAL vision model qwen2.5vl:3b, one keyframe at a time (slow: about 1-2 min a frame on
     this CPU), so only --max-frames shots (evenly spread) are described; the rest say so.
     Nothing is uploaded anywhere. The Gemini whole-video route is NOT built yet (no key); --local-only is accepted and
     is what always happens today.
  4. Audio: loudness (ffmpeg ebur128), words/min, how much of the video has speech.
  5. Structure: the NORMAL local script model labels each line hook / problem / fact / twist / cta / loop.
Output: ~/faceless_content/breakdowns/<slug>/breakdown.json + keyframes/. The video itself goes to a temp folder that is
deleted afterwards: we keep only small thumbnails and the transcript, for study. Never reuse the original's footage,
music or wording.

Make my version: same beats, word counts and shot rhythm, NEW wording about your topic (script_gen's LLM: free cloud ->
normal local). Every line is rejected if it shares 4 words in a row with the original (copy check). Shorts go to
AVEngine/drafts/, ads (adwriter, owner-supplied product facts only) to ~/faceless_content/ads/. Both local_only +
needs_fact_check.
"""
import argparse, base64, json, re, shutil, subprocess, sys, tempfile, time
from pathlib import Path

HERE = Path(__file__).parent
OUT_ROOT = Path.home() / "faceless_content" / "breakdowns"
ADS_DIR = Path.home() / "faceless_content" / "ads"
OLLAMA = "http://127.0.0.1:11434/api/generate"
VISION_MODEL = "qwen2.5vl:3b"
STRUCTURE_MODEL = "scriptwriter"            # normal model only (MODEL-SPLIT-09)
BEATS = ("hook", "problem", "fact", "twist", "cta", "loop")
SCENE_THRESHOLD = 0.15                      # 0.3 missed cross-fades (2 of 9 scenes on airplane_windows); 0.15 found 10
MIN_SHOT = 0.4                              # seconds; shorter "shots" are flashes/transitions, merged into the previous one
COPY_NGRAM = 4

_DUR = re.compile(r"Duration:\s*(\d+):(\d\d):(\d\d(?:\.\d+)?)")
_PTS = re.compile(r"pts_time:\s*([0-9.]+)")
_LUFS = re.compile(r"Summary:.*?I:\s*(-?[0-9.]+)\s*LUFS", re.S)
_LRA = re.compile(r"Summary:.*?LRA:\s*(-?[0-9.]+)\s*LU", re.S)


def ffmpeg_exe():
    exe = shutil.which("ffmpeg") or str(Path.home() / "bin" / "ffmpeg")
    if not Path(exe).exists():
        sys.exit("❌ ffmpeg not found (expected ~/bin/ffmpeg)")
    return exe


# ------------------------------------------------------------------ pure parsing (unit-tested)

def parse_duration(stderr):
    m = _DUR.search(stderr or "")
    return round(int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3)), 2) if m else None


def parse_scene_times(stderr):
    """showinfo lines -> sorted unique cut times (s)."""
    return sorted({round(float(t), 2) for t in _PTS.findall(stderr or "")})


def parse_loudness(stderr):
    i, lra = _LUFS.search(stderr or ""), _LRA.search(stderr or "")
    return {"integrated_lufs": float(i.group(1)) if i else None, "range_lu": float(lra.group(1)) if lra else None}


def shots_from_cuts(cuts, duration, min_shot=MIN_SHOT):
    """Cut times + duration -> [{n, start, end}]; flashes shorter than min_shot are merged into the shot before."""
    edges = [0.0] + [c for c in cuts if 0.0 < c < duration] + [duration]
    shots = []
    for a, b in zip(edges, edges[1:]):
        if shots and (b - a) < min_shot:
            shots[-1]["end"] = round(b, 2)
        elif b > a:
            shots.append({"start": round(a, 2), "end": round(b, 2)})
    if len(shots) > 1 and shots[0]["end"] - shots[0]["start"] < min_shot:   # a flash at the very start
        first = shots.pop(0)
        shots[0]["start"] = first["start"]
    for i, s in enumerate(shots, 1):
        s["n"] = i
    return shots


LONG_SHOT = 8.0


def needs_finer_cuts(shots, long_shot=LONG_SHOT):
    """True when any shot is longer than long_shot s: in Shorts that usually means fades the detector missed."""
    return any(s["end"] - s["start"] > long_shot for s in shots)


def cuts_low_confidence(shots, duration):
    """True when detected shots <= 1 per 10 s on a video longer than 20 s (e.g. soft fades missed)."""
    if not duration or float(duration) <= 20.0:
        return False
    return len(shots) <= float(duration) / 10.0


def silence_gaps(segs, duration, min_gap=2.5):
    """Return list of (start, end) dead-air spans >= min_gap seconds from transcript segments."""
    if not segs or not duration:
        return []
    ordered = sorted((max(0.0, float(s["start"])), min(float(duration), float(s["end"]))) for s in segs)
    gaps = []
    prev = 0.0
    for a, b in ordered:
        if a - prev >= min_gap:
            gaps.append((round(prev, 1), round(a, 1)))
        prev = max(prev, b)
    if float(duration) - prev >= min_gap:
        gaps.append((round(prev, 1), round(float(duration), 1)))
    return gaps


def review_breakdown(bd):
    """BREAKDOWN-POLISH-16: rules-only craft review ($0, local). Reports craft checks + timestamped verdicts.
    Never claims voice/music content when transcript was skipped."""
    steps = bd.get("steps") or {}
    has_tr = steps.get("transcript", "done") == "done" and bool(bd.get("transcript"))
    dur = float(bd.get("duration") or 0.0)
    shots = bd.get("shots") or []
    segs = bd.get("transcript") or []
    audio = bd.get("audio") or {}
    low_conf = bool(bd.get("cuts_low_confidence"))
    checks = []
    verdicts = []

    def add(cid, area, status, detail, timestamps=None):
        checks.append({"id": cid, "area": area, "status": status, "detail": detail, "timestamps": timestamps or []})

    # 1. Hook
    if has_tr:
        t_first = float(segs[0]["start"])
        st = "pass" if t_first <= 2.5 else ("warn" if t_first <= 4.0 else "fail")
        add("hook_speech", "hook", st, f"first spoken word at {t_first:.1f}s", [f"{t_first:.1f}s"])
        if st != "pass":
            verdicts.append(f"slow speech start (first word at {t_first:.1f}s)")
    else:
        add("hook_speech", "hook", "warn", f"skipped ({steps.get('transcript', 'no transcript')})")

    if shots:
        first_cut = float(shots[0]["end"])
        if low_conf:
            add("hook_cut", "hook", "warn", f"cuts_low_confidence ({len(shots)} shots in {dur:.0f}s); first detected cut at {first_cut:.1f}s", [f"{first_cut:.1f}s"])
        else:
            st = "pass" if first_cut <= 3.0 else ("warn" if first_cut <= 5.0 else "fail")
            add("hook_cut", "hook", st, f"first visual cut at {first_cut:.1f}s", [f"{first_cut:.1f}s"])

    # 2. Pacing
    if shots:
        longest = max(shots, key=lambda s: float(s["end"]) - float(s["start"]))
        long_dur = round(float(longest["end"]) - float(longest["start"]), 1)
        span = f"{longest['start']:.1f}-{longest['end']:.1f}s"
        st = "warn" if (low_conf or long_dur > 8.0) else "pass"
        add("pacing_shots", "pacing", st, f"{len(shots)} {steps.get('shots', 'detected')} shots; longest {long_dur}s ({span})", [span])
        if not low_conf and long_dur > 8.0:
            verdicts.append(f"long static shot {span} ({long_dur}s)")
    if has_tr and audio.get("wpm") is not None:
        wpm = float(audio["wpm"])
        st = "pass" if 110 <= wpm <= 210 else "warn"
        add("pacing_wpm", "pacing", st, f"{wpm:.0f} words/min")

    # 3. Captions / on-screen text
    cap = bd.get("captions") or {}
    if steps.get("ocr", "done") == "done":
        n_txt = int(cap.get("onscreen_text_frames") or 0)
        add("captions_text", "captions", "pass" if n_txt > 0 else "warn", f"{n_txt} frame(s) with on-screen text")
    else:
        ocr_step = str(steps.get("ocr") or "skipped")
        add("captions_text", "captions", "warn", ocr_step if ocr_step.startswith("skipped") else f"skipped ({ocr_step})")

    # 4. Sound (LUFS always numeric; dead-air & voice claims ONLY when transcript ran)
    lufs = audio.get("integrated_lufs")
    if lufs is not None:
        st = "pass" if abs(float(lufs) - (-14.0)) <= 1.5 else "warn"
        add("sound_lufs", "sound", st, f"{lufs} LUFS (target -14 ±1.5)")
    else:
        add("sound_lufs", "sound", "warn", "loudness not measured")

    if has_tr:
        gaps = silence_gaps(segs, dur)
        if gaps:
            spans = [f"{a:.1f}-{b:.1f}s" for a, b in gaps]
            add("sound_no_speech", "sound", "warn", f"{len(gaps)} no-speech gap(s): {', '.join(spans)}", spans)
            for a, b in gaps:
                verdicts.append(f"no speech {a:.1f}-{b:.1f}s")
        else:
            add("sound_no_speech", "sound", "pass", "no long no-speech gaps (>=2.5s)")
    else:
        add("sound_no_speech", "sound", "warn", "skipped (no transcript; no voice/music claims made)")

    return {"checks": checks, "verdicts": verdicts}


def pick_frames(n_shots, max_frames):
    """Indexes (0-based) of the shots to describe: all if few, else evenly spread, always incl. first and last."""
    if n_shots <= max_frames:
        return list(range(n_shots))
    if max_frames <= 1:
        return [0]
    step = (n_shots - 1) / (max_frames - 1)
    return sorted({round(i * step) for i in range(max_frames)})


def words_in(segs, start, end):
    """Transcript words spoken during [start, end): a segment counts for the shot where its midpoint falls."""
    return " ".join(s["text"] for s in segs if start <= (s["start"] + s["end"]) / 2 < end).strip()


def speech_coverage(segs, duration):
    if not duration:
        return None
    spans = sorted((max(0.0, s["start"]), min(duration, s["end"])) for s in segs)
    total, cur_a, cur_b = 0.0, None, None
    for a, b in spans:
        if cur_b is None or a > cur_b:
            if cur_b is not None:
                total += cur_b - cur_a
            cur_a, cur_b = a, b
        else:
            cur_b = max(cur_b, b)
    if cur_b is not None:
        total += cur_b - cur_a
    return round(min(1.0, total / duration), 2)


def heuristic_beats(n):
    """Used when the model's labels are unusable: hook first, cta last, facts between."""
    if n == 0:
        return []
    if n == 1:
        return ["hook"]
    return ["hook"] + ["fact"] * (n - 2) + ["cta"]


def _words(t):
    return re.findall(r"[a-z0-9']+", (t or "").lower())


def ngrams(text, n=COPY_NGRAM):
    w = _words(text)
    return {tuple(w[i:i + n]) for i in range(len(w) - n + 1)}


def copied_from(line, source_text, n=COPY_NGRAM):
    """The first n-word run the line shares with the source, or None. The copy check for "Make my version"."""
    src = ngrams(source_text, n)
    for g in [tuple(_words(line)[i:i + n]) for i in range(len(_words(line)) - n + 1)]:
        if g in src:
            return " ".join(g)
    return None


def too_similar(a, b, limit=0.5):
    """Word-set overlap (Jaccard) above limit: the model is repeating itself."""
    wa, wb = set(_words(a)), set(_words(b))
    return bool(wa and wb) and len(wa & wb) / len(wa | wb) > limit


def beat_plan(bd):
    """breakdown.json -> [{beat, words, seconds}] the new version follows (consecutive lines with the same beat merged)."""
    plan = []
    for seg in bd.get("transcript", []):
        beat, w, secs = seg.get("beat") or "fact", len(_words(seg["text"])), max(0.0, seg["end"] - seg["start"])
        if plan and plan[-1]["beat"] == beat and plan[-1]["words"] + w <= 28:
            plan[-1]["words"] += w
            plan[-1]["seconds"] = round(plan[-1]["seconds"] + secs, 2)
        else:
            plan.append({"beat": beat, "words": w, "seconds": round(secs, 2)})
    return [p for p in plan if p["words"] > 0]


# ------------------------------------------------------------------ media + models

def run_ff(args, timeout=900):
    r = subprocess.run([ffmpeg_exe(), "-hide_banner", "-nostats"] + args, capture_output=True, text=True, timeout=timeout)
    return r.returncode, r.stderr


def probe_duration(video):
    _, err = run_ff(["-i", str(video)], timeout=60)
    return parse_duration(err)


def detect_cuts(video, threshold=SCENE_THRESHOLD):
    _, err = run_ff(["-i", str(video), "-an", "-vf", f"select='gt(scene,{threshold})',showinfo", "-f", "null", "-"])
    return parse_scene_times(err)


def loudness(video):
    code, err = run_ff(["-i", str(video), "-vn", "-af", "ebur128", "-f", "null", "-"])
    return parse_loudness(err) if code == 0 else {"integrated_lufs": None, "range_lu": None}


def keyframe(video, t, dest):
    run_ff(["-y", "-ss", f"{t:.2f}", "-i", str(video), "-frames:v", "1", "-vf", "scale=360:-2", "-q:v", "4", str(dest)], timeout=60)
    return dest.is_file()


def download_video(src, work, cookies=None):
    from get_script import ytdlp_exe
    cmd = [ytdlp_exe(), "--no-playlist", "--no-warnings", "-f", "bv*[height<=480]+ba/b[height<=480]/b",
           "--merge-output-format", "mp4", "-o", str(work / "video.%(ext)s"), "--", src]
    ff = ffmpeg_exe()
    cmd[1:1] = ["--ffmpeg-location", str(Path(ff).parent)]
    if cookies:
        cmd[1:1] = ["--cookies-from-browser", cookies]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=1200)
    vid = next(iter(sorted(work.glob("video.*"))), None)
    if r.returncode or not vid:
        sys.exit(f"❌ video download failed: {r.stderr.strip()[-300:]}")
    return vid


def ollama(model, prompt, images=None, num_predict=200, keep_alive="5m", timeout=600):
    import requests
    body = {"model": model, "prompt": prompt, "stream": False, "format": "json", "think": False, "keep_alive": keep_alive,
            "options": {"temperature": 0.2, "num_predict": num_predict}}
    if images:
        body["images"] = images
    r = requests.post(OLLAMA, json=body, timeout=timeout)
    r.raise_for_status()
    return json.loads(r.json().get("response") or "{}")


VISION_PROMPT = ("This is one frame from a short vertical video. Answer ONLY with JSON: "
                 '{"shows": "<what the frame shows, one plain sentence>", '
                 '"shot": "<one of: talking head, close-up, wide, product, screen recording, b-roll, text card, animation>", '
                 '"onscreen_text": "<any words printed on the frame, exactly, or empty>", '
                 '"caption_style": "<how the text looks, e.g. big white bold centered with black outline, or empty>"}')


def describe_frame(path, last=False):
    try:
        img = base64.b64encode(Path(path).read_bytes()).decode()
        d = ollama(VISION_MODEL, VISION_PROMPT, images=[img], num_predict=160, keep_alive=0 if last else "5m", timeout=900)
        return {k: str(d.get(k) or "").strip() for k in ("shows", "shot", "onscreen_text", "caption_style")}
    except Exception as e:                     # one bad frame must not lose a 30-minute run
        return {"shows": "", "shot": "", "onscreen_text": "", "caption_style": "", "error": str(e)[:160]}


def label_beats(segs):
    """Normal local model tags each transcript line with a beat. Returns (beats, how)."""
    if not segs:
        return [], "no transcript"
    numbered = "\n".join(f"{i}: {s['text']}" for i, s in enumerate(segs))
    prompt = (f"Label the role of each numbered line of this short video script. Roles: {', '.join(BEATS)} "
              "(hook = opening line that grabs attention; problem = pain point or question; fact = information; "
              "twist = surprise; cta = asks the viewer to act or comment; loop = line that leads back to the start). "
              f'Answer ONLY with JSON: {{"beats": [...]}} with exactly {len(segs)} entries.\n\n{numbered}')
    why = ""
    for attempt in range(2):                     # one retry: the model sometimes drops a line
        try:
            tags = [str(t).strip().lower() for t in
                    ollama(STRUCTURE_MODEL, prompt + why, num_predict=20 + 6 * len(segs), keep_alive=0 if attempt else "5m").get("beats", [])]
        except Exception as e:
            return heuristic_beats(len(segs)), f"heuristic (model failed: {str(e)[:80]})"
        if len(tags) == len(segs) and all(t in BEATS for t in tags):
            return tags, f"local:{STRUCTURE_MODEL}"
        why = f"\n\nYour last answer had {len(tags)} labels; there are exactly {len(segs)} lines (0 to {len(segs) - 1}). One label per line."
    return heuristic_beats(len(segs)), f"heuristic (model gave {len(tags)} labels for {len(segs)} lines, twice)"


# ------------------------------------------------------------------ analyze

def analyze(src, cookies=None, max_frames=12, local_only=True, threshold=SCENE_THRESHOLD, whisper="small",
            skip_transcript=False, skip_ocr=False):
    import get_script as gs
    t0 = time.time()
    work = Path(tempfile.mkdtemp(prefix="breakdown_"))
    try:
        steps = {"transcript": "done", "shots": "detected", "ocr": "done", "loudness": "done"}
        if skip_transcript:
            print("1/5 transcript… skipped (--skip-transcript)", flush=True)
            yt = gs.ytdlp_exe()
            r = subprocess.run([yt, "--no-playlist", "--no-warnings", "--dump-json", "--skip-download", "--", src],
                               capture_output=True, text=True, timeout=60)
            meta = json.loads(r.stdout) if r.returncode == 0 and r.stdout.strip() else {"title": Path(src).stem, "source_file": src}
            segs = []
            steps["transcript"] = "skipped (--skip-transcript)"
        else:
            print("1/5 transcript…", flush=True)
            meta, segs, audio = gs.fetch(src, work, cookies)
            if segs is None:
                segs, lang, _ = gs.transcribe(audio, whisper)
                meta["engine"], meta["language"] = f"whisper:{whisper}", lang
        is_file = "source_file" in meta
        video = Path(meta["source_file"]) if is_file else download_video(src, work, cookies)
        duration = probe_duration(video) or meta.get("duration") or (segs[-1]["end"] if segs else 0.0)
        slug = gs.slugify(meta.get("title")) + (f"_{meta['id']}" if meta.get("id") else "")
        out = OUT_ROOT / slug
        kdir = out / "keyframes"
        if kdir.exists():
            shutil.rmtree(kdir)
        kdir.mkdir(parents=True)

        print("2/5 cuts…", flush=True)
        shots = shots_from_cuts(detect_cuts(video, threshold), float(duration))
        cut_note = f"scene threshold {threshold}"
        low_conf = cuts_low_confidence(shots, float(duration))
        if needs_finer_cuts(shots) or low_conf:   # soft cross-fades / slow zooms hide cuts: one finer pass
            finer = shots_from_cuts(detect_cuts(video, threshold / 2), float(duration))
            if len(finer) > len(shots):
                shots, cut_note = finer, f"scene threshold {threshold / 2} (retried: low-confidence or shot > {LONG_SHOT}s)"
            low_conf = cuts_low_confidence(shots, float(duration))
        for s in shots:
            dest = kdir / f"shot_{s['n']:02d}.jpg"
            s["keyframe"] = f"keyframes/{dest.name}" if keyframe(video, (s["start"] + s["end"]) / 2, dest) else None
            s["seconds"] = round(s["end"] - s["start"], 2)
            s["words"] = words_in(segs, s["start"], s["end"])

        chosen = [i for i in pick_frames(len(shots), max_frames) if shots[i]["keyframe"]]
        if skip_ocr:
            steps["ocr"] = "skipped (--skip-ocr)"
            for s in shots:
                s["shows"] = None
                s["note"] = "ocr/vision skipped (--skip-ocr)"
        else:
            print(f"3/5 describing {len(chosen)} of {len(shots)} shots with {VISION_MODEL} (local, ~1-2 min each)…", flush=True)
            for k, i in enumerate(chosen):
                s = shots[i]
                s.update(describe_frame(out / s["keyframe"], last=(k == len(chosen) - 1)))
                print(f"   shot {s['n']}/{len(shots)}: {s.get('shows') or s.get('error', '')}"[:160], flush=True)
            for i, s in enumerate(shots):
                if i not in chosen:
                    s["shows"] = None
                    s["note"] = f"not described (only {max_frames} frames are described per run)" if s["keyframe"] else "no keyframe"

        print("4/5 audio…", flush=True)
        st = gs.stats(segs, duration)
        if skip_transcript:
            # B1: loudness alone yields numbers only; never claim voice/music when transcript was skipped
            audio_rec = {**loudness(video), "words": None, "wpm": None, "speech_coverage": None, "voice": None,
                         "note": "transcript skipped; loudness numbers only (no voice/music claims)"}
        else:
            audio_rec = {**loudness(video), "words": st["words"], "wpm": st["words_per_min"], "speech_coverage": speech_coverage(segs, duration)}
            cov = audio_rec["speech_coverage"]
            audio_rec["voice"] = ("mostly speech" if cov and cov >= 0.6 else "some speech" if cov and cov >= 0.2 else "little or no speech")
            audio_rec["note"] = "music vs voice is a rough guess from speech coverage; listen to confirm"

        print("5/5 structure…", flush=True)
        beats, how = label_beats(segs) if not skip_transcript else ([], "skipped (no transcript)")
        for s, b in zip(segs, beats):
            s["beat"] = b
        structure = []
        for s in segs:
            if structure and structure[-1]["beat"] == s["beat"]:
                structure[-1]["end"] = s["end"]
            else:
                structure.append({"beat": s["beat"], "start": s["start"], "end": s["end"]})

        texts = [s.get("onscreen_text") for s in shots if s.get("onscreen_text")]
        styles = [s.get("caption_style") for s in shots if s.get("caption_style")]
        avg = round(duration / len(shots), 2) if shots else None
        voice_summary = audio_rec["voice"] or "transcript skipped"
        bd = {
            "schema": "breakdown/1", "slug": slug, "created": int(time.time()), "elapsed_s": round(time.time() - t0),
            "source": {k: meta.get(k) for k in ("title", "uploader", "url", "source_file", "id", "extractor_key")},
            "duration": duration,
            "steps": steps,
            "cuts_low_confidence": low_conf,
            "engines": {
                "transcript": meta.get("engine") if not skip_transcript else "skipped",
                "shots": "ffmpeg:scene" if skip_ocr else f"local:{VISION_MODEL}",
                "ocr": "skipped (--skip-ocr)" if skip_ocr else f"local:{VISION_MODEL}",
                "structure": how,
                "cuts": cut_note,
                "uploaded_anywhere": False,
                "local_only": bool(local_only),
            },
            "summary": (f"{duration:.0f}s, {len(shots)} {steps['shots']} shots (avg {avg}s)" + (" [low-confidence cuts]" if low_conf else "") +
                        f", {st['words'] if not skip_transcript else 'n/a'} words, {voice_summary}, " +
                        (" → ".join(x["beat"] for x in structure) or ("transcript skipped" if skip_transcript else "no speech"))),
            "hook": {"seconds": gs.HOOK_SECONDS, "text": st["hook"] if not skip_transcript else "",
                     "shots": [s["n"] for s in shots if s["start"] < gs.HOOK_SECONDS]},
            "structure": structure,
            "shots": shots,
            "captions": {"onscreen_text_frames": len(texts), "styles": sorted(set(styles))[:5]},
            "audio": audio_rec,
            "transcript": segs,
            "note": "For study only: reuse structure and pacing, never wording, footage or music.",
        }
        bd["review"] = review_breakdown(bd)
        (out / "breakdown.json").write_text(json.dumps(bd, indent=1, ensure_ascii=False))
        print(f"✅ {out / 'breakdown.json'}\n   {bd['summary']}", flush=True)
        return out / "breakdown.json"
    finally:
        shutil.rmtree(work, ignore_errors=True)


# ------------------------------------------------------------------ make my version

def load_breakdown(name):
    p = Path(name).expanduser()
    if not p.is_file():
        p = OUT_ROOT / name / "breakdown.json"
    if not p.is_file():
        sys.exit(f"❌ no breakdown {name!r} (looked for {p})")
    return p, json.loads(p.read_text())


def make_my_version(name, topic, facts=None, ad=False, llm="free", tries=3):
    import script_gen as sg
    bpath, bd = load_breakdown(name)
    plan = beat_plan(bd)
    if not plan:
        sys.exit("❌ the breakdown has no spoken lines to follow")
    if ad and not facts:
        sys.exit("❌ ads need --product-facts: owner-supplied product facts only (no invented claims, no fake customers)")
    source = " ".join(s["text"] for s in bd.get("transcript", []))
    m = sg.LLM("local", "adwriter") if ad else sg.LLM(llm)
    flist = "; ".join(facts or [])
    rules = ("Use ONLY the facts given; invent no claims, numbers, prices, customers or testimonials. " if facts else
             "Use only facts you are completely certain of; hedge anything uncertain. ")
    lines, flags = [], []
    for i, p in enumerate(plan):
        lo, hi = max(3, round(p["words"] * 0.8)), max(5, round(p["words"] * 1.2) + 1)
        prompt = (f"{'Product' if ad else 'Topic'}: {topic}. " + (f"Facts: {flist}. " if facts else "") + rules +
                  f"Write line {i + 1} of {len(plan)} of a short vertical {'ad' if ad else 'video'}. "
                  f"Its role is '{p['beat']}'. {lo}-{hi} words, plain spoken English, one sentence. "
                  + ("Lines so far (say something NEW, do not repeat them): " + " / ".join(l["text"] for l in lines if l["text"]) + " "
                     if lines else ""))

        def chk(t, lo=lo, hi=hi):
            n = len(_words(t))
            if not lo <= n <= hi:
                return f"needs {lo}-{hi} words, got {n}"
            hit = copied_from(t, source)
            if hit:
                return f'it copies the original ("{hit}"); use completely new wording'
            if any(too_similar(t, l["text"]) for l in lines):
                return "it repeats an earlier line; cover a different point"
            return None
        text, ok = sg.ask(m, prompt, chk, tries=tries)
        hit = copied_from(text, source)
        if hit:                                  # never ship a borrowed line, even after retries
            text, ok = "", False
        flags.append(ok)
        lines.append({"beat": p["beat"], "seconds": p["seconds"], "text": text, "copy_check": "fail" if hit else "pass"})

    slug = re.sub(r"[^a-z0-9]+", "_", topic.lower()).strip("_")[:40] + "_myversion"
    common = {"slug": slug, "title": topic, "needs_fact_check": True, "local_only": True,
              "drafted_by": m.started if m.started == m.label() else f"{m.started} → {m.label()} (fallback)",
              "llm_notes": m.notes, "structure_from": {"breakdown": str(bpath), "source": bd.get("source", {}).get("url")
                                                       or bd.get("source", {}).get("source_file"), "beats": [p["beat"] for p in plan]},
              "facts_supplied": bool(facts), "claims": facts or [], "all_checks_passed": all(flags)}
    if ad:
        spec = {**common, "segments": [{"line": l["text"], "emotion": l["beat"], "seconds": l["seconds"]} for l in lines]}
        ADS_DIR.mkdir(parents=True, exist_ok=True)
        out = ADS_DIR / f"{slug}.json"
    else:
        segs = []
        for l in lines:
            q, prm, ok = sg.visual(m, l["text"]) if l["text"] else ("", "", False)
            flags.append(ok)
            segs.append({"label": (q.upper() or l["beat"].upper())[:22], "query": q, "text": l["text"], "prompt": prm,
                         "beat": l["beat"], "target_seconds": l["seconds"]})
        sg.mark_ai(segs)
        spec = {**common, "voice": "adam", "all_checks_passed": all(flags), "segments": segs}
        out = HERE / "drafts" / f"{slug}.json"
        out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps(spec, indent=1, ensure_ascii=False))
    print(f"✅ wrote {out}  (checks passed: {spec['all_checks_passed']})")
    for l in lines:
        print(f"  [{l['beat']}] {l['text'] or '(empty: copy check failed)'}")
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("src", nargs="?", help="link or local video file to analyze")
    ap.add_argument("--cookies", choices=["chrome", "safari", "firefox"], metavar="BROWSER", help="use this browser's login (Instagram/Facebook)")
    ap.add_argument("--max-frames", type=int, default=12, help="how many shots the local vision model describes (default 12)")
    ap.add_argument("--threshold", type=float, default=SCENE_THRESHOLD, help="scene-cut sensitivity 0-1 (default 0.15; lower = more cuts)")
    ap.add_argument("--whisper", default="small", help="faster-whisper model when there are no captions")
    ap.add_argument("--skip-transcript", action="store_true", help="skip transcript/Whisper (explicitly recorded in steps; no voice/music claims)")
    ap.add_argument("--skip-ocr", action="store_true", help="skip local vision frame descriptions (explicitly recorded in steps)")
    ap.add_argument("--local-only", action="store_true", help="never upload anything (always true today: no cloud route is built)")
    ap.add_argument("--make-my-version", metavar="BREAKDOWN", help="slug or path of a breakdown.json to follow")
    ap.add_argument("--topic", help="your topic (Short) or product name (ad) for --make-my-version")
    ap.add_argument("--facts", help="file with one verified fact per line (Short)")
    ap.add_argument("--ad", action="store_true", help="write an ad with adwriter into ~/faceless_content/ads/")
    ap.add_argument("--product-facts", help="file with owner-supplied product facts, one per line (required with --ad)")
    ap.add_argument("--llm", choices=["free", "local"], default="free", help="who writes a Short version (never the uncensored model)")
    a = ap.parse_args(argv)
    if a.make_my_version:
        if not a.topic:
            ap.error("--make-my-version needs --topic")
        ff = a.product_facts if a.ad else a.facts
        facts = [l.strip() for l in Path(ff).expanduser().read_text().splitlines() if l.strip()] if ff else None
        return make_my_version(a.make_my_version, a.topic, facts, ad=a.ad, llm=a.llm)
    if not a.src:
        ap.error("give a link or a file (or --make-my-version)")
    if not 1 <= a.max_frames <= 40:
        ap.error("--max-frames must be 1-40")
    return analyze(a.src, cookies=a.cookies, max_frames=a.max_frames, local_only=True, threshold=a.threshold, whisper=a.whisper,
                   skip_transcript=a.skip_transcript, skip_ocr=a.skip_ocr)


if __name__ == "__main__":
    sys.path.insert(0, str(HERE))
    main()
