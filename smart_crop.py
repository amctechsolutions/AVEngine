#!/usr/bin/env python3
"""
Face-aware 9:16 smart crop — any image in, 1080x1920 Shorts frame out.

Usage (run inside v2-venv, which has opencv + insightface + onnxruntime):
  python3 src/smart_crop.py crop <image> <out-image> [--provider PROVIDER]

Detects face(s) with buffalo_l, then computes the largest 9:16 crop
that keeps the face union inside the YouTube Shorts safe zone:
face band within the top 15%-65% of the output frame, forehead margin
>= 5% of frame height, face center aimed at 40% height — never clipped
at the top, never behind the bottom caption/UI band. If the largest
crop cannot satisfy the band (face hard against an edge), it zooms in
until it can; if the face fills the frame and the band is impossible,
it places best-effort and reports safe_zone_ok=false rather than
pretending. No faces -> largest centered 9:16 crop, reported as such.

Geometry lives in face_geom.smart_crop_box (pure, unit-tested).
JSON report to stdout, logs to stderr.
"""
import argparse, json, sys, time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import face_lock_gate as flg
from face_geom import choose_providers, smart_crop_box

OUT_W, OUT_H = 1080, 1920


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", file=sys.stderr, flush=True)


def detect_faces(img, provider=None):
    import onnxruntime as ort
    from insightface.app import FaceAnalysis
    providers = choose_providers(ort.get_available_providers(), provider)
    log(f"providers: {providers}")
    app = FaceAnalysis(name="buffalo_l", providers=providers)
    app.prepare(ctx_id=0, det_size=(640, 640))
    faces = app.get(img)
    # keep plausible faces only; tiny low-score detections are spurious
    kept = [f for f in faces if f.det_score >= 0.5]
    kept.sort(key=lambda f: (f.bbox[2] - f.bbox[0]) * (f.bbox[3] - f.bbox[1]),
              reverse=True)
    return kept


def do_crop(image_path, out_path, provider=None, manifest_path=None, consent_verified=False):
    doc = json.loads(Path(manifest_path).read_text(encoding="utf-8")) if manifest_path else None
    ok_c, cerr = flg.require_consent(doc, consent_verified=consent_verified)
    if not ok_c:
        return {"verdict": "FAIL", "error": cerr}
    import cv2
    img = cv2.imread(str(image_path))
    if img is None:
        raise SystemExit(f"cannot read {image_path}")
    h, w = img.shape[:2]
    faces = detect_faces(img, provider)
    bboxes = [tuple(float(v) for v in f.bbox) for f in faces]
    log(f"{image_path}: {w}x{h}, {len(bboxes)} face(s) "
        f"det={[round(float(f.det_score),3) for f in faces]}")

    (x0, y0, x1, y1), info = smart_crop_box(w, h, bboxes)
    ix0, iy0 = max(int(round(x0)), 0), max(int(round(y0)), 0)
    ix1, iy1 = min(int(round(x1)), w), min(int(round(y1)), h)
    crop = img[iy0:iy1, ix0:ix1]
    interp = cv2.INTER_AREA if crop.shape[1] > OUT_W else cv2.INTER_LANCZOS4
    out = cv2.resize(crop, (OUT_W, OUT_H), interpolation=interp)
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if not cv2.imwrite(str(out_path), out):
        raise SystemExit(f"cannot write {out_path}")

    report = {
        "image": str(image_path),
        "input_size": [w, h],
        "faces_detected": len(bboxes),
        "face_bboxes": [[round(v, 1) for v in b] for b in bboxes],
        "crop_box": [ix0, iy0, ix1, iy1],
        "crop_size": [ix1 - ix0, iy1 - iy0],
        "output": str(out_path),
        "output_size": [OUT_W, OUT_H],
        **info,
    }
    if info.get("face_center_y_frac") is not None:
        report["face_center_y_pct"] = round(info["face_center_y_frac"] * 100, 1)
        report["forehead_y_pct"] = round(info["face_top_y_frac"] * 100, 1)
        report["face_bottom_y_pct"] = round(info["face_bottom_y_frac"] * 100, 1)
    log(f"crop {report['crop_box']} -> {OUT_W}x{OUT_H} "
        f"safe_zone_ok={info.get('safe_zone_ok')} "
        f"face_center_y={report.get('face_center_y_pct')}%")
    return report


def main():
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("crop")
    c.add_argument("image")
    c.add_argument("out")
    c.add_argument("--provider", default=None,
                   help="ONNX Runtime provider override (default: auto "
                        "CUDA -> CoreML -> CPU)")
    c.add_argument("--manifest", default=None, help="manifest/spec JSON carrying owner_consent")
    c.add_argument("--consent-verified", action="store_true", help="explicit owner consent confirmation")
    a = p.parse_args()
    rep = do_crop(a.image, a.out, provider=a.provider,
                  manifest_path=a.manifest, consent_verified=a.consent_verified)
    print(json.dumps(rep, indent=2))
    if rep.get("verdict") == "FAIL":
        sys.exit(2)


if __name__ == "__main__":
    main()
