#!/usr/bin/env python3
"""Visual pacing & motion-beat detector for vertical Shorts.

Measures real visual pacing on continuous-motion videos (3D/explainer,
animated explainers, slow zooms) where ffmpeg scene-cut detection finds
too few cuts. Samples frames, computes frame-to-frame SSIM / histogram /
pixel-diff deltas plus dense optical-flow magnitude, and detects visual
beats: distinct motion/composition shifts, separate from hard cuts.

Usage:
    python3 visual_pacing.py analyze <video.mp4> [--sample-fps 1.0]
                                     [--out report.json] [--no-flow]

JSON report goes to stdout (or --out file); logs go to stderr.
$0 local: OpenCV + NumPy only, no GPU, no paid APIs. SSIM is a small
NumPy/OpenCV implementation (no skimage dependency).
"""
import argparse
import json
import sys

import cv2
import numpy as np

# --- Tunable thresholds (documented in README) ---------------------------
ANALYSIS_WIDTH = 270          # frames are downscaled to this width first
HARD_CUT_CHANGE = 0.55        # combined change at/above this = hard cut
HARD_CUT_SSIM_DROP = 0.75     # ...or SSIM drop this big with hist shift
HARD_CUT_HIST = 0.60
BEAT_FLOOR = 0.08             # min change for a peak to count as a beat
BEAT_BUDGET = 0.60            # accumulated change that forces a beat
BEAT_MIN_SEPARATION_S = 0.8   # beats closer than this merge (stronger wins)
FIRST_CHANGE_FLOOR = 0.05     # change that counts as "first visual change"
HOOK_TARGET_S = 2.5           # first change should land by here
STATIC_EPS = 0.02             # change below this = visually static
STATIC_MIN_S = 4.0            # static span at/above this is reported


def log(msg):
    print(f"[visual_pacing] {msg}", file=sys.stderr, flush=True)


# --- Frame metrics (pure functions, unit-tested) -------------------------

def ssim_gray(a, b):
    """Lightweight SSIM between two same-shape grayscale frames.

    Gaussian-windowed (11x11, sigma 1.5), standard constants for 8-bit
    range. Returns mean SSIM in [-1, 1]; identical frames give 1.0.
    """
    a = a.astype(np.float64)
    b = b.astype(np.float64)
    c1 = (0.01 * 255) ** 2
    c2 = (0.03 * 255) ** 2
    mu_a = cv2.GaussianBlur(a, (11, 11), 1.5)
    mu_b = cv2.GaussianBlur(b, (11, 11), 1.5)
    mu_a2, mu_b2, mu_ab = mu_a * mu_a, mu_b * mu_b, mu_a * mu_b
    sig_a2 = cv2.GaussianBlur(a * a, (11, 11), 1.5) - mu_a2
    sig_b2 = cv2.GaussianBlur(b * b, (11, 11), 1.5) - mu_b2
    sig_ab = cv2.GaussianBlur(a * b, (11, 11), 1.5) - mu_ab
    num = (2 * mu_ab + c1) * (2 * sig_ab + c2)
    den = (mu_a2 + mu_b2 + c1) * (sig_a2 + sig_b2 + c2)
    return float(np.mean(num / den))


def hist_delta(a, b, bins=64):
    """Histogram-intersection distance in [0, 1]; 0 = identical tonal mix."""
    ha = np.histogram(a, bins=bins, range=(0, 255))[0].astype(np.float64)
    hb = np.histogram(b, bins=bins, range=(0, 255))[0].astype(np.float64)
    ha /= max(ha.sum(), 1)
    hb /= max(hb.sum(), 1)
    return float(1.0 - np.minimum(ha, hb).sum())


def pixel_delta(a, b):
    """Mean absolute pixel difference, normalized to [0, 1]."""
    return float(np.mean(np.abs(a.astype(np.float64) - b.astype(np.float64))) / 255.0)


def flow_magnitude(prev, cur):
    """Mean dense optical-flow magnitude (px/sample) via Farneback."""
    flow = cv2.calcOpticalFlowFarneback(
        prev, cur, None, 0.5, 3, 15, 3, 5, 1.2, 0)
    mag = np.sqrt(flow[..., 0] ** 2 + flow[..., 1] ** 2)
    return float(np.mean(mag))


