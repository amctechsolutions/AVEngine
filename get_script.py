#!/usr/bin/env python3
"""
Link (or local video/audio file) -> timed transcript.  GET-SCRIPT-10, 2026-12-12.

  python3 get_script.py "https://youtube.com/shorts/XXXX"
  python3 get_script.py "https://www.instagram.com/reel/XXXX" --cookies chrome     # IG/FB usually need your login
  python3 get_script.py ~/Downloads/clip.mp4 --speakers 2                          # A/B labels (a guess, marked as such)

How: yt-dlp reads the link. If the video already has English captions (most YouTube), they are used: instant, no
transcription. Otherwise only the audio is downloaded and faster-whisper transcribes it on this Mac (free, offline).
--speakers 2 asks the NORMAL local model "scriptwriter" (never the uncensored one) to label lines A/B.
Output: ~/faceless_content/scripts/<slug>.txt and .json. Media goes to a temp folder that is deleted afterwards.
For study only: reuse structure, never wording (script_gen's copy check guards drafts).
"""
import argparse, json, os, re, shutil, subprocess, sys, tempfile
from pathlib import Path

OUT_DIR = Path.home() / "faceless_content" / "scripts"
OLLAMA = "http://127.0.0.1:11434/api/generate"
SPEAKER_MODEL = "scriptwriter"          # normal model only (MODEL-SPLIT-09)
HOOK_SECONDS = 3.0
TS = re.compile(r"(\d+):(\d\d):(\d\d)[.,](\d{3})|(\d+):(\d\d)[.,](\d{3})")


def ytdlp_exe():
    exe = shutil.which("yt-dlp") or str(Path.home() / "bin" / "yt-dlp")
    if not Path(exe).exists():
        sys.exit("❌ yt-dlp not found (expected ~/bin/yt-dlp)")
    return exe


def slugify(text, fallback="clip"):
    s = re.sub(r"[^a-z0-9]+", "_", (text or "").lower()).strip("_")[:50]
    return s or fallback


def _secs(stamp):
    m = TS.match(stamp.strip())
    if not m:
        raise ValueError(f"bad timestamp {stamp!r}")
    if m.group(1) is not None:
        h, mi, s, ms = (int(m.group(i)) for i in range(1, 5))
    else:
        h, (mi, s, ms) = 0, (int(m.group(i)) for i in range(5, 8))
    return h * 3600 + mi * 60 + s + ms / 1000


def parse_vtt(text):
    """WebVTT -> [{start, end, text}]. Handles YouTube auto-captions, which repeat each line in the next cue."""
    segs, last, cue = [], None, None
    rows = text.replace("\r", "").split("\n")
    for i, raw in enumerate(rows):
        if "-->" in raw:                                    # a new cue starts; text lines below belong to it
            a, b = raw.split("-->")[:2]
            cue = (_secs(a), _secs(b.split()[0]))
            continue
        if cue is None:                                     # header (WEBVTT, Kind:, Language:) or a cue number
            continue
        line = re.sub(r"<[^>]+>", "", raw)
        line = re.sub(r"\s+", " ", line.replace("&amp;", "&").replace("&gt;", ">").replace("&lt;", "<")).strip()
        cue_id = line.isdigit() and i + 1 < len(rows) and "-->" in rows[i + 1]   # cue number, not speech
        if not line or line == last or cue_id:
            continue
        segs.append({"start": round(cue[0], 2), "end": round(cue[1], 2), "text": line})
        last = line
    return segs


def stats(segs, duration=None):
    words = sum(len(s["text"].split()) for s in segs)
    span = duration or (segs[-1]["end"] - segs[0]["start"] if segs else 0)
    hook = " ".join(s["text"] for s in segs if s["start"] < HOOK_SECONDS)
    return {"words": words, "words_per_min": round(words / span * 60) if span else None, "hook": hook}


def fetch(src, work, cookies=None):
    """-> (meta, segments_or_None, audio_path_or_None). Captions first; audio only when there are none."""
    if not re.match(r"^https?://", src):
        p = Path(src).expanduser()
        if not p.is_file():
            sys.exit(f"❌ not a link or an existing file: {src}")
        return {"title": p.stem, "source_file": str(p)}, None, p
    exe, base = ytdlp_exe(), [ytdlp_exe(), "--no-playlist", "--no-warnings"]
    if cookies:
        base += ["--cookies-from-browser", cookies]
    r = subprocess.run(base + ["-J", src], capture_output=True, text=True, timeout=180)
    if r.returncode:
        hint = " (Instagram/Facebook usually need --cookies chrome)" if re.search(r"instagram|facebook|fb\.watch", src) else ""
        sys.exit(f"❌ yt-dlp could not read the link{hint}: {r.stderr.strip()[-300:]}")
    info = json.loads(r.stdout)
    meta = {k: info.get(k) for k in ("title", "uploader", "duration", "id", "extractor_key")}
    meta["url"] = info.get("webpage_url") or src
    langs = list((info.get("subtitles") or {}).keys()) + list((info.get("automatic_captions") or {}).keys())
    if any(l == "en" or l.startswith("en-") for l in langs):
        subprocess.run(base + ["--skip-download", "--write-subs", "--write-auto-subs", "--sub-langs", "en.*,en,-live_chat",
                               "--sub-format", "vtt", "-o", str(work / "subs.%(ext)s"), src],
                       capture_output=True, text=True, timeout=180)
        vtts = sorted(work.glob("subs*.vtt"), key=lambda p: ("orig" not in p.name, len(p.name)))
        if vtts:
            segs = parse_vtt(vtts[0].read_text(errors="replace"))
            if segs:
                meta["engine"] = "captions:" + vtts[0].name.split(".")[1]
                return meta, segs, None
    r = subprocess.run(base + ["-f", "bestaudio/best", "-o", str(work / "audio.%(ext)s"), src],
                       capture_output=True, text=True, timeout=900)
    audio = next(iter(sorted(work.glob("audio.*"))), None)
    if r.returncode or not audio:
        sys.exit(f"❌ audio download failed: {r.stderr.strip()[-300:]}")
    return meta, None, audio


