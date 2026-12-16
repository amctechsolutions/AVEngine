#!/usr/bin/env python3
"""
Pure-math/geometry helpers shared by the face-lock v3 tools.

No InsightFace, no OpenCV model code — numpy only — so every function
here is unit-testable on a bare python3 + numpy install
(tests/test_face_geom.py). The CLI tools (expression_gate.py,
smart_crop.py, duo_swap.py, v2_face_swap.py) import from here and keep
all model loading in their own lazy paths.

Contents:
  - EAR / MAR from 68-point landmarks (dlib layout, as produced by
    InsightFace buffalo_l's landmark_3d_68)
  - yaw estimate from the 5 detection landmarks (same asymmetry proxy
    as preflight.py, mapped to approximate degrees)
  - expression anomaly detection + verdict over a sampled time series
  - ONNX Runtime provider auto-selection (pure decision logic)
  - face-aware 9:16 smart-crop geometry (Shorts safe zone)
  - feathered alpha mask + Reinhard-style color transfer for the
    swap-boundary blend
"""
import math

import numpy as np

# ---------------------------------------------------------------- EAR / MAR

def _dist(a, b):
    return float(np.linalg.norm(np.asarray(a, dtype=np.float64)
                                - np.asarray(b, dtype=np.float64)))


def eye_aspect_ratio(eye_pts):
    """EAR for one eye, 6 points in dlib order (corners at index 0 and 3).

    Open eye ~0.25-0.35, closed < ~0.15. Returns None on degenerate input.
    """
    p = np.asarray(eye_pts, dtype=np.float64)[:, :2]
    if p.shape != (6, 2):
        return None
    horiz = _dist(p[0], p[3])
    if horiz < 1e-6:
        return None
    return (_dist(p[1], p[5]) + _dist(p[2], p[4])) / (2.0 * horiz)


def mouth_aspect_ratio(inner_mouth_pts):
    """MAR for the inner mouth, 8 points (dlib 60-67).

    Closed mouth ~0.05-0.2, open smile ~0.3-0.5, wide grin/laugh > ~0.6.
    Returns None on degenerate input.
    """
    p = np.asarray(inner_mouth_pts, dtype=np.float64)[:, :2]
    if p.shape != (8, 2):
        return None
    horiz = _dist(p[0], p[4])
    if horiz < 1e-6:
        return None
    return (_dist(p[2], p[6]) + _dist(p[3], p[5])) / (2.0 * horiz)


def ear_mar_from_68(lm68):
    """(ear_mean, ear_min, mar) from a 68-point landmark array, or Nones."""
    if lm68 is None:
        return None, None, None
    lm = np.asarray(lm68, dtype=np.float64)
    if lm.shape[0] < 68:
        return None, None, None
    ear_r = eye_aspect_ratio(lm[36:42])   # subject's right eye
    ear_l = eye_aspect_ratio(lm[42:48])   # subject's left eye
    mar = mouth_aspect_ratio(lm[60:68])
    ears = [e for e in (ear_r, ear_l) if e is not None]
    ear_mean = float(np.mean(ears)) if ears else None
    ear_min = float(np.min(ears)) if ears else None
    return ear_mean, ear_min, mar


# --------------------------------------------------------------------- yaw

def yaw_asymmetry(kps):
    """Frontal proxy: (d_right - d_left) / (d_right + d_left) over
    eye-to-nose distances IN FACE-LOCAL COORDINATES. 0 = frontal.

    Landmarks are first de-rotated by the eye-line roll angle so head
    tilt (roll) is not misread as horizontal turn (yaw).
    """
    if kps is None:
        return None
    k = np.asarray(kps, dtype=np.float64)
    if k.shape[0] < 3:
        return None
    left_eye, right_eye, nose = k[0], k[1], k[2]
    eye_vec = right_eye - left_eye
    inter_eye = float(np.linalg.norm(eye_vec))
    if inter_eye < 1e-6:
        return None
    # rotate nose offset into the eye-line frame: x along the eyes,
    # y perpendicular (down the face)
    ux, uy = eye_vec / inter_eye
    rel = nose - (left_eye + right_eye) / 2.0
    nose_x = float(rel[0] * ux + rel[1] * uy)   # signed offset from center
    d_left = abs(nose_x + inter_eye / 2.0)
    d_right = abs(inter_eye / 2.0 - nose_x)
    if d_left + d_right < 1e-6:
        return None
    return (d_right - d_left) / (d_right + d_left)


