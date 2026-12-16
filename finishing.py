#!/usr/bin/env python3
"""Shared finishing layer for every renderer (Shorts today; course and ad renderers call the same functions later).

- join_clips():        scene clips -> one background video, with crossfades (or the old hard cuts).
- highlight_ass():     word-by-word caption file: the spoken word lights up inside a 3-word line.
- audio_graph():       voice + optional music bed (ducked under the voice) + EBU R128 loudness to -14 LUFS, 48 kHz.
- music_entry():       licensed music lookup; a track must be listed in ~/faceless_content/music/library.json.
- pace_clip():         opt-in motion: slow push/pull + punch-in reframes (calm / fast), subpixel-smooth.
- build_sfx_library() / sfx_plan(): in-house synthesized SFX (whoosh, hit, riser, pop) placed on cuts and reveals.
- final_video_args(): final-encode video settings (~10 Mbps ABR, High profile, faststart).
- write_render_meta(): render.json, so tools (Studio Desk) can tell a dry run / no-spend / music render apart.

Stdlib only; Python 3.9.
"""
import json, re, shutil, subprocess, time
from pathlib import Path

FPS = 30
FADE = 0.30                      # crossfade length in seconds
LOUDNESS = "I=-14:TP=-1.5:LRA=11"  # YouTube/TikTok playback target
# narration has ~17 dB peak-to-loudness; without this, the -1.5 dBTP ceiling stops levelling ~1.5 dB short of -14
VOICE_DYNAMICS = "acompressor=threshold=0.1:ratio=4:attack=5:release=100:makeup=2,alimiter=limit=0.5:attack=2:release=50:level=false"
MUSIC_DIR = Path.home() / "faceless_content" / "music"
SYSTEM_FONTS = "/System/Library/Fonts/Supplemental"


def frame_round(d, fps=FPS):
    """Durations on whole frames, so the clips we make are as long as we planned."""
    return max(round(d * fps), 1) / fps


def probe_duration(path, ffprobe, ff=None):
    """Duration via ffprobe; falls back to parsing `ffmpeg -i` (this Mac ships ffmpeg without ffprobe)."""
    if ffprobe and Path(ffprobe).exists() or (ffprobe and shutil.which(ffprobe)):
        out = subprocess.check_output([ffprobe, "-v", "error", "-show_entries", "format=duration",
                                       "-of", "default=noprint_wrappers=1:nokey=1", str(path)])
        return float(out.decode().strip())
    err = subprocess.run([ff or "ffmpeg", "-i", str(path)], capture_output=True, text=True).stderr
    m = re.search(r"Duration: (\d+):(\d+):([\d.]+)", err)
    if not m:
        raise RuntimeError(f"cannot read duration of {path}")
    h, mn, sec = m.groups()
    return int(h) * 3600 + int(mn) * 60 + float(sec)


# ---------------------------------------------------------------- transitions