def transcribe(audio, model="small"):
    from faster_whisper import WhisperModel
    wm = WhisperModel(model, device="cpu", compute_type="int8")
    segments, info = wm.transcribe(str(audio), vad_filter=True)
    segs = [{"start": round(s.start, 2), "end": round(s.end, 2), "text": s.text.strip()} for s in segments if s.text.strip()]
    return segs, info.language, round(info.duration, 2)


def label_speakers(segs, n=2):
    """Ask the normal local model to tag each line A/B. A guess: the caller marks it as such. Returns notes."""
    import requests
    letters = "ABCD"[:n]
    numbered = "\n".join(f"{i}: {s['text']}" for i, s in enumerate(segs))
    prompt = (f"This transcript is a conversation between {n} people. Decide who says each numbered line. "
              f'Answer ONLY with JSON: {{"speakers": ["A", ...]}} with exactly {len(segs)} entries, each one of {list(letters)}.\n\n{numbered}')
    try:
        r = requests.post(OLLAMA, timeout=900, json={"model": SPEAKER_MODEL, "prompt": prompt, "stream": False, "format": "json", "think": False,
                                                     "options": {"temperature": 0.2, "num_predict": 20 + 8 * len(segs)}})
        r.raise_for_status()
        tags = json.loads(r.json()["response"]).get("speakers", [])
    except Exception as e:
        return f"speaker labels skipped: {str(e)[:120]}"
    if len(tags) != len(segs) or any(t not in letters for t in tags):
        return f"speaker labels skipped: model returned {len(tags)} labels for {len(segs)} lines"
    for s, t in zip(segs, tags):
        s["speaker"] = t
    return f"speaker labels guessed by local model {SPEAKER_MODEL}; check them"


def render_txt(rec):
    head = [f"Title:    {rec.get('title') or '-'}", f"From:     {rec.get('uploader') or rec.get('source_file') or '-'}"]
    if rec.get("url"):
        head.append(f"Link:     {rec['url']}")
    head += [f"Engine:   {rec['engine']}", f"Words:    {rec['words']}  ·  {rec['words_per_min'] or '?'} words/min  ·  duration {rec.get('duration') or '?'} s",
             f"Hook (first {HOOK_SECONDS:g} s): {rec['hook'] or '-'}"]
    if rec.get("notes"):
        head.append("Notes:    " + "; ".join(rec["notes"]))
    body = [f"[{int(s['start'] // 60)}:{s['start'] % 60:04.1f}] " + (f"{s['speaker']}: " if s.get("speaker") else "") + s["text"]
            for s in rec["segments"]]
    return "\n".join(head) + "\n\n" + "\n".join(body) + "\n"


def main(argv=None):
    ap = argparse.ArgumentParser(description="link or file -> timed transcript")
    ap.add_argument("source", help="video link (YouTube, Instagram, TikTok, Facebook, X, ...) or a local video/audio file")
    ap.add_argument("--speakers", type=int, choices=[2, 3, 4], help="label lines by speaker (local model guess)")
    ap.add_argument("--cookies", choices=["chrome", "safari", "firefox"], help="use your browser login (Instagram/Facebook)")
    ap.add_argument("--model", default="small", help="whisper model: tiny, base, small (default), medium")
    ap.add_argument("--out", default=str(OUT_DIR), help="output folder")
    a = ap.parse_args(argv)
    out = Path(a.out).expanduser()
    out.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="get_script_"))
    try:
        meta, segs, audio = fetch(a.source, work, a.cookies)
        notes = []
        if segs is None:
            print(f"🎙  transcribing with faster-whisper ({a.model}) on CPU ...", flush=True)
            segs, lang, dur = transcribe(audio, a.model)
            meta.update(engine=f"whisper:{a.model}", language=lang)
            meta["duration"] = meta.get("duration") or dur
        if not segs:
            sys.exit("❌ no speech found")
        if a.speakers:
            notes.append(label_speakers(segs, a.speakers))
        rec = {**meta, **stats(segs, meta.get("duration")), "segments": segs, "notes": notes,
               "speakers_guessed": bool(a.speakers), "for": "study only: reuse structure, never wording"}
        slug = slugify(meta.get("title")) + (f"_{meta['id']}" if meta.get("id") else "")
        (out / f"{slug}.json").write_text(json.dumps(rec, indent=1, ensure_ascii=False))
        txt = render_txt(rec)
        (out / f"{slug}.txt").write_text(txt)
        print(txt[:1500] + ("..." if len(txt) > 1500 else ""))
        print(f"✅ saved {out / slug}.txt / .json")
        return rec
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    main()
