#!/usr/bin/env python3
"""
Hook Finisher — audio finishing layer for vertical Shorts, after stitching.

Polishes a stitched vertical video to a consistent master:
1080x1920, 48 kHz stereo AAC, -14.0 LUFS integrated, true peak <= -1.5 dBFS.
Beat/cut-synced SFX cues (whoosh / riser / impact / pop) are mixed at subtle
levels relative to the voice, background music is sidechain-ducked under the
voiceover, and loudness is normalized with a two-pass loudnorm and verified
with ffprobe + ebur128. $0, local, ffmpeg only — no APIs.

Usage:
  python3 hook_finisher.py finish --video stitched.mp4 --out final.mp4 \
      [--voiceover vo.wav] [--music track.mp3] [--cues cues.json] \
      [--sfx-dir sfx/] [--sfx-db -18] [--music-db -8] \
      [--target-lufs -14.0] [--true-peak -1.5] [--preset medium] \
      [--report report.json]
  python3 hook_finisher.py make-sfx [--sfx-dir sfx/]
  python3 hook_finisher.py verify final.mp4

Cues JSON: a list (or {"cues": [...]}) of
  {"time": 1.25, "sfx": "whoosh", "gain_db": -18}
`time` is seconds from video start; `sfx` is a cue name resolved to
<sfx-dir>/<name>.wav (or an explicit path); `gain_db` is optional and
overrides --sfx-db for that cue. Levels are relative to the voiceover,
which sits at 0 dB in the mix; the default -18 dB keeps cues felt, not
heard. The starter cues in sfx/ are synthesized procedurally (make-sfx);
drop in real WAVs with the same names to replace them.

Audio behaviour:
  - Voiceover is the reference. Music loops/trims to length, sits at
    --music-db, and is sidechain-ducked further while the voice speaks.
  - No voiceover: music + SFX only. Neither: the video's own audio
    (or silence) is the base, SFX still apply.
  - Two-pass loudnorm: the mix is rendered to a temp WAV, measured,
    then the final encode applies loudnorm with the measured values
    (linear mode). Output is verified with ebur128; if true peak or
    integrated loudness miss the target, one retry runs with a stricter
    peak ceiling / dynamic mode.
  - Video is scaled/padded to 1080x1920 (never stretched), SAR 1.

A JSON report is printed to stdout (logs go to stderr). Exit code is
non-zero if ffmpeg fails or verification fails; a failed run leaves no
partial output file.
"""
import argparse, json, re, shutil, subprocess, sys, tempfile, time
from pathlib import Path

TARGET_W, TARGET_H = 1080, 1920
SAMPLE_RATE = 48000
DEFAULT_SFX_DB = -18.0          # spec range: -16..-20 dB relative to voice
DEFAULT_MUSIC_DB = -8.0
SFX_PEAK_DBFS = -6.0            # starter cues peak-normalized to this
DEFAULT_SFX_DIR = Path(__file__).resolve().parent / "assets_sfx"


def _ffmpeg_exe():
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return "ffmpeg"


def _ffprobe_exe():
    return shutil.which("ffprobe")


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", file=sys.stderr, flush=True)


def run(cmd, what="ffmpeg"):
    cmd = list(cmd)
    if cmd and str(cmd[0]) == "ffmpeg":
        cmd[0] = _ffmpeg_exe()
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        tail = "\n".join(r.stderr.strip().splitlines()[-15:])
        raise RuntimeError(f"{what} failed ({' '.join(map(str, cmd[:6]))}...):\n{tail}")
    return r