def join_clips(clips, out, ff, ffp, transitions="crossfade", fade=FADE, size=(1080, 1920)):
    """Join scene clips. 'crossfade': each clip except the last must already be `fade` s longer than its scene, so the
    cut lands on the scene boundary and the total length is unchanged. 'none': the old stream-copy hard cuts."""
    clips = [Path(c) for c in clips]
    if transitions == "none" or len(clips) < 2:
        lst = Path(out).with_name("clips.txt")
        lst.write_text("".join(f"file '{c.as_posix()}'\n" for c in clips))
        subprocess.run([ff, "-y", "-f", "concat", "-safe", "0", "-i", str(lst), "-c", "copy", str(out)],
                       check=True, capture_output=True)
        return
    w, h = size
    durs = [probe_duration(c, ffp, ff) for c in clips]  # real lengths, not planned ones
    args, parts = [], []
    for i, c in enumerate(clips):
        args += ["-i", str(c)]
        # xfade refuses mismatched inputs: normalise size, fps, pixel format, aspect and timebase
        parts.append(f"[{i}:v]scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h},fps={FPS},"
                     f"format=yuv420p,setsar=1,settb=AVTB[n{i}]")
    prev, length = "n0", durs[0]
    for i in range(1, len(clips)):
        offset = max(length - fade, 0.0)
        lab = f"x{i}"
        parts.append(f"[{prev}][n{i}]xfade=transition=fade:duration={fade:.3f}:offset={offset:.3f}[{lab}]")
        prev, length = lab, length + durs[i] - fade
    subprocess.run([ff, "-y", *args, "-filter_complex", ";".join(parts), "-map", f"[{prev}]", "-an",
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", "16", "-pix_fmt", "yuv420p", str(out)],
                   check=True, capture_output=True)


# ---------------------------------------------------------------- captions

def _t(t):
    t = max(t, 0.0)
    h, m = int(t // 3600), int(t % 3600 // 60)
    return f"{h}:{m:02d}:{t % 60:05.2f}"


def _clean(word):
    return re.sub(r"[{}\\]", "", word).upper()  # braces/backslashes would be read as ASS override codes


def word_lines(words, max_words=3, max_chars=18):
    """Up to 3 words, break after punctuation, and start a new line before it passes `max_chars` (keeps captions big)."""
    lines, cur = [], []
    for w in words:
        if cur and len(" ".join(x["text"] for x in cur + [w])) > max_chars:
            lines.append(cur)
            cur = []
        cur.append(w)
        if len(cur) >= max_words or re.search(r"[.,!?;:]$", w["text"]):
            lines.append(cur)
            cur = []
    if cur:
        lines.append(cur)
    return lines


def _fit_size(text, size, max_w, font_file):
    """Largest size <= `size` at which `text` (with the active word 8% wider) fits on one line. Pillow's width is rescaled
    to libass's (which sizes by ascent+descent, not the em)."""
    try:
        from PIL import ImageFont
        while size > 44:
            f = ImageFont.truetype(font_file, size)
            asc, desc = f.getmetrics()
            # libass maps Fontsize to ascent+descent, Pillow to the em: rescale Pillow's width to libass's
            w = f.getlength(text) * size / (asc + desc) * 1.08
            if w <= max_w:
                break
            size -= 4
    except (OSError, ImportError):
        pass
    return size


def highlight_ass(words, total, path, font="Arial Black", size=80, active="&H15CCFA&", y_bottom=565,
                  font_file=SYSTEM_FONTS + "/Arial Black.ttf", side=150, top_until=0.0, y_top=240):
    """3-word lines; the word being spoken turns yellow and grows slightly. Each line gets one fixed size that fits on
    one row (\\q2 = never re-wrap), so the line does not jump while the highlight moves. Opaque box behind the text;
    bottom margin keeps it above the Shorts title area, side margins keep it clear of the right-hand buttons.
    When `top_until > 0`, lines starting before `top_until` use top-center alignment (y_top) to keep the hero foreground clear."""
    top_style = (
        f"Style: CapTop,{font},{size},&H00FFFFFF,&H000000FF,&H40000000,&H40000000,0,0,0,0,100,100,0,0,3,14,0,8,{side},{side},{y_top},1\n"
        if top_until and top_until > 0 else ""
    )
    head = ("[Script Info]\nScriptType: v4.00+\nPlayResX: 1080\nPlayResY: 1920\nWrapStyle: 2\nScaledBorderAndShadow: yes\n\n"
            "[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, "
            "Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, "
            "MarginR, MarginV, Encoding\n"
            f"Style: Cap,{font},{size},&H00FFFFFF,&H000000FF,&H40000000,&H40000000,0,0,0,0,100,100,0,0,3,14,0,2,{side},{side},{y_bottom},1\n"
            f"{top_style}\n"
            "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n")
    ev = []
    lines = word_lines(words)
    flat = [w for ln in lines for w in ln]
    k = 0
    for ln in lines:
        fs = _fit_size(" ".join(_clean(x["text"]) for x in ln), size, 1080 - 2 * side - 40, font_file)
        line_style = "CapTop" if (top_until and top_until > 0 and ln[0]["start"] < top_until) else "Cap"
        for w in ln:
            st = 0.0 if k == 0 else w["start"]
            en = flat[k + 1]["start"] if k + 1 < len(flat) else total
            txt = " ".join((f"{{\\c{active}\\fscx108\\fscy108}}{_clean(x['text'])}{{\\c&HFFFFFF&\\fscx100\\fscy100}}"
                            if x is w else _clean(x["text"])) for x in ln)
            ev.append(f"Dialogue: 0,{_t(st)},{_t(max(en, st + 0.04))},{line_style},,0,0,0,,{{\\q2\\fs{fs}}}{txt}")
            k += 1
    Path(path).write_text(head + "\n".join(ev) + "\n", encoding="utf-8")


def ass_filter(ass_path, fontsdir=SYSTEM_FONTS):
    p = str(ass_path).replace("\\", "/").replace(":", "\\:").replace("'", "\\'")
    return f"subtitles=filename='{p}':fontsdir='{fontsdir}'"


def caption_chain(ass_path, total, src="0:v", out="v"):
    """Full video chain: highlight captions + a top progress bar that fills over the video's length."""
    return (f"[{src}]{ass_filter(ass_path)},drawbox=x=0:y=0:w=iw:h=12:color=0x1E293B@0.6:t=fill[cap];"
            f"color=c=0xFACC15:s=1080x12:r={FPS}:d={total:.3f}[pb];"
            f"[cap][pb]overlay=x='-w+W*t/{total:.3f}':y=0:eval=frame[{out}]")


# ---------------------------------------------------------------- music + audio

def music_library():
    p = MUSIC_DIR / "library.json"
    try:
        return json.loads(p.read_text())
    except (OSError, ValueError):
        return []


_UNVERIFIED_RE = re.compile(r"\b(unverified|verify\s+licen[cs]e|pending\s+licen[cs]e)\b", re.I)


def is_music_verified(entry):
    """True if library.json has verified=true (owner sign-off). Otherwise False when verified=false or the notes flag the licence as unverified."""
    if entry.get("verified") is True:  # explicit owner sign-off wins over old notes
        return True
    if entry.get("verified") is False:
        return False
    notes = str(entry.get("notes") or "")
    return not bool(_UNVERIFIED_RE.search(notes))


def music_entry(name, allow_unverified=True):
    """A track is usable only if library.json lists it with a licence and source. Returns the entry with a full path."""
    for e in music_library():
        if e.get("file") == name or Path(e.get("file", "")).stem == name:
            f = MUSIC_DIR / e["file"]
            if not f.exists():
                raise FileNotFoundError(f"music file missing: {f}")
            if not e.get("license") or not e.get("source"):
                raise ValueError(f"music '{name}' has no license/source in library.json; add them before using it")
            if not allow_unverified and not is_music_verified(e):
                raise ValueError(f"music '{name}' has an unverified licence in library.json; verify it or pass --allow-unverified-music")
            return {**e, "path": str(f)}
    raise LookupError(f"music '{name}' is not in {MUSIC_DIR / 'library.json'} (licensed tracks only)")


def pick_music(allow_unverified=False, state_path=None):
    """Rotate through licensed tracks in library.json. Skips entries with unverified licence notes
    unless `allow_unverified=True`. Raises clearly if the library is empty or has no eligible tracks."""
    lib = music_library()
    if not lib:
        raise LookupError(f"music library is empty ({MUSIC_DIR / 'library.json'}); add licensed tracks before rendering")
    eligible = []
    skipped_unverified = 0
    for e in lib:
        fn = e.get("file")
        if not fn or not e.get("license") or not e.get("source"):
            continue
        f = MUSIC_DIR / fn
        if not f.exists():
            continue
        if not allow_unverified and not is_music_verified(e):
            skipped_unverified += 1
            continue
        eligible.append({**e, "path": str(f)})
    if not eligible:
        if skipped_unverified:
            raise ValueError(
                f"no verified music tracks in {MUSIC_DIR / 'library.json'} "
                f"({skipped_unverified} track(s) have unverified licence notes; verify them or pass --allow-unverified-music)"
            )
        raise LookupError(f"no usable music tracks in {MUSIC_DIR / 'library.json'} (check file paths, license, and source)")
    sp = Path(state_path) if state_path else (MUSIC_DIR / ".rotation.json")
    last_idx = -1
    try:
        last_idx = int(json.loads(sp.read_text()).get("index", -1))
    except (OSError, ValueError, TypeError):
        last_idx = -1
    idx = (last_idx + 1) % len(eligible)
    try:
        sp.parent.mkdir(parents=True, exist_ok=True)
        sp.write_text(json.dumps({"index": idx, "last_file": eligible[idx]["file"]}, indent=1))
    except OSError:
        pass
    return eligible[idx]


def audio_graph(voice, total, mode="mastered", music=None, hum=None, music_db=-17.0, sfx=None):
    """Return (filter_complex fragment, output label).
    mode 'classic' = the old voice + 55 Hz hum mix, untouched. mode 'mastered' = voice (+ ducked music) WITHOUT loudness;
    master_audio() then levels it in two measured passes. `sfx` = events from sfx_input_args() (each has 'input', 't',
    'gain_db'): mixed at fixed gain under the voice, on a limited bus, before mastering (mastered mode only)."""
    if mode == "classic":
        return f"[{hum}]volume=0.035[d];[{voice}][d]amix=inputs=2:duration=first[a]", "a"
    mx = "mx0" if sfx else "mx"  # with sfx=None the graph is exactly the pre-SFX one
    if music:
        fade_out = max(total - 1.5, 0.0)
        g = (f"[{voice}]{VOICE_DYNAMICS},asplit=2[vo][vsc];"
             f"[{music}]atrim=0:{total:.3f},asetpts=N/SR/TB,volume={music_db}dB,"
             f"afade=t=in:d=0.8,afade=t=out:st={fade_out:.3f}:d=1.5[m0];"
             f"[m0][vsc]sidechaincompress=threshold=0.015:ratio=8:attack=20:release=400:makeup=1[md];"  # duck under voice
             f"[vo][md]amix=inputs=2:duration=first:normalize=0[{mx}]")
    else:
        g = f"[{voice}]{VOICE_DYNAMICS}[{mx}]"
    if sfx:
        g += ";" + sfx_graph(sfx) + f";[{mx}]aformat=channel_layouts=stereo[mxs];[mxs][sfx]amix=inputs=2:duration=first:normalize=0[mx]"
    return g, "mx"


def master_audio(ff, input_args, graph, label, total, folder):
    """Mix -> measure -> level (two-pass EBU R128, linear) -> 48 kHz WAV. One-pass loudnorm undershoots on 30-60 s
    clips, so the target is only hit reliably when it is measured first. Returns (wav path, measured dict)."""
    folder = Path(folder)
    raw, out = folder / "mix_raw.wav", folder / "mix_master.wav"
    subprocess.run([ff, "-y", *input_args, "-filter_complex", graph, "-map", f"[{label}]", "-t", f"{total:.3f}",
                    "-ar", "48000", str(raw)], check=True, capture_output=True)
    err = subprocess.run([ff, "-hide_banner", "-nostats", "-i", str(raw), "-af", f"loudnorm={LOUDNESS}:print_format=json",
                          "-f", "null", "-"], capture_output=True, text=True).stderr
    m = json.loads(err[err.rindex("{"):err.rindex("}") + 1])
    second = (f"loudnorm={LOUDNESS}:measured_I={m['input_i']}:measured_TP={m['input_tp']}:measured_LRA={m['input_lra']}:"
              f"measured_thresh={m['input_thresh']}:offset={m['target_offset']}:linear=true,aresample=48000")
    subprocess.run([ff, "-y", "-i", str(raw), "-af", second, "-ar", "48000", str(out)], check=True, capture_output=True)
    raw.unlink()
    return out, m


# ---------------------------------------------------------------- final encode

def final_video_args():
    """Video args for the FINAL (published) encode only; intermediates keep their own CRF settings. One-pass ABR with a
    VBV cap, so even dark, low-motion footage lands at YouTube's ~8 Mbps 1080p30 recommendation (CRF alone gives ~4)."""
    return ["-c:v", "libx264", "-preset", "medium", "-profile:v", "high", "-pix_fmt", "yuv420p",
            "-b:v", "10M", "-maxrate", "12M", "-bufsize", "24M", "-movflags", "+faststart"]


# ---------------------------------------------------------------- pace (motion + punch-in reframes)

# push = continuous slow zoom over the whole clip; every = target seconds between punch-in reframes; min_scene = shortest
# visible scene that gets reframes; levels = zoom of each reframe (first is always the wide shot, so crossfades match);
# pan = horizontal offset of a reframe (fraction of frame width, clamped inside the picture). Zoom capped near 1.14:
# beyond that 1080p stock visibly softens.
PACE_STYLES = {
    "calm": {"push": 0.045, "every": 2.2, "min_scene": 3.2, "levels": [1.0, 1.08], "pan": 0.02},
    "fast": {"push": 0.07, "every": 1.6, "min_scene": 2.2, "levels": [1.0, 1.14, 1.06, 1.12], "pan": 0.035},
}
PACE_EDGE = 0.55  # no reframe closer than this to a clip's start or to the start of its crossfade tail


def pace_plan(visible, style, seed=0):
    """Reframe times (s, within the clip) and their (zoom, x-offset) levels for one scene. Pure, so it can be tested."""
    st = PACE_STYLES[style]
    if visible < st["min_scene"]:
        return [], [(1.0, 0.0)]
    n = max(int(round(visible / st["every"])), 2)
    while n > 1 and visible / n < PACE_EDGE * 2:
        n -= 1
    times = [visible * k / n for k in range(1, n)]
    times = [t for t in times if PACE_EDGE <= t <= visible - PACE_EDGE]
    lv, segs = st["levels"], []
    for k in range(len(times) + 1):
        z = lv[k % len(lv)] if k else 1.0
        side = 1 if (k + seed) % 2 else -1
        segs.append((z, 0.0 if z <= 1.0 else side * min(st["pan"], 0.9 * (0.5 - 0.5 / z))))
    return times, segs


def _piecewise(frames, values):
    """ffmpeg expression: values[k] for input frame index `in` in [frames[k-1], frames[k])."""
    e = f"{values[-1]:.5f}"
    for f, v in reversed(list(zip(frames, values))):
        e = f"if(lt(in,{f}),{v:.5f},{e})"
    return e


def pace_filter(dur, style, seed=0, tail=0.0, still=False, fps=FPS):
    """perspective-based reframe: maps a float crop window of the source to the full frame with subpixel (linear)
    sampling, so slow pushes do not jitter the way zoompan's integer crop does. Returns (filter, reframe times)."""
    st = PACE_STYLES[style]
    times, segs = pace_plan(max(dur - tail, 0.0), style, seed)
    frames = [int(round(t * fps)) for t in times]
    n_all = max(int(round(dur * fps)), 1)
    push = 0.0 if still else st["push"]  # still-image clips already carry their own Ken Burns push
    # alternate push-in / pull-out between scenes; written so z never dips below the reframe level (a window even 1e-16
    # wider than the frame makes perspective fail with EINVAL)
    ramp = f"min(in/{n_all},1)" if seed % 2 == 0 else f"max(1-in/{n_all},0)"
    lev = _piecewise(frames, [z for z, _ in segs])
    off = _piecewise(frames, [o for _, o in segs])
    z = f"(({lev})*(1+{push:.5f}*{ramp}))"
    cx = f"clip(0.5+({off}),0.5/{z},1-0.5/{z})"
    x0, x1 = f"W*({cx}-0.5/{z})", f"W*({cx}+0.5/{z})"
    y0, y1 = f"H*(0.5-0.5/{z})", f"H*(0.5+0.5/{z})"
    vf = (f"perspective=x0='{x0}':y0='{y0}':x1='{x1}':y1='{y0}':x2='{x0}':y2='{y1}':x3='{x1}':y3='{y1}'"
          f":interpolation=linear:sense=source:eval=frame,setsar=1,format=yuv420p")
    return vf, times


def pace_clip(src, out, ff, style="off", seed=0, tail=0.0, still=False, ffp=None):
    """Paced copy of one finished scene clip (1080x1920/30). 'off' returns `src` untouched (no re-encode). Frame count,
    size and fps are preserved: perspective is one frame in, one frame out. `tail` = crossfade overlap at the clip's end
    (kept free of reframes). Returns (path, reframe times within the clip)."""
    if style in (None, "off"):
        return Path(src), []
    if style not in PACE_STYLES:
        raise ValueError(f"unknown pace style '{style}' (off, {', '.join(PACE_STYLES)})")
    dur = probe_duration(src, ffp, ff)
    vf, times = pace_filter(dur, style, seed=seed, tail=tail, still=still)
    subprocess.run([ff, "-y", "-i", str(src), "-an", "-vf", vf, "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
                    "-pix_fmt", "yuv420p", str(out)], check=True, capture_output=True)
    return Path(out), times


# ---------------------------------------------------------------- SFX (generated in-house, no downloads)

SFX_DIR = Path.home() / "faceless_content" / "sfx"
SFX_LICENSE = "generated in-house (ffmpeg synthesis)"
SFX_PEAK_DB = -3.0
_NOISE = "(2*random(0)-1)"
# name -> (duration s, lavfi graph producing [out] stereo, description). Envelopes are sample-accurate (aevalsrc), the
# whoosh 'sweep' is three noise bands peaking low -> mid -> high while panning left -> right.
SFX_RECIPES = {
    "whoosh": (0.70, (
        "aevalsrc=exprs='{n}*exp(-pow((t-0.27)/0.11,2))':d=0.7:s=48000,bandpass=f=450:width_type=o:w=1.6[b1];"
        "aevalsrc=exprs='{n}*exp(-pow((t-0.35)/0.10,2))':d=0.7:s=48000,bandpass=f=1500:width_type=o:w=1.6[b2];"
        "aevalsrc=exprs='{n}*0.8*exp(-pow((t-0.42)/0.09,2))':d=0.7:s=48000,bandpass=f=4200:width_type=o:w=1.4[b3];"
        "[b1][b2][b3]amix=inputs=3:normalize=0,pan=stereo|c0=c0|c1=c0[m];"
        "aevalsrc=exprs='sqrt(0.5-0.35*(2*t/0.7-1))|sqrt(0.5+0.35*(2*t/0.7-1))':d=0.7:s=48000:c=stereo[pn];"
        "[m][pn]amultiply,afade=t=out:st=0.62:d=0.08[out]"), "filtered noise sweep, left to right"),
    "hit": (1.40, (
        "aevalsrc=exprs='0.8*sin(2*PI*(55*t+60*(1-exp(-10*t))/10))*exp(-3*t)"
        "+0.35*sin(2*PI*(110*t+120*(1-exp(-10*t))/10))*exp(-5*t)+0.3*{n}*exp(-35*t)':d=1.4:s=48000,"
        "highpass=f=35,lowpass=f=2500,afade=t=in:d=0.004,aecho=0.8:0.5:70|130:0.25|0.15,afade=t=out:st=1.2:d=0.2,"
        "pan=stereo|c0=c0|c1=c0[out]"), "soft low boom for a reveal"),
    "riser": (1.60, (
        "aevalsrc=exprs='{n}*pow(t/1.6,2.5)':d=1.6:s=48000,highpass=f=1800,lowpass=f=9000[nz];"
        "aevalsrc=exprs='0.25*(t/1.6)*sin(2*PI*300*1.6/log(4)*(pow(4,t/1.6)-1))':d=1.6:s=48000[ch];"
        "[nz][ch]amix=inputs=2:normalize=0,afade=t=in:d=0.3,afade=t=out:st=1.56:d=0.04,"
        "pan=stereo|c0=c0|c1=c0[out]"), "noise + rising tone, 300 -> 1200 Hz, ends on the reveal"),
    "pop": (0.15, (
        "aevalsrc=exprs='sin(2*PI*(650*t+650*(1-exp(-40*t))/40))*exp(-45*t)+0.25*{n}*exp(-400*t)':d=0.15:s=48000,"
        "highpass=f=200,afade=t=in:d=0.002,afade=t=out:st=0.12:d=0.03,pan=stereo|c0=c0|c1=c0[out]"),
        "short bubble pop for a number / text pop"),
}


def _peak_db(ff, path):
    err = subprocess.run([ff, "-hide_banner", "-nostats", "-i", str(path), "-af", "volumedetect", "-f", "null", "-"],
                         capture_output=True, text=True).stderr
    m = re.search(r"max_volume: (-?[\d.]+) dB", err)
    return float(m.group(1)) if m else None


def build_sfx_library(ff, folder=SFX_DIR, force=False):
    """Render the SFX set once (48 kHz stereo WAV, peak normalised to SFX_PEAK_DB) and write library.json. Returns the
    library list. Files already present are reused unless `force`."""
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    lib = []
    for name, (dur, graph, desc) in SFX_RECIPES.items():
        f = folder / f"{name}.wav"
        if force or not f.exists():
            raw = folder / f".{name}_raw.wav"
            subprocess.run([ff, "-y", "-filter_complex", graph.format(n=_NOISE), "-map", "[out]", "-t", f"{dur:.3f}",
                            "-ar", "48000", str(raw)], check=True, capture_output=True)
            gain = SFX_PEAK_DB - (_peak_db(ff, raw) or 0.0)
            subprocess.run([ff, "-y", "-i", str(raw), "-af", f"volume={gain:.2f}dB", "-ar", "48000", "-c:a", "pcm_s16le",
                            str(f)], check=True, capture_output=True)
            raw.unlink()
        lib.append({"name": name, "file": f.name, "duration": round(probe_duration(f, None, ff), 3),
                    "peak": _peak_db(ff, f), "description": desc, "license": SFX_LICENSE})
    (folder / "library.json").write_text(json.dumps(lib, indent=2))
    return lib


# Where the audible centre of each sound sits inside its file (s): a whoosh peaks at ~0.35 s, so it starts that much
# before the moment it marks. A riser ends on its moment.
SFX_ANCHOR = {"whoosh": 0.35, "hit": 0.0, "riser": 1.60, "pop": 0.0}
# Gains (dB) relative to the -3 dBFS-peak files, mixed against the voice (which peaks near -6 dBFS before mastering).
# Measured on the geminids demo (momentary loudness of the mastered mix, voice ~-15..-16 LUFS): calm whoosh in a speech
# gap -27, hit -24; fast whoosh -25, hit -22. At -25/-21 dB they sat ~3 dB lower (whoosh -30): too faint on a phone.
SFX_DENSITY = {
    "calm": {"whoosh": -22.0, "whoosh_every": 2, "hit": -18.0, "riser": None, "pop": None},
    "fast": {"whoosh": -20.0, "whoosh_every": 1, "hit": -16.0, "riser": -24.0, "pop": -23.0},
}


def sfx_plan(scene_starts, total, density="calm", reveal=None, words=None, cut_offset=0.0, max_pops=6):
    """SFX events [{'name','t','gain_db'}], t = when the sound STARTS (s). Whooshes are centred on scene cuts
    (`cut_offset` = middle of the crossfade); `reveal` = 1-based scene that gets a hit (fast: plus a riser into it);
    fast also pops on spoken numbers (`words` with 'text'/'start'). calm uses every 2nd cut, so not every cut swooshes."""
    d = SFX_DENSITY[density]
    ev = []
    cuts = list(scene_starts[1:])
    rv = reveal if (reveal and 1 < reveal <= len(scene_starts)) else None
    for k, s in enumerate(cuts, start=2):  # k = scene number that starts at this cut
        if k == rv or (k - 2) % d["whoosh_every"]:
            continue
        ev.append({"name": "whoosh", "t": s + cut_offset - SFX_ANCHOR["whoosh"], "gain_db": d["whoosh"]})
    if rv:
        th = scene_starts[rv - 1] + cut_offset
        if d["riser"] is not None and th >= SFX_ANCHOR["riser"]:
            ev.append({"name": "riser", "t": th - SFX_ANCHOR["riser"], "gain_db": d["riser"]})
        ev.append({"name": "hit", "t": th, "gain_db": d["hit"]})
    if d["pop"] is not None and words:
        last = -9.0
        for w in words:
            if re.search(r"\d", w.get("text", "")) and w["start"] - last >= 1.0 and max_pops > 0:
                ev.append({"name": "pop", "t": w["start"], "gain_db": d["pop"]})
                last, max_pops = w["start"], max_pops - 1
    ev = [{**e, "t": round(max(e["t"], 0.0), 3)} for e in ev if e["t"] < total - 0.1]
    return sorted(ev, key=lambda e: e["t"])


def sfx_input_args(events, first_index, folder=SFX_DIR):
    """ffmpeg -i args (one input per event) and the events tagged with their input label for audio_graph(sfx=...)."""
    args, tagged = [], []
    for j, e in enumerate(events):
        args += ["-i", str(Path(folder) / f"{e['name']}.wav")]
        tagged.append({**e, "input": f"{first_index + j}:a"})
    return args, tagged


def sfx_graph(events):
    """SFX bus: each event at its gain, delayed to its time, summed, then a limiter so transients cannot push the
    pre-master true peak (loudnorm would otherwise fall back from linear to dynamic mode). Output label [sfx]."""
    parts = []
    for j, e in enumerate(events):
        ms = int(round(e["t"] * 1000))
        parts.append(f"[{e['input']}]aformat=sample_rates=48000:channel_layouts=stereo,volume={e['gain_db']:.1f}dB,"
                     f"adelay=delays={ms}:all=1[sx{j}]")
    ins = "".join(f"[sx{j}]" for j in range(len(events)))
    parts.append(f"{ins}amix=inputs={len(events)}:duration=longest:normalize=0,"
                 f"alimiter=limit=0.35:attack=1:release=60:level=false[sfx]")
    return ";".join(parts)


# ---------------------------------------------------------------- render metadata

def write_render_meta(folder, **info):
    meta = {"created": int(time.time()), **info}
    Path(folder, "render.json").write_text(json.dumps(meta, indent=2))
    return meta