def combined_change(ssim, hist, pixel, flow_px):
    """Fuse the four deltas into one change score in [0, 1].

    Weights: SSIM drop dominates (composition), histogram catches palette
    swaps SSIM misses, pixel diff is scaled up (typical motion is small),
    flow is capped at 10 px/sample at analysis width.
    """
    ssim_drop = min(max(1.0 - ssim, 0.0), 1.0)
    return float(
        0.40 * ssim_drop
        + 0.25 * hist
        + 0.20 * min(pixel * 3.0, 1.0)
        + 0.15 * min(flow_px / 10.0, 1.0)
    )


def frame_delta(prev, cur, use_flow=True):
    s = ssim_gray(prev, cur)
    h = hist_delta(prev, cur)
    p = pixel_delta(prev, cur)
    f = flow_magnitude(prev, cur) if use_flow else 0.0
    return {
        "ssim": s,
        "hist_delta": h,
        "pixel_delta": p,
        "flow_px": f,
        "change": combined_change(s, h, p, f),
    }


def is_hard_cut(delta):
    return (
        delta["change"] >= HARD_CUT_CHANGE
        or ((1.0 - delta["ssim"]) >= HARD_CUT_SSIM_DROP
            and delta["hist_delta"] >= HARD_CUT_HIST)
    )


# --- Series analysis (pure functions on sampled deltas) ------------------
# A "sample" is {"t": seconds, "change": float, ...}: the change measured
# over the interval ending at t.

def detect_beats(samples, hard_cut_times, dt=1.0):
    """Visual beats distinct from hard cuts.

    Two detectors, merged:
    - peaks: local maxima above an adaptive floor (distinct shifts);
    - cumulative budget: sustained motion accumulates change until the
      composition has turned over enough to count as a beat, even with
      no single dramatic frame (the continuous-motion case).
    """
    if not samples:
        return []
    changes = np.array([s["change"] for s in samples])
    cut_set = set(hard_cut_times)
    # Adaptive floor from non-cut samples only: a huge cut must not raise
    # the bar so high that real beats next to it disappear.
    non_cut = np.array([s["change"] for s in samples if s["t"] not in cut_set])
    floor = BEAT_FLOOR
    if len(non_cut):
        floor = max(BEAT_FLOOR,
                    float(non_cut.mean() + 0.75 * non_cut.std()))
    beats = []

    for i, s in enumerate(samples):
        if s["t"] in cut_set or s["change"] < floor:
            continue
        if i == 0 or i == len(samples) - 1:
            continue  # boundary samples: onset/offset, not peaks
        left, right = changes[i - 1], changes[i + 1]
        # A plateau (constant motion) is not a peak; the sustained
        # detector below owns that case.
        if (s["change"] >= left and s["change"] >= right
                and (s["change"] > left or s["change"] > right)):
            beats.append({"t": s["t"], "intensity": round(s["change"], 3),
                          "kind": "peak"})

    acc = 0.0
    for s in samples:
        if s["t"] in cut_set:
            acc = 0.0
            continue
        # Scale by interval so beat rate does not double when the
        # sampling rate doubles (change is per-interval, budget is
        # per-second of turnover).
        acc += s["change"] * dt
        if acc >= BEAT_BUDGET:
            beats.append({"t": s["t"], "intensity": round(min(acc, 1.0), 3),
                          "kind": "sustained"})
            acc = 0.0

    beats.sort(key=lambda b: b["t"])
    merged = []
    for b in beats:
        if merged and b["t"] - merged[-1]["t"] < BEAT_MIN_SEPARATION_S:
            if b["intensity"] > merged[-1]["intensity"]:
                merged[-1] = b
        else:
            merged.append(b)
    return merged


def dedupe_cuts(cut_times, min_gap_s=0.75):
    """A transition spanning two samples fires twice; keep the first."""
    kept = []
    for t in sorted(cut_times):
        if not kept or t - kept[-1] >= min_gap_s:
            kept.append(t)
    return kept


def first_visual_change(samples):
    for s in samples:
        if s["change"] >= FIRST_CHANGE_FLOOR:
            return s["t"]
    return None


def static_stretches(samples, dt):
    """Spans >= STATIC_MIN_S where every sample change < STATIC_EPS.

    A run of static samples ending at t_last and starting at t_first
    covers [t_first - dt, t_last] (each change spans one interval).
    """
    stretches = []
    run_start = None
    prev_t = None
    for s in samples:
        if s["change"] < STATIC_EPS:
            if run_start is None:
                run_start = s["t"] - dt
            prev_t = s["t"]
        else:
            if run_start is not None and prev_t - run_start >= STATIC_MIN_S:
                stretches.append({"start_s": round(run_start, 3),
                                  "end_s": round(prev_t, 3),
                                  "duration_s": round(prev_t - run_start, 3)})
            run_start = None
    if run_start is not None and prev_t - run_start >= STATIC_MIN_S:
        stretches.append({"start_s": round(run_start, 3),
                          "end_s": round(prev_t, 3),
                          "duration_s": round(prev_t - run_start, 3)})
    return stretches


