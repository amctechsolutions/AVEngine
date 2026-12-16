#!/usr/bin/env python3
"""
Unit tests for src/face_geom.py — pure math/geometry, synthetic data.

Runs WITHOUT InsightFace installed (asserted below): face_geom imports
numpy only. Run from the pipeline root:

  ./v2-venv/bin/python -m unittest discover -s tests -v
  # or with any python3 that has numpy:
  python3 -m unittest discover -s tests -v
"""
import sys
import unittest
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import face_geom as fg


def eye(vertical):
    """6-point eye, width 10, lid gap `vertical` -> EAR = vertical/10."""
    v = vertical / 2.0
    return [(0, 0), (2.5, -v), (7.5, -v), (10, 0), (7.5, v), (2.5, v)]


def mouth(vertical):
    """8-point inner mouth, width 10 -> MAR = vertical/10."""
    v = vertical / 2.0
    return [(0, 0), (2.5, -v), (5, -v), (7.5, -v),
            (10, 0), (7.5, v), (5, v), (2.5, v)]


class TestNoInsightFace(unittest.TestCase):
    def test_face_geom_does_not_import_insightface(self):
        self.assertNotIn("insightface", sys.modules)


class TestEarMar(unittest.TestCase):
    def test_open_eye_ear(self):
        self.assertAlmostEqual(fg.eye_aspect_ratio(eye(3.0)), 0.30, places=6)

    def test_closed_eye_ear_below_blink_threshold(self):
        self.assertLess(fg.eye_aspect_ratio(eye(0.8)), fg.BLINK_EAR)

    def test_degenerate_eye(self):
        self.assertIsNone(fg.eye_aspect_ratio([(0, 0)] * 6))
        self.assertIsNone(fg.eye_aspect_ratio([(0, 0)] * 5))

    def test_mouth_mar(self):
        self.assertAlmostEqual(fg.mouth_aspect_ratio(mouth(0.7)), 0.07, places=6)
        self.assertAlmostEqual(fg.mouth_aspect_ratio(mouth(6.0)), 0.60, places=6)

    def test_ear_mar_from_68(self):
        lm = np.zeros((68, 3))
        lm[36:42, :2] = eye(3.0)
        lm[42:48, :2] = eye(2.6)
        lm[60:68, :2] = mouth(2.8)
        ear_mean, ear_min, mar = fg.ear_mar_from_68(lm)
        self.assertAlmostEqual(ear_mean, 0.28, places=6)
        self.assertAlmostEqual(ear_min, 0.26, places=6)
        self.assertAlmostEqual(mar, 0.28, places=6)

    def test_ear_mar_from_68_missing(self):
        self.assertEqual(fg.ear_mar_from_68(None), (None, None, None))


class TestYaw(unittest.TestCase):
    def test_frontal_zero(self):
        kps = [(40, 50), (60, 50), (50, 65), (43, 80), (57, 80)]
        self.assertAlmostEqual(fg.yaw_degrees(kps), 0.0, places=6)

    def test_turn_sign_and_magnitude(self):
        # nose shifted toward image-left eye
        kps = [(40, 50), (60, 50), (44, 65), (40, 80), (54, 80)]
        self.assertGreater(fg.yaw_degrees(kps), 35.0)
        # mirror image -> opposite sign, same magnitude
        kps_m = [(40, 50), (60, 50), (56, 65), (46, 80), (60, 80)]
        self.assertAlmostEqual(fg.yaw_degrees(kps), -fg.yaw_degrees(kps_m),
                               places=6)

    def test_yaw_monotonic_in_nose_shift(self):
        yaws = [fg.yaw_degrees([(40, 50), (60, 50), (50 - s, 65),
                                 (43, 80), (57, 80)])
                for s in (0, 2, 4, 6)]
        self.assertEqual(yaws, sorted(yaws))

    def test_roll_is_not_yaw(self):
        # Frontal face rolled 32 deg: raw horizontal distances misread roll
        # as extreme yaw; de-rotated face-local measurement must stay ~0.
        import math
        base = np.array([(40, 50), (60, 50), (50, 65), (43, 80), (57, 80)],
                        dtype=float)
        center = base[:2].mean(axis=0)
        for roll_deg in (-32, 25, 45):
            th = math.radians(roll_deg)
            rot = np.array([[math.cos(th), -math.sin(th)],
                            [math.sin(th), math.cos(th)]])
            rolled = (base - center) @ rot.T + center
            self.assertAlmostEqual(fg.yaw_degrees(rolled), 0.0, places=4)

    def test_roll_plus_turn_still_measures_turn(self):
        import math
        base = np.array([(40, 50), (60, 50), (44, 65), (40, 80), (54, 80)],
                        dtype=float)  # turned, nose toward left eye
        center = base[:2].mean(axis=0)
        th = math.radians(-30)
        rot = np.array([[math.cos(th), -math.sin(th)],
                        [math.sin(th), math.cos(th)]])
        rolled = (base - center) @ rot.T + center
        self.assertAlmostEqual(fg.yaw_degrees(rolled),
                               fg.yaw_degrees(base), places=4)