def yaw_degrees(kps):
    """Approximate head yaw in degrees from the 5 landmarks.

    Calibration: asymmetry 0.25 (preflight WARN edge) ~ 23 deg,
    0.45 (FAIL edge) ~ 43 deg, via asin(asym) * 1.6. It is an estimate
    for drift measurement, not a pose solver — it saturates as the far
    eye disappears, which is exactly when the swap stops being reliable.
    Sign: positive = nose shifted toward the image-left eye.
    """
    asym = yaw_asymmetry(kps)
    if asym is None:
        return None
    return math.degrees(math.asin(max(-1.0, min(1.0, asym)))) * 1.6


# ------------------------------------------------------- expression series

# Default thresholds (typical open-eye EAR ~0.26-0.31, closed MAR ~0.07, smiling ~0.28).
BLINK_EAR = 0.16          # below this the eyes count as closed
GRIN_MAR_ABS = 0.55       # absolute wide-grin floor
GRIN_MAR_DELTA = 0.35     # ...or this far above the source portrait's MAR
TURN_YAW_DEG = 40.0       # absolute yaw that counts as turned away (~0.42 asymmetry)
TURN_DRIFT_DEG = 40.0     # yaw drift from the source portrait
SUSTAINED_S = 1.0         # anomaly span longer than this is "sustained"


def sample_times(duration_s, interval_s=0.25):
    """Sample timestamps across a clip's ACTUAL duration.

    Handles clips shorter than the old fixed 9 s grid cleanly: a 5 s
    clip samples 0..4.75 s, a 0.4 s clip samples [0, 0.2]. Always at
    least one sample (t=0) for any positive duration.
    """
    if duration_s is None or duration_s <= 0:
        return []
    if duration_s < interval_s:
        return [0.0, round(duration_s / 2.0, 3)]
    n = int(math.floor((duration_s - 1e-6) / interval_s)) + 1
    return [round(i * interval_s, 3) for i in range(n)]


def _spans(times, flags):
    """Group consecutive True flags into (start_t, end_t, count) spans."""
    spans, start = [], None
    for i, f in enumerate(flags):
        if f and start is None:
            start = i
        if start is not None and (not f or i == len(flags) - 1):
            end = i if f and i == len(flags) - 1 else i - 1
            spans.append((times[start], times[end], end - start + 1))
            start = None
    return spans


