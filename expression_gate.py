#!/usr/bin/env python3
"""
Expression-stability gate — reject bad base clips BEFORE the swap render.

Usage (run inside a local CV venv with opencv + insightface + onnxruntime):
  python3 expression_gate.py check <base-video> <source-photo> [source-photo-2]
      [--manifest <manifest.json> | --consent-verified]
      [--interval 0.25] [--provider PROVIDER] [--out report.json]

Consent required (H8): refuses to run unless --consent-verified is passed or
--manifest carries a recorded owner_consent object.

Measures per character across the clip's actual duration:
  EAR  eye-aspect ratio from 68-point landmarks (open ~0.26-0.31, closed < 0.16)
  MAR  mouth-aspect ratio, inner mouth (wide grin > max(0.55, source MAR + 0.35))
  yaw  approximate head yaw in degrees from 5 detection landmarks, plus drift

Faces are assigned to source portraits by embedding similarity via face_lock_gate.
JSON report to stdout, logs to stderr. Exit code: 0 PASS, 1 WARN, 2 FAIL.
"""
import argparse, json, sys, time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import face_lock_gate as flg
from face_geom import (analyze_expression_series, choose_providers,
                       ear_mar_from_68, sample_times, yaw_degrees)


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", file=sys.stderr, flush=True)


def load_app(provider=None):
    import onnxruntime as ort
    from insightface.app import FaceAnalysis
    providers = choose_providers(ort.get_available_providers(), provider)
    log(f"providers: {providers}")
    app = FaceAnalysis(name="buffalo_l", providers=providers)
    app.prepare(ctx_id=0, det_size=(640, 640))
    return app


def _load_source(app, path, label):
    import cv2
    img = cv2.imread(str(path))
    if img is None:
        raise SystemExit(f"cannot read {label} photo {path}")
    faces = app.get(img)
    if not faces:
        raise SystemExit(f"no face detected in {label} photo {path}")
    face = max(faces, key=lambda f: (f.bbox[2] - f.bbox[0]) * (f.bbox[3] - f.bbox[1]))
    log(f"{label} source face det={face.det_score:.3f}")
    return face


def face_metrics(face):
    ear_mean, ear_min, mar = ear_mar_from_68(
        getattr(face, "landmark_3d_68", None))
    return ear_mean, mar, yaw_degrees(face.kps)


def assign_faces(faces, src_faces):
    """{source_idx: face} for 1 or 2 sources, embedding-matched via face_lock_gate."""
    src_embs = [f.normed_embedding for f in src_faces]
    return flg.assign_faces(faces, src_embs)


def do_check(video, sources, interval=0.25, provider=None, manifest_path=None, consent_verified=False):
    doc = json.loads(Path(manifest_path).read_text(encoding="utf-8")) if manifest_path else None
    ok_c, cerr = flg.require_consent(doc, consent_verified=consent_verified)
    if not ok_c:
        return {"verdict": "FAIL", "error": cerr}
    import cv2
    app = load_app(provider)
    labels = ["left", "right"][:len(sources)]
    src_faces, src_metrics = [], []
    for label, path in zip(labels, sources):
        face = _load_source(app, path, label)
        src_faces.append(face)
        ear, mar, yaw = face_metrics(face)
        src_metrics.append({"ear": ear, "mar": mar, "yaw_deg": yaw})
        log(f"{label} source: EAR={ear and round(ear,3)} "
            f"MAR={mar and round(mar,3)} yaw={yaw and round(yaw,1)}")

    cap = cv2.VideoCapture(str(video))
    fps = cap.get(cv2.CAP_PROP_FPS) or 24.0
    n_frames = cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0
    duration = n_frames / fps if n_frames else 0.0
    if duration <= 0:
        raise SystemExit(f"cannot determine duration of {video}")
    times = sample_times(duration, interval)
    log(f"{video}: {duration:.2f}s, {len(times)} samples every {interval}s")

    series = {i: {"ear": [], "mar": [], "yaw": []} for i in range(len(sources))}
    for t in times:
        cap.set(cv2.CAP_PROP_POS_MSEC, t * 1000)
        ok, frame = cap.read()
        matched = assign_faces(app.get(frame), src_faces) if ok else {}
        for i in range(len(sources)):
            if i in matched:
                ear, mar, yaw = face_metrics(matched[i])
            else:
                ear = mar = yaw = None
            series[i]["ear"].append(ear)
            series[i]["mar"].append(mar)
            series[i]["yaw"].append(yaw)
    cap.release()

    per_face = {}
    for i, label in enumerate(labels):
        result = analyze_expression_series(
            times, series[i]["ear"], series[i]["mar"], series[i]["yaw"],
            source_ear=src_metrics[i]["ear"], source_mar=src_metrics[i]["mar"],
            source_yaw=src_metrics[i]["yaw_deg"])
        result["source"] = {k: (round(v, 3) if v is not None else None)
                            for k, v in src_metrics[i].items()}
        result["series"] = {
            "t": times,
            "ear": [round(v, 3) if v is not None else None
                    for v in series[i]["ear"]],
            "mar": [round(v, 3) if v is not None else None
                    for v in series[i]["mar"]],
            "yaw_deg": [round(v, 1) if v is not None else None
                        for v in series[i]["yaw"]],
        }
        per_face[label] = result
        log(f"{label}: {result['verdict']} — {result['reason']} "
            f"(anomalies: {[(a['kind'], a['t_start']) for a in result['anomalies']]})")

    rank = {"PASS": 0, "WARN": 1, "FAIL": 2}
    overall = max((r["verdict"] for r in per_face.values()),
                  key=lambda v: rank[v])
    return {"video": str(video), "duration_s": round(duration, 2),
            "interval_s": interval, "samples": len(times),
            "verdict": overall, "faces": per_face}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)
    k = sub.add_parser("check")
    k.add_argument("video")
    k.add_argument("sources", nargs="+",
                   help="1 or 2 source portrait photos")
    k.add_argument("--interval", type=float, default=0.25)
    k.add_argument("--provider", default=None,
                   help="ONNX Runtime provider override, e.g. "
                        "CUDAExecutionProvider (default: auto "
                        "CUDA -> CoreML -> CPU)")
    k.add_argument("--out", default=None, help="also write report JSON here")
    k.add_argument("--manifest", default=None, help="manifest/spec JSON carrying owner_consent")
    k.add_argument("--consent-verified", action="store_true", help="explicit owner consent confirmation")
    a = p.parse_args()
    if len(a.sources) > 2:
        p.error("at most 2 source portraits")
    report = do_check(a.video, a.sources, interval=a.interval,
                      provider=a.provider, manifest_path=a.manifest,
                      consent_verified=a.consent_verified)
    if a.out:
        Path(a.out).write_text(json.dumps(report, indent=2))
    print(json.dumps(report, indent=2))
    sys.exit({"PASS": 0, "WARN": 1, "FAIL": 2}[report["verdict"]])


if __name__ == "__main__":
    main()