def _probe_via_ffmpeg(path):
    """Fallback media probe using `ffmpeg -i` when ffprobe is not on PATH."""
    r = subprocess.run([_ffmpeg_exe(), "-i", str(path)], capture_output=True, text=True)
    err = r.stderr or ""
    dur = 0.0
    m_dur = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", err)
    if m_dur:
        dur = int(m_dur.group(1)) * 3600 + int(m_dur.group(2)) * 60 + float(m_dur.group(3))
    w = h = fps = None
    m_v = re.search(r"Stream #.*Video:.*?,\s*(\d{2,5})x(\d{2,5})", err)
    if m_v:
        w, h = int(m_v.group(1)), int(m_v.group(2))
        m_fps = re.search(r"(\d+(?:\.\d+)?)\s*fps", err[m_v.start():m_v.start() + 240])
        if m_fps:
            fps = round(float(m_fps.group(1)), 3)
    has_audio = False
    acodec = sr = ch = None
    m_a = re.search(r"Stream #.*Audio:\s*([a-zA-Z0-9_]+).*?,\s*(\d+)\s*Hz,\s*([^,\n]+)", err)
    if m_a:
        has_audio = True
        acodec = m_a.group(1).lower()
        sr = int(m_a.group(2))
        ch_tok = m_a.group(3).strip().lower()
        ch = 1 if "mono" in ch_tok else (2 if "stereo" in ch_tok else None)
    if not m_dur and not m_v and not m_a:
        raise RuntimeError(f"ffmpeg probe failed on {path}: {err.strip()[-200:]}")
    return {
        "duration_s": dur,
        "width": w,
        "height": h,
        "fps": fps,
        "has_audio": has_audio,
        "audio_codec": acodec,
        "sample_rate": sr,
        "channels": ch,
    }


def probe(path):
    """ffprobe (or ffmpeg -i fallback) -> dict with duration/dims/fps/audio info."""
    ffp = _ffprobe_exe()
    if not ffp:
        return _probe_via_ffmpeg(path)
    cmd = [ffp, "-v", "error", "-show_streams", "-show_format",
           "-of", "json", str(path)]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"ffprobe failed on {path}: {r.stderr.strip()}")
    data = json.loads(r.stdout)
    streams = data.get("streams", [])
    video = next((s for s in streams if s["codec_type"] == "video"), None)
    audio = next((s for s in streams if s["codec_type"] == "audio"), None)
    fps = None
    if video:
        frac = video.get("avg_frame_rate") or video.get("r_frame_rate") or ""
        if "/" in frac:
            num, den = frac.split("/")
            if float(den):
                fps = round(float(num) / float(den), 3)
    fmt = data.get("format", {})
    return {
        "duration_s": float(fmt.get("duration") or 0),
        "width": video.get("width") if video else None,
        "height": video.get("height") if video else None,
        "fps": fps,
        "has_audio": audio is not None,
        "audio_codec": audio.get("codec_name") if audio else None,
        "sample_rate": int(audio["sample_rate"]) if audio and audio.get("sample_rate") else None,
        "channels": audio.get("channels") if audio else None,
    }


# --- starter SFX synthesis ---------------------------------------------------
# Procedural cues so the tool works out of the box at $0. They are clean and
# subtle by design; replace the WAVs in sfx/ with recorded/library cues
# (same filenames) for production quality.

def _sfx_sources():
    """name -> (ffmpeg input args, filter_complex or None, duration_s)"""
    sr = SAMPLE_RATE
    return {
        # Filtered noise swell.
        "whoosh": (
            ["-f", "lavfi", "-i", f"anoisesrc=d=0.7:c=white:a=0.7:sample_rate={sr}"],
            "[0:a]bandpass=f=900:w=700,afade=t=in:d=0.25,"
            "afade=t=out:st=0.35:d=0.35[a]",
        ),
        # Rising sine sweep 300 -> 2400 Hz over 1.2 s (phase = integral of f).
        "riser": (
            ["-f", "lavfi", "-i",
             f"aevalsrc='0.55*sin(2*PI*(300*t+875*t*t))':d=1.2:s={sr}"],
            "[0:a]afade=t=in:d=0.9,afade=t=out:st=1.05:d=0.15[a]",
        ),
        # Low sine drop with fast decay + lowpassed noise thump.
        "impact": (
            ["-f", "lavfi", "-i",
             f"aevalsrc='0.9*sin(2*PI*(120*t-80*t*t))*exp(-6*t)':d=0.6:s={sr}",
             "-f", "lavfi", "-i", f"anoisesrc=d=0.25:c=brown:a=0.8:sample_rate={sr}"],
            "[1:a]lowpass=f=300,afade=t=out:st=0.05:d=0.2[n];"
            "[0:a][n]amix=inputs=2:duration=first:normalize=0[a]",
        ),
        # Short pitched blip, fast decay.
        "pop": (
            ["-f", "lavfi", "-i",
             f"aevalsrc='0.8*sin(2*PI*(600*t-1600*t*t))*exp(-30*t)':d=0.15:s={sr}"],
            "[0:a]afade=t=out:st=0.08:d=0.07[a]",
        ),
    }