def analyze_expression_series(times, ears, mars, yaws,
                              source_ear=None, source_mar=None,
                              source_yaw=None):
    """Anomalies + verdict for one face's sampled metric series.

    ears/mars/yaws align with times; None = face not detected (or metric
    unavailable) at that sample. Pure function — the CLI feeds it real
    measurements, the tests feed it synthetic series.

    Verdict rules:
      FAIL  face missing in > 20% of samples, or a sustained (> 1 s)
            eyes-closed span, or eyes closed > 40% of samples
      WARN  any blink, wide-grin, or turn anomaly (brief or sustained)
      PASS  none of the above
    A brief blink is normal in a living face but still WARNs: the swap
    preserves expression, so the reviewer should know it is there.
    Turn alone never FAILs: pose is already judged by the identity
    gate; a severe turn that breaks detection shows up here as missing
    samples and FAILs on missing-face ratio.
    """
    n = len(times)
    if n == 0:
        return {"verdict": "FAIL", "reason": "no samples", "anomalies": [],
                "samples": 0, "missing": 0}
    missing = sum(1 for e, m, y in zip(ears, mars, yaws)
                  if e is None and m is None and y is None)
    grin_floor = GRIN_MAR_ABS
    if source_mar is not None:
        grin_floor = max(GRIN_MAR_ABS, source_mar + GRIN_MAR_DELTA)

    closed = [e is not None and e < BLINK_EAR for e in ears]
    grin = [m is not None and m > grin_floor for m in mars]
    turned = []
    for y in yaws:
        if y is None:
            turned.append(False)
        elif abs(y) > TURN_YAW_DEG:
            turned.append(True)
        elif source_yaw is not None and abs(y - source_yaw) > TURN_DRIFT_DEG:
            turned.append(True)
        else:
            turned.append(False)

    interval = (times[1] - times[0]) if n > 1 else 0.25
    anomalies = []
    for kind, flags in (("eyes_closed", closed), ("wide_grin", grin),
                        ("turn", turned)):
        for t0, t1, count in _spans(times, flags):
            span_s = (t1 - t0) + interval
            entry = {"kind": kind, "t_start": t0, "t_end": t1,
                     "samples": count, "span_s": round(span_s, 2),
                     "sustained": span_s > SUSTAINED_S}
            if kind == "eyes_closed" and not entry["sustained"]:
                entry["kind"] = "blink"
            anomalies.append(entry)
    anomalies.sort(key=lambda a: a["t_start"])

    closed_frac = sum(closed) / n
    reasons = []
    if missing / n > 0.20:
        reasons.append(f"face missing in {missing}/{n} samples")
    if any(a["sustained"] and a["kind"] == "eyes_closed" for a in anomalies):
        reasons.append("sustained eyes-closed span")
    if closed_frac > 0.40:
        reasons.append(f"eyes closed {closed_frac:.0%} of samples")
    if reasons:
        verdict = "FAIL"
    elif anomalies:
        verdict = "WARN"
        if any(a["sustained"] and a["kind"] == "turn" for a in anomalies):
            reasons.append("sustained turn — pose angled, "
                           "identity proof decides")
        else:
            reasons.append("brief expression anomalies present")
    else:
        verdict = "PASS"
        reasons.append("expression stable across samples")

    def stats(vals):
        v = [x for x in vals if x is not None]
        if not v:
            return {"mean": None, "min": None, "max": None}
        return {"mean": round(float(np.mean(v)), 3),
                "min": round(float(np.min(v)), 3),
                "max": round(float(np.max(v)), 3)}

    return {
        "verdict": verdict,
        "reason": "; ".join(reasons),
        "samples": n,
        "missing": missing,
        "ear": stats(ears),
        "mar": stats(mars),
        "yaw_deg": stats(yaws),
        "yaw_drift_deg": (round(max(abs(y - source_yaw) for y in yaws
                                    if y is not None), 1)
                          if source_yaw is not None
                          and any(y is not None for y in yaws) else None),
        "grin_mar_floor": round(grin_floor, 3),
        "anomalies": anomalies,
    }


# ------------------------------------------------------- provider selection

PROVIDER_PREFERENCE = ("CUDAExecutionProvider", "CoreMLExecutionProvider",
                       "CPUExecutionProvider")


def choose_providers(available, override=None):
    """ONNX Runtime provider list: CUDA -> CoreML -> CPU auto-selection.

    Pure decision logic (the caller passes ort.get_available_providers()).
    An explicit override wins and keeps CPU as per-node fallback unless
    the override already is CPU. Unknown override names pass through —
    ONNX Runtime errors loudly on a provider it does not have, which is
    the right failure for a typo'd --provider.
    """
    available = list(available or [])
    if override:
        if override == "CPUExecutionProvider":
            return ["CPUExecutionProvider"]
        return [override, "CPUExecutionProvider"]
    for p in PROVIDER_PREFERENCE:
        if p in available:
            if p == "CPUExecutionProvider":
                return ["CPUExecutionProvider"]
            return [p, "CPUExecutionProvider"]
    return ["CPUExecutionProvider"]


# ------------------------------------------------------------- smart crop

TARGET_ASPECT = 9.0 / 16.0     # width / height
SAFE_TOP = 0.15                # face band in output frame (fraction of height)
SAFE_BOTTOM = 0.65
IDEAL_CENTER_Y = 0.40          # face center target within the safe band
FOREHEAD_MARGIN = 0.05         # min space above face bbox, fraction of crop h


def _crop_feasible(ch, img_h, fy0, fy1, fcy):
    """Feasible crop_top interval for crop height ch, or None."""
    lo = max(0.0, fy1 - SAFE_BOTTOM * ch, fcy - SAFE_BOTTOM * ch)
    hi = min(img_h - ch, fy0 - FOREHEAD_MARGIN * ch, fcy - SAFE_TOP * ch)
    if lo > hi:
        return None
    return lo, hi