class TestSampleTimes(unittest.TestCase):
    def test_ten_second_clip(self):
        t = fg.sample_times(10.0, 0.25)
        self.assertEqual(len(t), 40)
        self.assertEqual(t[0], 0.0)
        self.assertEqual(t[-1], 9.75)

    def test_short_clip_under_9s(self):
        t = fg.sample_times(5.0, 0.25)
        self.assertEqual(len(t), 20)
        self.assertLess(t[-1], 5.0)

    def test_very_short_clip(self):
        self.assertEqual(fg.sample_times(0.4, 0.25), [0.0, 0.25])
        self.assertEqual(fg.sample_times(0.1, 0.25), [0.0, 0.05])

    def test_zero_duration(self):
        self.assertEqual(fg.sample_times(0), [])
        self.assertEqual(fg.sample_times(None), [])


def series(n=40, ear=0.29, mar=0.15, yaw=2.0):
    times = fg.sample_times(n * 0.25, 0.25)
    return times, [ear] * n, [mar] * n, [yaw] * n


class TestExpressionAnalysis(unittest.TestCase):
    def test_stable_pass(self):
        r = fg.analyze_expression_series(*series(), source_mar=0.15,
                                         source_yaw=2.0)
        self.assertEqual(r["verdict"], "PASS")
        self.assertEqual(r["anomalies"], [])

    def test_brief_blink_warns_with_timestamp(self):
        times, ears, mars, yaws = series()
        ears[10] = ears[11] = 0.08          # 0.5 s blink at t=2.5
        r = fg.analyze_expression_series(times, ears, mars, yaws)
        self.assertEqual(r["verdict"], "WARN")
        self.assertEqual(len(r["anomalies"]), 1)
        a = r["anomalies"][0]
        self.assertEqual(a["kind"], "blink")
        self.assertEqual(a["t_start"], 2.5)
        self.assertFalse(a["sustained"])

    def test_sustained_eyes_closed_fails(self):
        times, ears, mars, yaws = series()
        for i in range(10, 18):             # 2 s closed
            ears[i] = 0.08
        r = fg.analyze_expression_series(times, ears, mars, yaws)
        self.assertEqual(r["verdict"], "FAIL")
        self.assertEqual(r["anomalies"][0]["kind"], "eyes_closed")
        self.assertTrue(r["anomalies"][0]["sustained"])

    def test_wide_grin_warns(self):
        times, ears, mars, yaws = series()
        mars[20] = mars[21] = 0.72
        r = fg.analyze_expression_series(times, ears, mars, yaws,
                                         source_mar=0.15)
        self.assertEqual(r["verdict"], "WARN")
        self.assertEqual(r["anomalies"][0]["kind"], "wide_grin")
        self.assertEqual(r["anomalies"][0]["t_start"], 5.0)

    def test_grin_floor_relative_to_smiling_source(self):
        # source already smiles at MAR 0.40 -> floor is 0.75, so 0.60 is fine
        times, ears, mars, yaws = series(mar=0.60)
        r = fg.analyze_expression_series(times, ears, mars, yaws,
                                         source_mar=0.40)
        self.assertEqual(r["verdict"], "PASS")
        self.assertAlmostEqual(r["grin_mar_floor"], 0.75)

    def test_sustained_turn_warns_not_fails(self):
        # pose is judged by the identity proof; turn alone WARNs
        times, ears, mars, yaws = series()
        for i in range(20, 28):
            yaws[i] = 48.0
        r = fg.analyze_expression_series(times, ears, mars, yaws,
                                         source_yaw=2.0)
        self.assertEqual(r["verdict"], "WARN")
        self.assertEqual(r["anomalies"][0]["kind"], "turn")
        self.assertTrue(r["anomalies"][0]["sustained"])
        self.assertAlmostEqual(r["yaw_drift_deg"], 46.0)

    def test_turn_with_missing_face_fails(self):
        times, ears, mars, yaws = series()
        for i in range(20, 32):             # turned away AND undetected
            ears[i] = mars[i] = yaws[i] = None
        r = fg.analyze_expression_series(times, ears, mars, yaws)
        self.assertEqual(r["verdict"], "FAIL")

    def test_yaw_drift_without_absolute_turn(self):
        # source at -25 deg, clip at +18: |yaw| under the 40 deg cap,
        # but drift 43 deg exceeds the drift threshold -> turn anomaly
        times, ears, mars, yaws = series(yaw=18.0)
        r = fg.analyze_expression_series(times, ears, mars, yaws,
                                         source_yaw=-25.0)
        self.assertEqual(r["verdict"], "WARN")  # sustained turn, detected

    def test_missing_face_fails(self):
        times, ears, mars, yaws = series()
        for i in range(12):                 # 30% missing
            ears[i] = mars[i] = yaws[i] = None
        r = fg.analyze_expression_series(times, ears, mars, yaws)
        self.assertEqual(r["verdict"], "FAIL")
        self.assertEqual(r["missing"], 12)

    def test_short_clip_series(self):
        times, ears, mars, yaws = series(n=12)   # 3 s clip
        r = fg.analyze_expression_series(times, ears, mars, yaws)
        self.assertEqual(r["verdict"], "PASS")
        self.assertEqual(r["samples"], 12)


