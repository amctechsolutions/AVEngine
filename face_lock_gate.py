#!/usr/bin/env python3
"""
Face-Lock Pre-Flight & Identity Gate for Photo-to-Reel / Dialogue workflows ($0, local).

Measures face detectability, frontal pose asymmetry, and InsightFace embedding cosine
similarity before paid image-to-video spend (preflight) and after animation (check).

Hard invariants:
  - $0 spend: local inference only, never calls paid APIs or prints keys.
  - Consent required (H8): refuses to inspect real-person photos or clips unless
    `owner_consent` is recorded in the manifest/spec or `--consent-verified` is passed.
  - Public-repo hygiene (H12): model weights live outside AVEngine under
    ~/.cache/avengine/face_lock (or FACE_LOCK_MODEL_DIR).
  - Fail-closed: if optional CV/InsightFace dependencies are not installed, writes a
    structured UNAVAILABLE report instead of guessing PASS.

Usage:
  python3 face_lock_gate.py preflight --manifest <manifest.json> [--out <report.json>]
  python3 face_lock_gate.py check --spec <spec.json> [--out <report.json>]
  python3 face_lock_gate.py check --video <clip.mp4> --sources <photo1> [<photo2>] --consent-verified
"""
from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import math
import os
import sys
from pathlib import Path
from typing import Any

# Hard identity bar for finished animated clips
PASS_MEAN = 0.85
PASS_MIN = 0.75

# Pre-flight thresholds for source photos / keyframes (before GPU/paid spend)
DEFAULT_MIN_DET = 0.70
WARN_DET_FLOOR = 0.50
DEFAULT_MIN_SIM = 0.60
WARN_SIM_FLOOR = 0.50
DEFAULT_MAX_ASYM = 0.25
WARN_ASYM_CEIL = 0.45

DEFAULT_MODEL_DIR = Path.home() / ".cache" / "avengine" / "face_lock"
FC_DIR = Path.home() / "faceless_content"


def _utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(path)


def has_valid_consent(doc: dict[str, Any] | None) -> bool:
    """Check whether a manifest or spec carries a recorded owner_consent object."""
    if not isinstance(doc, dict):
        return False
    oc = doc.get("owner_consent")
    if not isinstance(oc, dict):
        return False
    return bool(str(oc.get("at") or "").strip() and str(oc.get("text") or "").strip())


def require_consent(doc: dict[str, Any] | None, consent_verified: bool = False) -> tuple[bool, str]:
    """Enforce H8: consent must be recorded in manifest/spec or explicitly verified."""
    if consent_verified or has_valid_consent(doc):
        return True, ""
    return False, (
        "owner_consent required: every recognisable person in these photos must agree to appear. "
        "Record owner_consent in the manifest/spec or pass --consent-verified."
    )


def cosine_similarity(a: Any, b: Any) -> float:
    """Cosine similarity between two 1-D embedding vectors."""
    va = [float(x) for x in a]
    vb = [float(x) for x in b]
    if len(va) != len(vb) or not va:
        return 0.0
    dot = sum(x * y for x, y in zip(va, vb))
    na = math.sqrt(sum(x * x for x in va))
    nb = math.sqrt(sum(y * y for y in vb))
    if na < 1e-12 or nb < 1e-12:
        return 0.0
    return float(dot / (na * nb))


def frontal_proxy(kps: Any) -> dict[str, Any] | None:
    """Yaw proxy from 5 facial landmarks (left eye, right eye, nose, mouth corners).

    asymmetry = (d_right - d_left) / (d_right + d_left), where d_left / d_right are
    horizontal eye-to-nose distances. 0.0 is perfectly frontal; |asymmetry| > 0.45 is
    too turned for reliable face-lock. Returns None if landmarks are missing/degenerate.
    """
    if kps is None or len(kps) < 3:
        return None
    try:
        lx, ly = float(kps[0][0]), float(kps[0][1])
        rx, ry = float(kps[1][0]), float(kps[1][1])
        nx, _ny = float(kps[2][0]), float(kps[2][1])
    except (TypeError, ValueError, IndexError):
        return None
    d_left = abs(nx - lx)
    d_right = abs(rx - nx)
    if d_left + d_right < 1e-6:
        return None
    inter_eye = math.hypot(rx - lx, ry - ly)
    return {
        "asymmetry": round((d_right - d_left) / (d_right + d_left), 3),
        "d_left_px": round(d_left, 1),
        "d_right_px": round(d_right, 1),
        "inter_eye_px": round(inter_eye, 1),
        "nose_offset": round((nx - (lx + rx) / 2.0) / inter_eye, 3) if inter_eye > 1e-6 else None,
    }


