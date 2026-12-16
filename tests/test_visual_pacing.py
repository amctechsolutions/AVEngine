import sys; from pathlib import Path as _P; sys.path.insert(0, str(_P(__file__).resolve().parent.parent))
#!/usr/bin/env python3
"""Offline tests for visual_pacing.py — synthetic frames/videos only.

Run with the venv that has OpenCV (pytest is not installed; stdlib
unittest, which pytest also collects fine if it ever is):
    ~/workspace/photo-to-video-face-lock-v1/v2-venv/bin/python \
        -m unittest test_visual_pacing -v
"""
import json
import math
import os
import tempfile
import unittest

import pytest
cv2 = pytest.importorskip("cv2")
import numpy as np

import visual_pacing as vp

W, H, FPS = 270, 480, 10


def write_video(path, frames, fps=FPS):
    vw = cv2.VideoWriter(path, cv2.VideoWriter_fourcc(*"mp4v"), fps, (W, H))
    assert vw.isOpened(), f"VideoWriter failed for {path}"
    for f in frames:
        vw.write(f)
    vw.release()


def scene_a():
    img = np.zeros((H, W, 3), np.uint8)
    img[:] = (120, 40, 20)  # dark blue (BGR)
    cv2.circle(img, (80, 200), 55, (255, 255, 255), -1)
    cv2.rectangle(img, (20, 380), (250, 420), (200, 200, 60), -1)
    return img