def smart_crop_box(img_w, img_h, faces):
    """Largest 9:16 crop keeping face(s) in the Shorts safe zone.

    faces: list of (x0, y0, x1, y1) bboxes in source pixels (may be
    empty -> largest centered crop). Returns (box, info) where box is
    (x0, y0, x1, y1) floats in source pixels and info reports the face
    placement inside the crop (fractions of crop height) and whether
    the safe-zone constraints are fully satisfied.

    Strategy: prefer the largest crop (most context) that admits a
    placement with the face union inside y in [15%, 65%], forehead
    margin >= 5%, face center as close to 40% as feasible. If the
    largest crop cannot (face hard against the top/bottom edge), zoom
    in (binary search the largest feasible crop height). If even the
    tightest sensible crop cannot satisfy the band (face fills the
    frame), place best-effort and report safe_zone_ok=False.
    """
    img_w, img_h = float(img_w), float(img_h)
    ch_max = min(img_h, img_w / TARGET_ASPECT)
    if not faces:
        cw = ch_max * TARGET_ASPECT
        x0 = (img_w - cw) / 2.0
        y0 = (img_h - ch_max) / 2.0
        return (x0, y0, x0 + cw, y0 + ch_max), {
            "faces": 0, "safe_zone_ok": None,
            "note": "no faces; largest centered 9:16 crop"}

    fx0 = min(f[0] for f in faces); fy0 = min(f[1] for f in faces)
    fx1 = max(f[2] for f in faces); fy1 = max(f[3] for f in faces)
    fcx, fcy = (fx0 + fx1) / 2.0, (fy0 + fy1) / 2.0
    fw, fh = fx1 - fx0, fy1 - fy0

    # Tightest sensible crop: face union height <= 60% of crop height,
    # width <= 90% of crop width.
    ch_min = max(fh / 0.60, fw / (0.90 * TARGET_ASPECT), 1.0)
    ch_min = min(ch_min, ch_max)

    feas = _crop_feasible(ch_max, img_h, fy0, fy1, fcy)
    if feas is not None:
        ch = ch_max
    else:
        lo_ch, hi_ch = ch_min, ch_max
        if _crop_feasible(ch_min, img_h, fy0, fy1, fcy) is None:
            ch = ch_min
            feas = None
        else:
            for _ in range(40):  # largest feasible ch
                mid = (lo_ch + hi_ch) / 2.0
                if _crop_feasible(mid, img_h, fy0, fy1, fcy) is not None:
                    lo_ch = mid
                else:
                    hi_ch = mid
            ch = lo_ch
            feas = _crop_feasible(ch, img_h, fy0, fy1, fcy)

    cw = ch * TARGET_ASPECT
    if feas is not None:
        ideal_top = fcy - IDEAL_CENTER_Y * ch
        y0 = min(max(ideal_top, feas[0]), feas[1])
        safe_ok = True
    else:
        # Best effort: center the face at the ideal height, clamped.
        y0 = min(max(fcy - IDEAL_CENTER_Y * ch, 0.0), max(img_h - ch, 0.0))
        safe_ok = False

    # Horizontal: keep the face union inside with margin when possible,
    # else center on the face union; always clamp into the image.
    margin_x = 0.04 * cw
    hx_lo = max(0.0, fx1 - cw + margin_x)
    hx_hi = min(img_w - cw, fx0 - margin_x)
    ideal_x = fcx - cw / 2.0
    if hx_lo <= hx_hi:
        x0 = min(max(ideal_x, hx_lo), hx_hi)
    else:
        x0 = min(max(ideal_x, 0.0), max(img_w - cw, 0.0))
        # Face union wider than the crop (wide duo shot): faces will be
        # clipped sideways no matter what — say so, don't claim safe.
        if fx0 < x0 or fx1 > x0 + cw:
            safe_ok = False

    info = {
        "faces": len(faces),
        "safe_zone_ok": safe_ok,
        "face_center_y_frac": round((fcy - y0) / ch, 3),
        "face_top_y_frac": round((fy0 - y0) / ch, 3),
        "face_bottom_y_frac": round((fy1 - y0) / ch, 3),
        "face_center_x_frac": round((fcx - x0) / cw, 3),
        "zoomed": ch < ch_max - 0.5,
    }
    return (x0, y0, x0 + cw, y0 + ch), info


# ------------------------------------------------- feather + color match

