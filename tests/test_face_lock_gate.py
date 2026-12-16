"""Unit tests for face_lock_gate.py ($0 local face pre-flight & identity gate)."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import face_lock_gate as flg


def test_frontal_proxy_bands_and_degenerate_inputs() -> None:
    # Perfectly centered nose between eyes -> asymmetry 0.0
    p0 = flg.frontal_proxy([[100, 100], [200, 100], [150, 140], [120, 180], [180, 180]])
    assert p0 is not None
    assert p0["asymmetry"] == 0.0
    assert p0["inter_eye_px"] == 100.0

    # Turned right -> positive asymmetry > 0.45
    pt = flg.frontal_proxy([[100, 100], [200, 100], [120, 140]])
    assert pt is not None
    assert abs(pt["asymmetry"]) > 0.45

    # Missing / degenerate landmarks -> None
    assert flg.frontal_proxy(None) is None
    assert flg.frontal_proxy([[100, 100], [100, 100], [100, 100]]) is None


def test_evaluate_preflight_face_pass_warn_fail() -> None:
    ev_pass = flg.evaluate_preflight_face(0.92, 0.08, 0.72)
    assert ev_pass["verdict"] == "PASS"
    assert ev_pass["reasons"] == []

    ev_warn = flg.evaluate_preflight_face(0.62, 0.30, 0.55)
    assert ev_warn["verdict"] == "WARN"
    assert ev_warn["checks"] == {"det": "WARN", "frontal": "WARN", "similarity": "WARN"}

    ev_fail = flg.evaluate_preflight_face(0.90, 0.55, 0.70)
    assert ev_fail["verdict"] == "FAIL"
    assert ev_fail["checks"]["frontal"] == "FAIL"


def test_assign_faces_survives_crossing_sides() -> None:
    src_a = [1.0, 0.0, 0.0]
    src_b = [0.0, 1.0, 0.0]
    # Character B is on the left, Character A is on the right (crossed sides)
    faces = [
        {"bbox": [10, 10, 110, 110], "normed_embedding": [0.05, 0.99, 0.0]},
        {"bbox": [300, 10, 400, 110], "normed_embedding": [0.99, 0.05, 0.0]},
        # Smaller spurious background face should be ignored
        {"bbox": [500, 500, 520, 520], "normed_embedding": [0.5, 0.5, 0.0]},
    ]
    matched = flg.assign_faces(faces, [src_a, src_b])
    assert set(matched.keys()) == {0, 1}
    assert matched[0]["bbox"][0] == 300  # matched to src_a
    assert matched[1]["bbox"][0] == 10   # matched to src_b


def test_sample_times_adapts_to_short_and_long_clips() -> None:
    short = flg.sample_times(4.0, count=5)
    assert len(short) == 5
    assert short[0] == 0.0
    assert all(0.0 <= t < 4.0 for t in short)

    std = flg.sample_times(10.0, count=5)
    assert len(std) == 5
    assert std[-1] == 9.5


def test_evaluate_clip_scores_hard_bar() -> None:
    assert flg.evaluate_clip_scores([0.92, 0.90, 0.88, 0.85, 0.91])["verdict"] == "PASS"
    # Mean >= 0.85 but worst frame < 0.75 -> FAIL
    assert flg.evaluate_clip_scores([0.95, 0.95, 0.95, 0.95, 0.70])["verdict"] == "FAIL"
    # No detected faces -> NO SAMPLES
    assert flg.evaluate_clip_scores([None, None, None])["verdict"] == "NO SAMPLES"


def test_preflight_and_check_refuse_without_consent(tmp_path: Path) -> None:
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"slug": "demo", "photos": []}), encoding="utf-8")
    rc, rep = flg.run_preflight_manifest(manifest, consent_verified=False)
    assert rc == 2
    assert rep["verdict"] == "FAIL"
    assert "owner_consent" in rep["error"]

    spec = tmp_path / "demo_photos.json"
    spec.write_text(json.dumps({"slug": "demo_photos", "segments": []}), encoding="utf-8")
    rc2, rep2 = flg.run_check_spec(spec, consent_verified=False)
    assert rc2 == 2
    assert rep2["verdict"] == "FAIL"
    assert "owner_consent" in rep2["error"]


def test_preflight_with_consent_handles_missing_deps_cleanly(tmp_path: Path) -> None:
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps({
            "slug": "demo",
            "owner_consent": {"at": "2026-12-16T18:00:00Z", "text": "Agreed."},
            "photos": [],
        }),
        encoding="utf-8",
    )
    with mock.patch.object(flg, "check_runtime_deps", return_value=["insightface", "onnxruntime"]):
        rc_strict, rep_strict = flg.run_preflight_manifest(manifest, allow_missing_deps=False)
        assert rc_strict == 3
        assert rep_strict["verdict"] == "UNAVAILABLE"
        assert "insightface" in rep_strict["missing_deps"]

        rc_soft, rep_soft = flg.run_preflight_manifest(manifest, allow_missing_deps=True)
        assert rc_soft == 0
        assert rep_soft["verdict"] == "UNAVAILABLE"


def test_expression_gate_and_smart_crop_require_consent(tmp_path: Path) -> None:
    import expression_gate as eg
    import smart_crop as sc

    rep_eg = eg.do_check(tmp_path / "v.mp4", [tmp_path / "p.jpg"], consent_verified=False)
    assert rep_eg["verdict"] == "FAIL"
    assert "owner_consent" in rep_eg["error"]

    rep_sc = sc.do_crop(tmp_path / "p.jpg", tmp_path / "out.jpg", consent_verified=False)
    assert rep_sc["verdict"] == "FAIL"
    assert "owner_consent" in rep_sc["error"]