class TestChooseProviders(unittest.TestCase):
    def test_cuda_preferred(self):
        self.assertEqual(
            fg.choose_providers(["CPUExecutionProvider",
                                 "CUDAExecutionProvider"]),
            ["CUDAExecutionProvider", "CPUExecutionProvider"])

    def test_coreml_next(self):
        self.assertEqual(
            fg.choose_providers(["CoreMLExecutionProvider",
                                 "CPUExecutionProvider"]),
            ["CoreMLExecutionProvider", "CPUExecutionProvider"])

    def test_cpu_only_machine(self):
        self.assertEqual(
            fg.choose_providers(["AzureExecutionProvider",
                                 "CPUExecutionProvider"]),
            ["CPUExecutionProvider"])

    def test_override_wins_with_cpu_fallback(self):
        self.assertEqual(
            fg.choose_providers(["CPUExecutionProvider"],
                                override="CUDAExecutionProvider"),
            ["CUDAExecutionProvider", "CPUExecutionProvider"])

    def test_override_cpu(self):
        self.assertEqual(
            fg.choose_providers(["CUDAExecutionProvider"],
                                override="CPUExecutionProvider"),
            ["CPUExecutionProvider"])

    def test_empty_available(self):
        self.assertEqual(fg.choose_providers([]), ["CPUExecutionProvider"])
        self.assertEqual(fg.choose_providers(None), ["CPUExecutionProvider"])


class TestSmartCropBox(unittest.TestCase):
    def assert_box_valid(self, box, w, h):
        x0, y0, x1, y1 = box
        self.assertGreaterEqual(x0, -0.01)
        self.assertGreaterEqual(y0, -0.01)
        self.assertLessEqual(x1, w + 0.01)
        self.assertLessEqual(y1, h + 0.01)
        self.assertAlmostEqual((x1 - x0) / (y1 - y0), 9 / 16, places=3)

    def assert_in_safe_band(self, info):
        self.assertTrue(info["safe_zone_ok"])
        self.assertGreaterEqual(info["face_center_y_frac"], fg.SAFE_TOP)
        self.assertLessEqual(info["face_center_y_frac"], fg.SAFE_BOTTOM)
        self.assertGreaterEqual(info["face_top_y_frac"], fg.FOREHEAD_MARGIN - 0.001)
        self.assertLessEqual(info["face_bottom_y_frac"], fg.SAFE_BOTTOM + 0.001)

    def test_wide_image_face_upper(self):
        box, info = fg.smart_crop_box(1920, 1080, [(900, 300, 1020, 450)])
        self.assert_box_valid(box, 1920, 1080)
        self.assert_in_safe_band(info)
        self.assertFalse(info["zoomed"])

    def test_tall_portrait(self):
        box, info = fg.smart_crop_box(828, 1224, [(300, 180, 500, 420)])
        self.assert_box_valid(box, 828, 1224)
        self.assert_in_safe_band(info)

    def test_face_hard_against_top_zooms(self):
        box, info = fg.smart_crop_box(1000, 2000, [(400, 20, 600, 220)])
        self.assert_box_valid(box, 1000, 2000)
        self.assert_in_safe_band(info)
        self.assertTrue(info["zoomed"])

    def test_face_in_caption_zone_lifted(self):
        # already 9:16, face low where Shorts captions/UI sit
        box, info = fg.smart_crop_box(1080, 1920, [(440, 1500, 640, 1720)])
        self.assert_box_valid(box, 1080, 1920)
        self.assert_in_safe_band(info)
        self.assertTrue(info["zoomed"])

    def test_two_faces_side_by_side_fits(self):
        box, info = fg.smart_crop_box(
            1600, 1600, [(450, 300, 650, 550), (950, 300, 1150, 550)])
        self.assert_box_valid(box, 1600, 1600)
        self.assert_in_safe_band(info)

    def test_wide_duo_cannot_fit_reports_unsafe(self):
        # face union wider than any 9:16 crop of this image allows
        box, info = fg.smart_crop_box(
            1600, 1200, [(300, 300, 500, 550), (1100, 300, 1300, 550)])
        self.assert_box_valid(box, 1600, 1200)
        self.assertFalse(info["safe_zone_ok"])

    def test_face_fills_frame_reports_unsafe(self):
        box, info = fg.smart_crop_box(600, 800, [(50, 50, 550, 750)])
        self.assert_box_valid(box, 600, 800)
        self.assertFalse(info["safe_zone_ok"])

    def test_no_faces_centered(self):
        box, info = fg.smart_crop_box(1920, 1080, [])
        self.assert_box_valid(box, 1920, 1080)
        self.assertEqual(info["faces"], 0)
        x0, y0, x1, y1 = box
        self.assertAlmostEqual((x0 + x1) / 2, 960, places=3)
        self.assertAlmostEqual(y1 - y0, 1080, places=3)

    def test_already_916_face_centered(self):
        box, info = fg.smart_crop_box(1080, 1920, [(440, 500, 640, 760)])
        self.assert_box_valid(box, 1080, 1920)
        self.assert_in_safe_band(info)
        self.assertAlmostEqual(box[3] - box[1], 1920, places=3)