def feather_alpha(shape, bbox, feather_px):
    """Elliptical feathered alpha (float32 0..1) for a face bbox.

    1.0 inside the ellipse inscribed in bbox, falling to 0 over
    feather_px outside it. bbox = (x0, y0, x1, y1) in frame pixels;
    shape = (h, w). Pure numpy distance field — no OpenCV needed.
    """
    h, w = shape[:2]
    x0, y0, x1, y1 = [float(v) for v in bbox]
    cx, cy = (x0 + x1) / 2.0, (y0 + y1) / 2.0
    rx, ry = max((x1 - x0) / 2.0, 1.0), max((y1 - y0) / 2.0, 1.0)
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    # normalized elliptical radius: 1.0 on the bbox ellipse
    r = np.sqrt(((xx - cx) / rx) ** 2 + ((yy - cy) / ry) ** 2)
    # feather width in normalized units (approx, using mean radius)
    feather_norm = max(feather_px, 1.0) / ((rx + ry) / 2.0)
    alpha = np.clip((1.0 + feather_norm - r) / feather_norm, 0.0, 1.0)
    # smoothstep for a seamless edge
    return (alpha * alpha * (3.0 - 2.0 * alpha)).astype(np.float32)


def color_transfer(img, src_mean, src_std, tgt_mean, tgt_std, strength=0.5):
    """Reinhard mean/std transfer per channel, partially applied.

    img: float array HxWx3. strength 0 = identity, 1 = full transfer
    of img's statistics (src_*) onto the target's (tgt_*). Returns a
    new float array; caller clips/casts.
    """
    if strength <= 0:
        return img.astype(np.float32).copy()
    src_std = np.maximum(np.asarray(src_std, dtype=np.float32), 1e-3)
    tgt_std = np.maximum(np.asarray(tgt_std, dtype=np.float32), 1e-3)
    full = ((img.astype(np.float32) - np.asarray(src_mean, dtype=np.float32))
            * (tgt_std / src_std)
            + np.asarray(tgt_mean, dtype=np.float32))
    return img.astype(np.float32) * (1.0 - strength) + full * strength

def blend_swap_boundary(before, after, bbox, strength=0.5):
    """Feathered color-match blend around a swapped face.

    inswapper's paste_back can leave a skin-tone step at the face
    boundary. This re-composites the swapped region through an
    elliptical feathered alpha (face_geom.feather_alpha) after a
    partial Reinhard mean/std transfer: the swapped face core's color
    statistics are pulled toward the original frame's boundary ring,
    so the seam matches the surrounding skin/lighting. Outside the
    feather the ORIGINAL frame is kept, which also undoes any
    paste_back spill. strength 0.5 = halfway transfer; the identity
    embedding is measured after blending in proof, so any degradation
    shows up in the gate numbers.

    Blending can slightly reduce embedding similarity margin, so it is
    OPT-IN (--blend), default off, recommended 0.25 when a visible seam
    matters more than gate margin.
    """
    h, w = before.shape[:2]
    x0, y0, x1, y1 = [float(v) for v in bbox]
    fw, fh = x1 - x0, y1 - y0
    # mask ellipse slightly larger than the bbox, more room at forehead
    exp = (x0 - 0.08 * fw, y0 - 0.12 * fh, x1 + 0.08 * fw, y1 + 0.05 * fh)
    feather = max(8.0, 0.12 * fw)
    # work on an ROI around the mask for speed
    rx0 = max(int(exp[0] - feather - 2), 0)
    ry0 = max(int(exp[1] - feather - 2), 0)
    rx1 = min(int(exp[2] + feather + 2), w)
    ry1 = min(int(exp[3] + feather + 2), h)
    if rx1 - rx0 < 8 or ry1 - ry0 < 8:
        return after
    alpha = feather_alpha((ry1 - ry0, rx1 - rx0),
                          (exp[0] - rx0, exp[1] - ry0,
                           exp[2] - rx0, exp[3] - ry0), feather)
    before_roi = before[ry0:ry1, rx0:rx1].astype(np.float32)
    after_roi = after[ry0:ry1, rx0:rx1].astype(np.float32)
    core = alpha > 0.95          # swapped face interior
    ring = (alpha > 0.02) & (alpha < 0.5)   # boundary band, original frame
    adjusted = after_roi
    if core.sum() > 50 and ring.sum() > 50 and strength > 0:
        adjusted = color_transfer(
            after_roi,
            after_roi[core].mean(axis=0), after_roi[core].std(axis=0),
            before_roi[ring].mean(axis=0), before_roi[ring].std(axis=0),
            strength=strength)
    a3 = alpha[:, :, None]
    blended = before_roi * (1.0 - a3) + adjusted * a3
    out = after.copy()
    out[ry0:ry1, rx0:rx1] = np.clip(blended, 0, 255).astype(np.uint8)
    return out