def _band(value: float, pass_ok: Any, warn_ok: Any) -> str:
    return "PASS" if pass_ok(value) else ("WARN" if warn_ok(value) else "FAIL")


def worst_verdict(verdicts: list[str]) -> str:
    order = {"PASS": 0, "WARN": 1, "FAIL": 2, "UNAVAILABLE": 3}
    if not verdicts:
        return "FAIL"
    return max(verdicts, key=lambda v: order.get(v, 2))


def sample_times(duration_s: float, count: int = 5) -> list[float]:
    """Return evenly spaced sample timestamps within [0, duration_s - margin].

    Avoids out-of-range timestamps on clips shorter than 9 seconds.
    """
    if duration_s <= 0 or count <= 0:
        return [0.0]
    if count == 1 or duration_s < 0.5:
        return [0.0]
    end = max(0.0, duration_s - min(0.5, duration_s * 0.1))
    step = end / float(count - 1)
    return [round(i * step, 2) for i in range(count)]


def _face_area(face: Any) -> float:
    bbox = face["bbox"] if isinstance(face, dict) else getattr(face, "bbox", [0, 0, 0, 0])
    return max(0.0, float(bbox[2]) - float(bbox[0])) * max(0.0, float(bbox[3]) - float(bbox[1]))


def _face_emb(face: Any) -> Any:
    if isinstance(face, dict):
        return face.get("normed_embedding") if face.get("normed_embedding") is not None else face.get("embedding")
    return getattr(face, "normed_embedding", None)


def assign_faces(faces: list[Any], src_embeddings: list[Any]) -> dict[int, Any]:
    """Match detected faces to 1 or 2 source identity embeddings by max total cosine.

    Crossing-safe for duos: chooses the pairing with higher total similarity instead of
    relying on left/right image position.
    """
    if not faces or not src_embeddings:
        return {}
    n_src = min(2, len(src_embeddings))
    ranked = sorted(faces, key=_face_area, reverse=True)[:n_src]
    if n_src == 1:
        best = max(ranked, key=lambda f: cosine_similarity(_face_emb(f), src_embeddings[0]))
        return {0: best}
    if len(ranked) == 1:
        s0 = cosine_similarity(_face_emb(ranked[0]), src_embeddings[0])
        s1 = cosine_similarity(_face_emb(ranked[0]), src_embeddings[1])
        return {0 if s0 >= s1 else 1: ranked[0]}
    a, b = ranked[0], ranked[1]
    straight = (
        cosine_similarity(_face_emb(a), src_embeddings[0])
        + cosine_similarity(_face_emb(b), src_embeddings[1])
    )
    crossed = (
        cosine_similarity(_face_emb(a), src_embeddings[1])
        + cosine_similarity(_face_emb(b), src_embeddings[0])
    )
    return {0: a, 1: b} if straight >= crossed else {0: b, 1: a}