def _peak_dbfs(path):
    r = run(["ffmpeg", "-i", str(path), "-af", "volumedetect", "-f", "null", "-"],
            "volumedetect")
    m = re.search(r"max_volume:\s*(-?[\d.]+) dB", r.stderr)
    if not m:
        raise RuntimeError(f"could not measure peak of {path}")
    return float(m.group(1))


def make_sfx(sfx_dir):
    """Synthesize the four starter cues into sfx_dir, peak-normalized."""
    sfx_dir = Path(sfx_dir)
    sfx_dir.mkdir(parents=True, exist_ok=True)
    made = {}
    with tempfile.TemporaryDirectory() as td:
        for name, (inputs, filt) in _sfx_sources().items():
            raw = Path(td) / f"{name}-raw.wav"
            run(["ffmpeg", "-y", "-v", "error", *inputs,
                 "-filter_complex", filt, "-map", "[a]",
                 "-ac", "2", "-ar", str(SAMPLE_RATE),
                 "-c:a", "pcm_s16le", str(raw)], f"synth {name}")
            gain = SFX_PEAK_DBFS - _peak_dbfs(raw)
            out = sfx_dir / f"{name}.wav"
            run(["ffmpeg", "-y", "-v", "error", "-i", str(raw),
                 "-af", f"volume={gain:.2f}dB",
                 "-ac", "2", "-ar", str(SAMPLE_RATE),
                 "-c:a", "pcm_s16le", str(out)], f"normalize {name}")
            info = probe(out)
            made[name] = {"path": str(out),
                          "duration_s": round(info["duration_s"], 3),
                          "peak_dbfs": round(_peak_dbfs(out), 2)}
            log(f"sfx {name}: {info['duration_s']:.2f}s peak {made[name]['peak_dbfs']} dBFS")
    return made


# --- cues --------------------------------------------------------------------

def load_cues(path):
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    cues = data.get("cues", []) if isinstance(data, dict) else data
    if not isinstance(cues, list):
        raise ValueError("cues JSON must be a list or {\"cues\": [...]}")
    out = []
    for i, c in enumerate(cues):
        if "time" not in c or "sfx" not in c:
            raise ValueError(f"cue {i} needs 'time' and 'sfx': {c!r}")
        t = float(c["time"])
        if t < 0:
            raise ValueError(f"cue {i} has negative time {t}")
        out.append({"time": t, "sfx": str(c["sfx"]),
                    "gain_db": float(c["gain_db"]) if c.get("gain_db") is not None else None})
    return sorted(out, key=lambda c: c["time"])


def resolve_cue_file(cue, sfx_dir):
    p = Path(cue["sfx"])
    if p.suffix.lower() in (".wav", ".mp3", ".flac", ".ogg") and p.exists():
        return p
    cand = Path(sfx_dir) / f"{cue['sfx']}.wav"
    if cand.exists():
        return cand
    avail = sorted(f.stem for f in Path(sfx_dir).glob("*.wav")) if Path(sfx_dir).exists() else []
    raise FileNotFoundError(
        f"SFX cue '{cue['sfx']}' not found in {sfx_dir} "
        f"(available: {', '.join(avail) or 'none — run make-sfx'})")


# --- loudness ----------------------------------------------------------------