def scene_b():
    img = np.zeros((H, W, 3), np.uint8)
    img[:] = (30, 220, 240)  # bright yellow
    for y in range(0, H, 60):
        for x in range(0, W, 60):
            if (x // 60 + y // 60) % 2 == 0:
                cv2.rectangle(img, (x, y), (x + 60, y + 60), (0, 0, 0), -1)
    return img


def morph_frame(t):
    """Smooth continuous motion: palette rotates, disc orbits and pulses."""
    phase = 2 * math.pi * t / 8.0
    bg = (int(110 + 90 * math.sin(phase)),
          int(70 + 60 * math.sin(phase + 2.1)),
          int(140 + 80 * math.cos(phase)))
    img = np.zeros((H, W, 3), np.uint8)
    img[:] = bg
    cx = int(W / 2 + 70 * math.sin(phase * 1.5))
    cy = int(H / 2 + 110 * math.cos(phase))
    r = int(55 + 25 * math.sin(phase * 2))
    cv2.circle(img, (cx, cy), r, (245, 245, 245), -1)
    cv2.circle(img, (cx, cy), max(10, r // 2), (40, 40, 200), -1)
    return img


class TestPureMetrics(unittest.TestCase):
    def test_ssim_identical_is_one(self):
        g = cv2.cvtColor(scene_a(), cv2.COLOR_BGR2GRAY)
        self.assertAlmostEqual(vp.ssim_gray(g, g.copy()), 1.0, places=6)

    def test_ssim_different_scenes_low(self):
        ga = cv2.cvtColor(scene_a(), cv2.COLOR_BGR2GRAY)
        gb = cv2.cvtColor(scene_b(), cv2.COLOR_BGR2GRAY)
        self.assertLess(vp.ssim_gray(ga, gb), 0.3)

    def test_hist_and_pixel_identical_zero(self):
        g = cv2.cvtColor(scene_a(), cv2.COLOR_BGR2GRAY)
        self.assertEqual(vp.hist_delta(g, g.copy()), 0.0)
        self.assertEqual(vp.pixel_delta(g, g.copy()), 0.0)

    def test_hist_delta_different_high(self):
        ga = cv2.cvtColor(scene_a(), cv2.COLOR_BGR2GRAY)
        gb = cv2.cvtColor(scene_b(), cv2.COLOR_BGR2GRAY)
        self.assertGreater(vp.hist_delta(ga, gb), 0.5)

    def test_combined_change_bounds(self):
        self.assertEqual(vp.combined_change(1.0, 0.0, 0.0, 0.0), 0.0)
        self.assertAlmostEqual(vp.combined_change(0.0, 1.0, 1.0, 50.0), 1.0)

    def test_motion_profile_bands(self):
        self.assertEqual(vp.motion_profile(0.0), "static")
        self.assertEqual(vp.motion_profile(0.05), "gentle")
        self.assertEqual(vp.motion_profile(0.2), "dynamic")
        self.assertEqual(vp.motion_profile(0.5), "fast")


class TestSeriesLogic(unittest.TestCase):
    def samples(self, changes, dt=1.0):
        return [{"t": round((i + 1) * dt, 3), "change": c}
                for i, c in enumerate(changes)]

    def test_static_series_no_beats_one_stretch(self):
        s = self.samples([0.0] * 6)
        self.assertEqual(vp.detect_beats(s, []), [])
        stretches = vp.static_stretches(s, dt=1.0)
        self.assertEqual(len(stretches), 1)
        self.assertGreaterEqual(stretches[0]["duration_s"], 4.0)
        self.assertIsNone(vp.first_visual_change(s))

    def test_short_static_run_not_reported(self):
        s = self.samples([0.0, 0.0, 0.5, 0.0, 0.0])
        self.assertEqual(vp.static_stretches(s, dt=1.0), [])

    def test_sustained_motion_forces_beats(self):
        # Constant moderate change: no peaks, but composition turns over.
        s = self.samples([0.2] * 9)
        beats = vp.detect_beats(s, [])
        self.assertGreaterEqual(len(beats), 2)
        self.assertTrue(all(b["kind"] == "sustained" for b in beats))

    def test_sustained_beat_rate_sample_fps_invariant(self):
        # Real video change has a per-sample noise floor (texture
        # shimmer), so per-sample change barely shrinks when sampling
        # twice as often. The budget accumulates change*dt, treating
        # change as a per-second rate: same motion, same beat count.
        coarse = self.samples([0.2] * 9, dt=1.0)
        fine = self.samples([0.2] * 18, dt=0.5)
        b_coarse = vp.detect_beats(coarse, [], dt=1.0)
        b_fine = vp.detect_beats(fine, [], dt=0.5)
        self.assertEqual(len(b_coarse), len(b_fine))

    def test_cut_dedupe(self):
        self.assertEqual(vp.dedupe_cuts([7.0, 7.5, 30.0, 30.5, 42.0]),
                         [7.0, 30.0, 42.0])
        self.assertEqual(vp.dedupe_cuts([]), [])

    def test_peak_beat_and_cut_excluded(self):
        s = self.samples([0.02, 0.3, 0.02, 0.9, 0.02])
        beats = vp.detect_beats(s, hard_cut_times=[4.0])
        self.assertEqual([b["t"] for b in beats], [2.0])
        self.assertEqual(vp.first_visual_change(s), 2.0)


class TestSyntheticVideos(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="vp-test-")
        cls.static = os.path.join(cls.tmp, "static.mp4")
        write_video(cls.static, [scene_a()] * (6 * FPS))
        cls.cut = os.path.join(cls.tmp, "cut.mp4")
        write_video(cls.cut, [scene_a()] * (3 * FPS) + [scene_b()] * (3 * FPS))
        cls.morph = os.path.join(cls.tmp, "morph.mp4")
        write_video(cls.morph,
                    [morph_frame(i / FPS) for i in range(8 * FPS)])

    def test_static_clip(self):
        r = vp.analyze(self.static, sample_fps=1.0)
        self.assertEqual(r["hard_cuts"], [])
        self.assertEqual(r["visual_beats"], [])
        self.assertEqual(r["motion_profile"], "static")
        self.assertIsNone(r["first_visual_change_s"])
        self.assertFalse(r["hook_ok"])
        self.assertEqual(len(r["static_stretches"]), 1)
        self.assertGreaterEqual(r["static_stretches"][0]["duration_s"], 4.0)
        self.assertIsNone(r["avg_seconds_per_beat"])

    def test_hard_cut_clip(self):
        r = vp.analyze(self.cut, sample_fps=1.0)
        self.assertEqual(len(r["hard_cuts"]), 1)
        self.assertAlmostEqual(r["hard_cuts"][0], 3.0, delta=0.6)
        self.assertNotEqual(r["motion_profile"], "static")
        # Nothing moves until the cut: hook check must fail.
        self.assertGreater(r["first_visual_change_s"], 2.5)
        self.assertFalse(r["hook_ok"])

    def test_morph_clip_beats_no_cut(self):
        r = vp.analyze(self.morph, sample_fps=1.0)
        self.assertEqual(r["hard_cuts"], [])
        self.assertGreaterEqual(len(r["visual_beats"]), 1)
        self.assertLessEqual(r["first_visual_change_s"], 2.5)
        self.assertTrue(r["hook_ok"])
        self.assertEqual(r["static_stretches"], [])
        self.assertIn(r["motion_profile"], ("gentle", "dynamic", "fast"))
        self.assertIsNotNone(r["avg_seconds_per_beat"])

    def test_cli_out_file(self):
        out = os.path.join(self.tmp, "report.json")
        rc = vp.main(["analyze", self.morph, "--sample-fps", "2",
                      "--out", out])
        self.assertEqual(rc, 0)
        with open(out) as fh:
            r = json.load(fh)
        for key in ("duration_s", "hard_cuts", "visual_beats",
                    "first_visual_change_s", "avg_seconds_per_beat",
                    "motion_profile", "static_stretches"):
            self.assertIn(key, r)


if __name__ == "__main__":
    unittest.main()