def evaluate_preflight_face(
    det_score: float,
    asymmetry: float | None,
    similarity: float | None = None,
    min_det: float = DEFAULT_MIN_DET,
    min_sim: float = DEFAULT_MIN_SIM,
    max_asym: float = DEFAULT_MAX_ASYM,
) -> dict[str, Any]:
    """Score one detected face against pre-flight PASS/WARN/FAIL thresholds."""
    reasons: list[str] = []
    checks: dict[str, str] = {
        "det": _band(det_score, lambda v: v >= min_det, lambda v: v >= WARN_DET_FLOOR),
        "frontal": (
            "FAIL"
            if asymmetry is None
            else _band(abs(asymmetry), lambda v: v <= max_asym, lambda v: v <= WARN_ASYM_CEIL)
        ),
    }
    if checks["det"] != "PASS":
        reasons.append(f"det {det_score:.3f} (want >= {min_det:.2f})")
    if checks["frontal"] != "PASS":
        if asymmetry is None:
            reasons.append("missing facial landmarks")
        else:
            reasons.append(f"|asymmetry| {abs(asymmetry):.3f} (want <= {max_asym:.2f}, face turned)")
    if similarity is not None:
        checks["similarity"] = _band(similarity, lambda v: v >= min_sim, lambda v: v >= WARN_SIM_FLOOR)
        if checks["similarity"] != "PASS":
            reasons.append(f"similarity {similarity:.3f} (want >= {min_sim:.2f})")
    return {
        "checks": checks,
        "verdict": worst_verdict(list(checks.values())),
        "reasons": reasons,
    }


def evaluate_clip_scores(scores: list[float | None]) -> dict[str, Any]:
    """Evaluate sampled clip cosine scores against PASS_MEAN (0.85) and PASS_MIN (0.75)."""
    vals = [float(s) for s in scores if s is not None]
    if not vals:
        return {"mean": None, "min": None, "samples": 0, "verdict": "NO SAMPLES"}
    mean_v = round(sum(vals) / len(vals), 3)
    min_v = round(min(vals), 3)
    ok = mean_v >= PASS_MEAN and min_v >= PASS_MIN
    return {
        "mean": mean_v,
        "min": min_v,
        "samples": len(vals),
        "verdict": "PASS" if ok else "FAIL",
    }


def check_runtime_deps() -> list[str]:
    """Return list of missing optional CV/InsightFace packages."""
    missing: list[str] = []
    for mod in ("cv2", "onnxruntime", "insightface"):
        try:
            __import__(mod)
        except Exception:
            missing.append(mod)
    return missing