def measure_loudnorm(wav, target_lufs, true_peak):
    """First loudnorm pass: measure integrated/TP/LRA/threshold/offset."""
    filt = f"loudnorm=I={target_lufs}:TP={true_peak}:LRA=11:print_format=json"
    r = run(["ffmpeg", "-i", str(wav), "-vn", "-af", filt, "-f", "null", "-"],
            "loudnorm measure")
    blocks = re.findall(r"\{[^{}]*\"input_i\"[^{}]*\}", r.stderr, re.S)
    if not blocks:
        raise RuntimeError("loudnorm measurement JSON not found in ffmpeg output")
    m = json.loads(blocks[-1])
    return {k: float(m[k]) for k in
            ("input_i", "input_tp", "input_lra", "input_thresh", "target_offset")}


def verify_output(path):
    """ffprobe + ebur128 integrated loudness and true peak."""
    info = probe(path)
    r = run(["ffmpeg", "-i", str(path), "-vn",
             "-af", "ebur128=peak=true", "-f", "null", "-"], "ebur128")
    i_vals = re.findall(r"^\s*I:\s*(-?[\d.]+) LUFS", r.stderr, re.M)
    p_vals = re.findall(r"^\s*Peak:\s*(-?[\d.]+) dBFS", r.stderr, re.M)
    if not i_vals or not p_vals:
        raise RuntimeError("ebur128 summary not found in ffmpeg output")
    info["measured_lufs"] = float(i_vals[-1])
    info["true_peak_dbtp"] = float(p_vals[-1])
    return info


# --- mix + finish ------------------------------------------------------------

def _stereo48(label_in):
    return f"{label_in}aresample={SAMPLE_RATE},aformat=channel_layouts=stereo"


def build_mix(video, voiceover, music, cues, sfx_dir, sfx_db, music_db,
              duration, tmpdir):
    """Render the pre-loudnorm mix to a temp WAV. Returns (wav, applied_cues)."""
    inputs, filters, mix_labels = [], [], []
    idx = 0

    def add_input(args):
        nonlocal idx
        inputs.extend(args)
        i = idx
        idx += 1
        return i

    voice_label = None
    if voiceover:
        i = add_input(["-i", str(voiceover)])
        filters.append(f"{_stereo48(f'[{i}:a]')},apad,atrim=0:{duration:.3f}[voice]")
        voice_label = "voice"
    elif not music:
        # Base = the video's own audio, or silence if it has none.
        if probe(video)["has_audio"]:
            i = add_input(["-i", str(video)])
            filters.append(f"{_stereo48(f'[{i}:a]')},apad,atrim=0:{duration:.3f}[base]")
        else:
            i = add_input(["-f", "lavfi", "-i",
                           f"anullsrc=r={SAMPLE_RATE}:cl=stereo"])
            filters.append(f"[{i}:a]atrim=0:{duration:.3f}[base]")
        voice_label = "base"

    music_label = None
    if music:
        i = add_input(["-stream_loop", "-1", "-i", str(music)])
        fade_out_st = max(0.0, duration - 1.0)
        filters.append(
            f"{_stereo48(f'[{i}:a]')},atrim=0:{duration:.3f},"
            f"volume={music_db:.2f}dB,afade=t=in:d=0.5,"
            f"afade=t=out:st={fade_out_st:.3f}:d=1.0[music]")
        music_label = "music"

    if voice_label and music_label:
        # Sidechain-duck music under the voice.
        filters.append(f"[{voice_label}]asplit=2[voice_main][voice_sc]")
        filters.append(
            f"[{music_label}][voice_sc]sidechaincompress="
            "threshold=0.03:ratio=8:attack=5:release=300:makeup=1[ducked]")
        mix_labels = ["voice_main", "ducked"]
    elif voice_label:
        mix_labels = [voice_label]
    else:
        mix_labels = [music_label]

    applied = []
    for n, cue in enumerate(cues):
        if cue["time"] >= duration:
            log(f"cue {cue['sfx']} at {cue['time']}s is past the "
                f"{duration:.2f}s video — skipped")
            continue
        f = resolve_cue_file(cue, sfx_dir)
        i = add_input(["-i", str(f)])
        gain = cue["gain_db"] if cue["gain_db"] is not None else sfx_db
        delay_ms = int(round(cue["time"] * 1000))
        filters.append(
            f"{_stereo48(f'[{i}:a]')},volume={gain:.2f}dB,"
            f"adelay={delay_ms}|{delay_ms}[sfx{n}]")
        mix_labels.append(f"sfx{n}")
        applied.append({"time": cue["time"], "sfx": cue["sfx"], "gain_db": gain})

    if len(mix_labels) == 1:
        filters.append(f"[{mix_labels[0]}]anull[mix]")
    else:
        labels = "".join(f"[{l}]" for l in mix_labels)
        filters.append(
            f"{labels}amix=inputs={len(mix_labels)}:duration=first:"
            "dropout_transition=0:normalize=0[mix]")

    mix_wav = Path(tmpdir) / "mix.wav"
    run(["ffmpeg", "-y", "-v", "error", *inputs,
         "-filter_complex", ";".join(filters), "-map", "[mix]",
         "-ac", "2", "-ar", str(SAMPLE_RATE), "-c:a", "pcm_s16le",
         str(mix_wav)], "mix render")
    return mix_wav, applied