class TestFeatherAndColor(unittest.TestCase):
    def test_feather_alpha_center_and_corners(self):
        alpha = fg.feather_alpha((200, 200), (50, 50, 150, 150), 20)
        self.assertEqual(alpha.dtype, np.float32)
        self.assertAlmostEqual(float(alpha[100, 100]), 1.0, places=5)
        self.assertAlmostEqual(float(alpha[0, 0]), 0.0, places=5)
        self.assertAlmostEqual(float(alpha[199, 199]), 0.0, places=5)

    def test_feather_alpha_monotonic_falloff(self):
        alpha = fg.feather_alpha((200, 200), (50, 50, 150, 150), 20)
        row = alpha[100, 100:200]
        self.assertTrue(np.all(np.diff(row) <= 1e-6))

    def test_color_transfer_strength_zero_is_identity(self):
        img = np.random.default_rng(0).normal(100, 20, (10, 10, 3))
        out = fg.color_transfer(img, [100] * 3, [20] * 3,
                                [150] * 3, [10] * 3, strength=0)
        np.testing.assert_allclose(out, img, rtol=1e-5)

    def test_color_transfer_full_matches_target_stats(self):
        rng = np.random.default_rng(1)
        img = rng.normal(0, 1, (200, 200, 3)).astype(np.float32)
        img = img * np.array([10, 20, 30]) + np.array([50, 100, 150])
        out = fg.color_transfer(img, img.reshape(-1, 3).mean(axis=0),
                                img.reshape(-1, 3).std(axis=0),
                                [80, 90, 100], [15, 15, 15], strength=1.0)
        np.testing.assert_allclose(out.reshape(-1, 3).mean(axis=0),
                                   [80, 90, 100], atol=0.5)
        np.testing.assert_allclose(out.reshape(-1, 3).std(axis=0),
                                   [15, 15, 15], atol=0.5)

    def test_blend_boundary_outside_unchanged_core_matched(self):
        # original frame: warm gray; swapped face: too-bright patch
        before = np.full((300, 300, 3), 120, np.uint8)
        after = before.copy()
        after[80:220, 80:220] = 200
        out = fg.blend_swap_boundary(before, after, (80, 80, 220, 220),
                                     strength=0.5)
        self.assertEqual(out.shape, before.shape)
        self.assertEqual(out.dtype, np.uint8)
        # far outside the feather: original pixels untouched
        self.assertTrue(np.all(out[:30, :30] == 120))
        # core pulled from 200 toward the ring's 120 (halfway transfer
        # of a flat patch: mean 200 -> 160)
        self.assertLess(abs(int(out[150, 150, 0]) - 160), 3)
        # boundary band is a gradient, not a step
        band = out[150, 55:85, 0].astype(int)
        self.assertTrue(np.all(np.diff(band) >= -1))
        self.assertGreater(band[-1] - band[0], 10)


if __name__ == "__main__":
    unittest.main()