def _load_face_app() -> Any:
    """Load InsightFace buffalo_l using CoreML/CUDA when available, falling back to CPU."""
    import onnxruntime as ort
    from insightface.app import FaceAnalysis

    avail = set(ort.get_available_providers())
    providers: list[str] = []
    for cand in ("CUDAExecutionProvider", "CoreMLExecutionProvider", "CPUExecutionProvider"):
        if cand in avail:
            providers.append(cand)
    if not providers:
        providers = ["CPUExecutionProvider"]

    model_root = Path(os.environ.get("FACE_LOCK_MODEL_DIR", str(DEFAULT_MODEL_DIR))).expanduser()
    model_root.mkdir(parents=True, exist_ok=True)
    app = FaceAnalysis(name="buffalo_l", root=str(model_root), providers=providers)
    app.prepare(ctx_id=0, det_size=(640, 640))
    return app


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def run_preflight_manifest(
    manifest_path: Path,
    *,
    consent_verified: bool = False,
    min_det: float = DEFAULT_MIN_DET,
    min_sim: float = DEFAULT_MIN_SIM,
    max_asym: float = DEFAULT_MAX_ASYM,
    allow_missing_deps: bool = False,
) -> tuple[int, dict[str, Any]]:
    """Run $0 face pre-flight checks on all photos in a photo-reel manifest."""
    if not manifest_path.is_file():
        return 2, {"error": f"manifest not found: {manifest_path}", "verdict": "FAIL"}
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    ok_c, cerr = require_consent(manifest, consent_verified=consent_verified)
    if not ok_c:
        return 2, {"error": cerr, "verdict": "FAIL"}

    missing = check_runtime_deps()
    if missing:
        rep = {
            "schema": "face_lock_preflight/1",
            "at": _utc_now(),
            "slug": manifest.get("slug") or manifest_path.parent.name,
            "manifest": str(manifest_path),
            "verdict": "UNAVAILABLE",
            "missing_deps": missing,
            "hint": "Install optional face-lock deps in a local venv: pip install opencv-python insightface onnxruntime",
            "photos": [],
        }
        return (0 if allow_missing_deps else 3), rep

    import cv2

    app = _load_face_app()
    photos = manifest.get("photos") or []
    photo_results: list[dict[str, Any]] = []
    verdicts: list[str] = []

    for idx, ph in enumerate(photos, 1):
        p = Path(str(ph.get("path") or ""))
        if not p.is_file():
            photo_results.append({
                "index": idx,
                "file": ph.get("file") or p.name,
                "animate": bool(ph.get("animate")),
                "verdict": "FAIL",
                "reasons": ["photo file not found"],
            })
            verdicts.append("FAIL")
            continue
        img = cv2.imread(str(p))
        if img is None:
            photo_results.append({
                "index": idx,
                "file": ph.get("file") or p.name,
                "animate": bool(ph.get("animate")),
                "verdict": "FAIL",
                "reasons": ["unable to decode image"],
            })
            verdicts.append("FAIL")
            continue

        faces = app.get(img)
        if not faces:
            # No faces detected: OK for non-person scenery photos; WARN if marked for paid animate
            v = "WARN" if ph.get("animate") else "PASS"
            photo_results.append({
                "index": idx,
                "file": ph.get("file") or p.name,
                "animate": bool(ph.get("animate")),
                "faces_detected": 0,
                "verdict": v,
                "reasons": ["no face detected (ok for scenery; verify if portrait)"] if v == "WARN" else [],
            })
            verdicts.append(v)
            continue

        ranked = sorted(faces, key=_face_area, reverse=True)[:2]
        face_rows: list[dict[str, Any]] = []
        f_verdicts: list[str] = []
        f_reasons: list[str] = []
        for f_i, f in enumerate(ranked, 1):
            fp = frontal_proxy(getattr(f, "kps", None))
            asym = fp["asymmetry"] if fp else None
            ev = evaluate_preflight_face(
                float(f.det_score), asym, None,
                min_det=min_det, min_sim=min_sim, max_asym=max_asym,
            )
            f_verdicts.append(ev["verdict"])
            f_reasons.extend([f"face {f_i}: {r}" for r in ev["reasons"]])
            face_rows.append({
                "det_score": round(float(f.det_score), 3),
                "frontal": fp,
                "checks": ev["checks"],
                "verdict": ev["verdict"],
            })

        pv = worst_verdict(f_verdicts)
        if len(faces) > 2 and pv == "PASS":
            pv = "WARN"
            f_reasons.append(f"{len(faces)} faces detected (scored largest 2)")
        verdicts.append(pv)
        photo_results.append({
            "index": idx,
            "file": ph.get("file") or p.name,
            "animate": bool(ph.get("animate")),
            "faces_detected": len(faces),
            "faces": face_rows,
            "verdict": pv,
            "reasons": f_reasons,
        })

    overall = worst_verdict(verdicts) if verdicts else "FAIL"
    rep = {
        "schema": "face_lock_preflight/1",
        "at": _utc_now(),
        "slug": manifest.get("slug") or manifest_path.parent.name,
        "manifest": str(manifest_path),
        "thresholds": {
            "min_det": min_det,
            "min_sim": min_sim,
            "max_asym": max_asym,
        },
        "photos": photo_results,
        "verdict": overall,
    }
    return (0 if overall in ("PASS", "WARN") else 1), rep