def finish(video, out, voiceover=None, music=None, cues=None, sfx_dir=DEFAULT_SFX_DIR,
           sfx_db=DEFAULT_SFX_DB, music_db=DEFAULT_MUSIC_DB,
           target_lufs=-14.0, true_peak=-1.5, preset="medium"):
    video, out = Path(video), Path(out)
    for p, what in [(video, "video"), (voiceover, "voiceover"), (music, "music")]:
        if p and not Path(p).exists():
            raise FileNotFoundError(f"{what} not found: {p}")
    cues = cues or []
    info = probe(video)
    duration = info["duration_s"]
    if duration <= 0:
        raise RuntimeError(f"could not read duration of {video}")
    log(f"video {info['width']}x{info['height']} {duration:.2f}s -> "
        f"{TARGET_W}x{TARGET_H}, {target_lufs} LUFS, TP <= {true_peak}")

    with tempfile.TemporaryDirectory() as td:
        mix_wav, applied = build_mix(video, voiceover, music, cues, sfx_dir,
                                     sfx_db, music_db, duration, td)
        measured = measure_loudnorm(mix_wav, target_lufs, true_peak)
        log(f"mix measured {measured['input_i']:.1f} LUFS, "
            f"TP {measured['input_tp']:.1f} dBTP; applying two-pass loudnorm")

        tmp_out = Path(td) / "final.mp4"
        attempts = [
            # (tp ceiling, linear) — retry stricter/dynamic if verify misses,
            # e.g. AAC peak overshoot pushing true peak over the ceiling.
            (true_peak, True),
            (true_peak - 0.7, False),
        ]
        result = None
        for attempt, (tp, linear) in enumerate(attempts, 1):
            loud = (f"loudnorm=I={target_lufs}:TP={tp}:LRA=11:"
                    f"measured_I={measured['input_i']}:"
                    f"measured_TP={measured['input_tp']}:"
                    f"measured_LRA={measured['input_lra']}:"
                    f"measured_thresh={measured['input_thresh']}:"
                    f"offset={measured['target_offset']}:"
                    f"linear={'true' if linear else 'false'},"
                    f"aresample={SAMPLE_RATE}")
            vf = (f"scale={TARGET_W}:{TARGET_H}:force_original_aspect_ratio=decrease,"
                  f"pad={TARGET_W}:{TARGET_H}:(ow-iw)/2:(oh-ih)/2,setsar=1")
            run(["ffmpeg", "-y", "-v", "error",
                 "-i", str(video), "-i", str(mix_wav),
                 "-filter_complex", f"[0:v]{vf}[v];[1:a]{loud}[a]",
                 "-map", "[v]", "-map", "[a]",
                 "-c:v", "libx264", "-preset", preset, "-pix_fmt", "yuv420p",
                 "-c:a", "aac", "-b:a", "192k",
                 "-ar", str(SAMPLE_RATE), "-ac", "2",
                 "-t", f"{duration:.3f}", "-movflags", "+faststart",
                 str(tmp_out)], "final encode")
            result = verify_output(tmp_out)
            lufs_ok = abs(result["measured_lufs"] - target_lufs) <= 1.0
            tp_ok = result["true_peak_dbtp"] <= true_peak
            log(f"attempt {attempt}: {result['measured_lufs']:.1f} LUFS, "
                f"TP {result['true_peak_dbtp']:.1f} dBTP "
                f"({'ok' if lufs_ok and tp_ok else 'miss'})")
            if lufs_ok and tp_ok:
                break
        checks = {
            "dimensions_1080x1920": result["width"] == TARGET_W and result["height"] == TARGET_H,
            "sample_rate_48000": result["sample_rate"] == SAMPLE_RATE,
            "stereo": result["channels"] == 2,
            "duration_match": abs(result["duration_s"] - duration) <= 0.35,
            "lufs_within_1": abs(result["measured_lufs"] - target_lufs) <= 1.0,
            "true_peak_ok": result["true_peak_dbtp"] <= true_peak,
        }
        ok = all(checks.values())
        if ok:
            out.parent.mkdir(parents=True, exist_ok=True)
            tmp_out.replace(out)
        else:
            tmp_out.unlink(missing_ok=True)

    return {
        "output": str(out) if ok else None,
        "duration_s": round(result["duration_s"], 3),
        "width": result["width"], "height": result["height"],
        "fps": result["fps"],
        "audio_codec": result["audio_codec"],
        "sample_rate": result["sample_rate"], "channels": result["channels"],
        "target_lufs": target_lufs,
        "measured_lufs": result["measured_lufs"],
        "true_peak_dbtp": result["true_peak_dbtp"],
        "true_peak_ceiling": true_peak,
        "cues_applied": applied,
        "checks": checks,
        "ok": ok,
    }