def motion_profile(mean_change):
    # Bands calibrated provisionally on synthetic clips + 2 real reels
    # (slide reel 0.054 = gentle; AI-motion clip 0.31 = dynamic; AI
    # texture shimmer inflates change vs clean 3D renders).
    if mean_change < STATIC_EPS:
        return "static"
    if mean_change < 0.15:
        return "gentle"
    if mean_change < 0.35:
        return "dynamic"
    return "fast"


# --- Video sampling -------------------------------------------------------

def sample_frames(path, sample_fps):
    """Yield (t_seconds, gray_frame) at ~sample_fps, width ANALYSIS_WIDTH."""
    cap = cv2.VideoCapture(path)
    if not cap.isOpened():
        raise SystemExit(f"cannot open video: {path}")
    fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
    total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    duration = total / fps if total > 0 else 0.0
    step = max(1, int(round(fps / sample_fps)))
    frames = []
    idx = 0
    while True:
        ok, frame = cap.read()
        if not ok:
            break
        if idx % step == 0:
            h, w = frame.shape[:2]
            scale = ANALYSIS_WIDTH / w
            small = cv2.resize(frame, (ANALYSIS_WIDTH, max(2, int(h * scale))))
            gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
            frames.append((idx / fps, gray))
        idx += 1
    cap.release()
    if duration <= 0 and frames:
        duration = frames[-1][0]
    return frames, duration, fps


def analyze(path, sample_fps=1.0, use_flow=True):
    frames, duration, src_fps = sample_frames(path, sample_fps)
    if len(frames) < 2:
        raise SystemExit(f"not enough frames to analyze: {path}")
    dt = 1.0 / sample_fps
    samples = []
    for (t_prev, prev), (t, cur) in zip(frames, frames[1:]):
        d = frame_delta(prev, cur, use_flow=use_flow)
        d["t"] = round(t, 3)
        samples.append(d)

    hard_cuts = dedupe_cuts([s["t"] for s in samples if is_hard_cut(s)])
    beats = detect_beats(samples, hard_cuts, dt=dt)
    first = first_visual_change(samples)
    mean_change = float(np.mean([s["change"] for s in samples]))
    mean_flow = float(np.mean([s["flow_px"] for s in samples]))
    events = len(beats) + len(hard_cuts)

    return {
        "video": path,
        "duration_s": round(duration, 3),
        "source_fps": round(src_fps, 3),
        "sample_fps": sample_fps,
        "samples": len(samples),
        "hard_cuts": hard_cuts,
        "visual_beats": beats,
        "first_visual_change_s": first,
        "hook_ok": (first is not None and first <= HOOK_TARGET_S),
        "hook_target_s": HOOK_TARGET_S,
        # Pacing events = beats + hard cuts (a cut is also a beat).
        "avg_seconds_per_beat": (round(duration / events, 3) if events else None),
        "motion_profile": motion_profile(mean_change),
        "static_stretches": static_stretches(samples, dt),
        "mean_change": round(mean_change, 4),
        "mean_flow_px": round(mean_flow, 3),
        "thresholds": {
            "hard_cut_change": HARD_CUT_CHANGE,
            "beat_floor": BEAT_FLOOR,
            "beat_budget": BEAT_BUDGET,
            "static_eps": STATIC_EPS,
            "static_min_s": STATIC_MIN_S,
        },
    }


def main(argv=None):
    ap = argparse.ArgumentParser(prog="visual_pacing.py", description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("analyze", help="analyze one video")
    a.add_argument("video")
    a.add_argument("--sample-fps", type=float, default=1.0)
    a.add_argument("--out", help="write JSON report here instead of stdout")
    a.add_argument("--no-flow", action="store_true",
                   help="skip optical flow (faster; change score loses flow term)")
    args = ap.parse_args(argv)

    if args.sample_fps <= 0:
        ap.error("--sample-fps must be positive")
    log(f"analyzing {args.video} at {args.sample_fps} fps sampling")
    report = analyze(args.video, sample_fps=args.sample_fps,
                     use_flow=not args.no_flow)
    text = json.dumps(report, indent=2)
    if args.out:
        with open(args.out, "w") as fh:
            fh.write(text + "\n")
        log(f"report written to {args.out}")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