def _find_cached_clip_for_photo(photo_path: Path, cache_dir: Path) -> Path | None:
    """Locate the newest cached animated clip whose sidecar matches photo_path's sha256."""
    if not cache_dir.is_dir() or not photo_path.is_file():
        return None
    sha = _sha256_file(photo_path)
    candidates: list[tuple[float, Path]] = []
    for meta in cache_dir.glob("*.json"):
        try:
            doc = json.loads(meta.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if doc.get("source_image_sha256") != sha:
            continue
        mp4 = meta.with_suffix(".mp4")
        if mp4.is_file():
            candidates.append((mp4.stat().st_mtime, mp4))
    if not candidates:
        return None
    candidates.sort(key=lambda t: t[0], reverse=True)
    return candidates[0][1]


def check_clip_against_sources(
    app: Any,
    video_path: Path,
    source_paths: list[Path],
) -> dict[str, Any]:
    """Sample a video clip at dynamic timestamps and score face identity vs source photo(s)."""
    import cv2

    src_embs: list[Any] = []
    for sp in source_paths[:2]:
        img = cv2.imread(str(sp))
        if img is None:
            return {"video": str(video_path), "verdict": "FAIL", "error": f"cannot read source photo: {sp}"}
        faces = app.get(img)
        if not faces:
            return {"video": str(video_path), "verdict": "NO SAMPLES", "note": f"no face in source photo: {sp.name}"}
        largest = max(faces, key=_face_area)
        src_embs.append(_face_emb(largest))

    cap = cv2.VideoCapture(str(video_path))
    fps = cap.get(cv2.CAP_PROP_FPS) or 24.0
    n_frames = cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0.0
    duration_s = (n_frames / fps) if fps > 0 and n_frames > 0 else 10.0
    times = sample_times(duration_s, count=5)

    per_src_scores: dict[int, list[float | None]] = {i: [] for i in range(len(src_embs))}
    frames_out: list[dict[str, Any]] = []
    for t in times:
        cap.set(cv2.CAP_PROP_POS_MSEC, t * 1000.0)
        ok, frame = cap.read()
        if not ok or frame is None:
            frames_out.append({"t": t, "error": "no frame"})
            for i in per_src_scores:
                per_src_scores[i].append(None)
            continue
        matched = assign_faces(app.get(frame), src_embs)
        row_scores: dict[str, float | None] = {}
        for i in range(len(src_embs)):
            if i in matched:
                sc = round(cosine_similarity(_face_emb(matched[i]), src_embs[i]), 3)
            else:
                sc = None
            per_src_scores[i].append(sc)
            row_scores[f"char_{i + 1}"] = sc
        frames_out.append({"t": t, "scores": row_scores})
    cap.release()

    summary = {f"char_{i + 1}": evaluate_clip_scores(per_src_scores[i]) for i in range(len(src_embs))}
    verdicts = [s["verdict"] for s in summary.values()]
    overall = "PASS" if verdicts and all(v == "PASS" for v in verdicts) else (
        "NO SAMPLES" if all(v == "NO SAMPLES" for v in verdicts) else "FAIL"
    )
    return {
        "video": str(video_path),
        "duration_s": round(duration_s, 2),
        "sample_times": times,
        "frames": frames_out,
        "summary": summary,
        "verdict": overall,
    }


def run_check_spec(
    spec_path: Path,
    *,
    consent_verified: bool = False,
    cache_dir: Path | None = None,
    allow_missing_deps: bool = False,
) -> tuple[int, dict[str, Any]]:
    """Check all cached animated clips referenced by a photo-reel spec against their source photos."""
    if not spec_path.is_file():
        return 2, {"error": f"spec not found: {spec_path}", "verdict": "FAIL"}
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    ok_c, cerr = require_consent(spec, consent_verified=consent_verified)
    if not ok_c:
        return 2, {"error": cerr, "verdict": "FAIL"}

    missing = check_runtime_deps()
    if missing:
        rep = {
            "schema": "face_lock_check/1",
            "at": _utc_now(),
            "slug": spec.get("slug") or spec_path.stem,
            "spec": str(spec_path),
            "verdict": "UNAVAILABLE",
            "missing_deps": missing,
            "hint": "Install optional face-lock deps in a local venv: pip install opencv-python insightface onnxruntime",
            "scenes": [],
        }
        return (0 if allow_missing_deps else 3), rep

    app = _load_face_app()
    cdir = cache_dir or (FC_DIR / "ai_video_cache")
    scene_reports: list[dict[str, Any]] = []
    verdicts: list[str] = []

    for idx, seg in enumerate(spec.get("segments") or [], 1):
        img_str = str((seg or {}).get("image") or "").strip()
        if not img_str:
            continue
        img_p = Path(img_str)
        clip_p = _find_cached_clip_for_photo(img_p, cdir)
        if clip_p is None:
            continue
        res = check_clip_against_sources(app, clip_p, [img_p])
        res["scene"] = idx
        res["source_image"] = str(img_p)
        scene_reports.append(res)
        verdicts.append(res["verdict"])

    if not scene_reports:
        rep = {
            "schema": "face_lock_check/1",
            "at": _utc_now(),
            "slug": spec.get("slug") or spec_path.stem,
            "spec": str(spec_path),
            "verdict": "NO SAMPLES",
            "note": "No animated clips found in ai_video_cache for this spec yet.",
            "scenes": [],
        }
        return 0, rep

    overall = "PASS" if all(v == "PASS" for v in verdicts) else (
        "NO SAMPLES" if all(v == "NO SAMPLES" for v in verdicts) else "FAIL"
    )
    rep = {
        "schema": "face_lock_check/1",
        "at": _utc_now(),
        "slug": spec.get("slug") or spec_path.stem,
        "spec": str(spec_path),
        "thresholds": {"pass_mean": PASS_MEAN, "pass_min": PASS_MIN},
        "scenes": scene_reports,
        "verdict": overall,
    }
    return (0 if overall in ("PASS", "NO SAMPLES") else 1), rep


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Zero-spend local face-lock pre-flight & identity gate.")
    sub = p.add_subparsers(dest="cmd", required=True)

    pf = sub.add_parser("preflight", help="Check source photos in a photo-reel manifest before paid motion")
    pf.add_argument("--manifest", required=True, help="Path to photo_reels/<slug>/manifest.json")
    pf.add_argument("--out", help="Optional output JSON path (mode 0600)")
    pf.add_argument("--min-det", type=float, default=DEFAULT_MIN_DET)
    pf.add_argument("--min-sim", type=float, default=DEFAULT_MIN_SIM)
    pf.add_argument("--max-asym", type=float, default=DEFAULT_MAX_ASYM)
    pf.add_argument("--consent-verified", action="store_true")
    pf.add_argument("--allow-missing-deps", action="store_true")

    ck = sub.add_parser("check", help="Check animated clip(s) against source photo(s) (mean>=0.85, min>=0.75)")
    ck.add_argument("--spec", help="Path to photo-reel draft spec JSON")
    ck.add_argument("--video", help="Direct video clip path (requires --sources)")
    ck.add_argument("--sources", nargs="+", help="1 or 2 source portrait photo paths for --video")
    ck.add_argument("--out", help="Optional output JSON path (mode 0600)")
    ck.add_argument("--consent-verified", action="store_true")
    ck.add_argument("--allow-missing-deps", action="store_true")

    args = p.parse_args(argv)
    if args.cmd == "preflight":
        rc, rep = run_preflight_manifest(
            Path(args.manifest),
            consent_verified=args.consent_verified,
            min_det=args.min_det,
            min_sim=args.min_sim,
            max_asym=args.max_asym,
            allow_missing_deps=args.allow_missing_deps,
        )
    else:
        if args.spec:
            rc, rep = run_check_spec(
                Path(args.spec),
                consent_verified=args.consent_verified,
                allow_missing_deps=args.allow_missing_deps,
            )
        elif args.video and args.sources:
            ok_c, cerr = require_consent(None, consent_verified=args.consent_verified)
            if not ok_c:
                rc, rep = 2, {"error": cerr, "verdict": "FAIL"}
            else:
                missing = check_runtime_deps()
                if missing:
                    rc = 0 if args.allow_missing_deps else 3
                    rep = {
                        "schema": "face_lock_check/1",
                        "at": _utc_now(),
                        "video": str(args.video),
                        "verdict": "UNAVAILABLE",
                        "missing_deps": missing,
                        "hint": "Install optional face-lock deps in a local venv: pip install opencv-python insightface onnxruntime",
                    }
                else:
                    app = _load_face_app()
                    rep = check_clip_against_sources(app, Path(args.video), [Path(s) for s in args.sources])
                    rep["schema"] = "face_lock_check/1"
                    rep["at"] = _utc_now()
                    rc = 0 if rep.get("verdict") in ("PASS", "NO SAMPLES") else 1
        else:
            p.error("check requires either --spec or (--video and --sources)")

    if args.out:
        _atomic_write_json(Path(args.out), rep)
    print(json.dumps(rep, indent=2, ensure_ascii=False))
    return rc


if __name__ == "__main__":
    sys.exit(main())