def main(argv=None):
    ap = argparse.ArgumentParser(description="Audio & hook finishing mixer for vertical Shorts")
    sub = ap.add_subparsers(dest="cmd", required=True)

    f = sub.add_parser("finish", help="mix SFX/music/voice, loudnorm, verify")
    f.add_argument("--video", required=True)
    f.add_argument("--out", required=True)
    f.add_argument("--voiceover")
    f.add_argument("--music")
    f.add_argument("--cues", help="JSON list of {time, sfx, gain_db?}")
    f.add_argument("--sfx-dir", default=str(DEFAULT_SFX_DIR))
    f.add_argument("--sfx-db", type=float, default=DEFAULT_SFX_DB,
                   help="default cue level rel. voice (spec -16..-20)")
    f.add_argument("--music-db", type=float, default=DEFAULT_MUSIC_DB)
    f.add_argument("--target-lufs", type=float, default=-14.0)
    f.add_argument("--true-peak", type=float, default=-1.5)
    f.add_argument("--preset", default="medium", help="x264 preset")
    f.add_argument("--report", help="also write the JSON report here")

    m = sub.add_parser("make-sfx", help="synthesize starter whoosh/riser/impact/pop WAVs")
    m.add_argument("--sfx-dir", default=str(DEFAULT_SFX_DIR))

    v = sub.add_parser("verify", help="ffprobe + ebur128 loudness of a finished file")
    v.add_argument("file")

    args = ap.parse_args(argv)
    try:
        if args.cmd == "make-sfx":
            report = {"sfx_dir": args.sfx_dir, "cues": make_sfx(args.sfx_dir), "ok": True}
        elif args.cmd == "verify":
            report = verify_output(args.file)
            report["ok"] = True
        else:
            cues = load_cues(args.cues) if args.cues else []
            report = finish(args.video, args.out, voiceover=args.voiceover,
                            music=args.music, cues=cues, sfx_dir=args.sfx_dir,
                            sfx_db=args.sfx_db, music_db=args.music_db,
                            target_lufs=args.target_lufs, true_peak=args.true_peak,
                            preset=args.preset)
            if args.report:
                Path(args.report).write_text(json.dumps(report, indent=2),
                                             encoding="utf-8")
    except (RuntimeError, FileNotFoundError, ValueError) as e:
        print(json.dumps({"ok": False, "error": str(e)}, indent=2))
        return 1
    print(json.dumps(report, indent=2))
    return 0 if report.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
