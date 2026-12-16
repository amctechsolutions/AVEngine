"""Tests for motion_graphics.py (templates, validation, safe zones, exact clip format).

Run:  python3 -m pytest -q tests/test_motion_graphics.py      (or: python3 -m unittest tests.test_motion_graphics)
Renders short clips (1.5 s) into a temp dir; synthetic backgrounds come from ffmpeg lavfi. No network, no repo writes.
"""
import re, subprocess, sys, tempfile, unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import motion_graphics as mg  # noqa: E402

FF = mg.FF
GOOD = {
    "number": {"type": "number", "value": 274, "unit": "moons", "label": "Saturn", "note": "as of 2025"},
    "compare": {"type": "compare", "title": "Density", "unit": "g/cm³",
                "items": [{"label": "Saturn", "value": 0.69}, {"label": "Water", "value": 1.0}]},
    "label": {"type": "label", "text": "Acid crater lake", "sub": "pH around 0.5", "x": 0.5, "y": 0.75},
    "map_pin": {"type": "map_pin", "name": "Kawah Ijen", "sub": "Java, Indonesia", "x": 0.6, "y": 0.45},
    "timeline": {"type": "timeline", "title": "Missions to Europa",
                 "points": [{"date": 1979, "text": "Voyager flybys"}, {"date": 1995, "text": "Galileo reaches Jupiter"},
                            {"date": 2022, "text": "Juno flies past Europa"}, {"date": 2024, "text": "Clipper launches"},
                            {"date": 2030, "text": "Clipper arrives"}]},
}


def probe(path):
    """(width, height, fps, pix_fmt, has_audio, decoded_frames) via ffmpeg only (no ffprobe on this Mac)."""
    err = subprocess.run([FF, "-hide_banner", "-i", str(path)], capture_output=True, text=True).stderr
    m = re.search(r"Video: \w+.*?, (\w+)(?:\(.*?\))?, (\d+)x(\d+).*?, ([\d.]+) fps", err)
    assert m, err
    dec = subprocess.run([FF, "-hide_banner", "-nostats", "-i", str(path), "-map", "0:v", "-f", "null", "-",
                          "-progress", "pipe:1"], capture_output=True, text=True).stdout
    frames = int(re.findall(r"frame=(\d+)", dec)[-1])
    d = re.search(r"Duration: (\d+):(\d+):([\d.]+)", err)
    dur = int(d.group(1)) * 3600 + int(d.group(2)) * 60 + float(d.group(3))
    return int(m.group(2)), int(m.group(3)), float(m.group(4)), m.group(1), "Audio:" in err, frames, dur


class TestRender(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name)
        cls.img = cls.dir / "bg.png"
        cls.vid = cls.dir / "bg.mp4"
        subprocess.run([FF, "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=1280x720", "-frames:v", "1",
                        str(cls.img)], check=True)
        subprocess.run([FF, "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=640x360:r=25:d=0.8",
                        "-c:v", "libx264", "-preset", "ultrafast", str(cls.vid)], check=True)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def check(self, out, dur):
        w, h, fps, pix, audio, frames, header = probe(out)
        self.assertEqual((w, h), (1080, 1920))
        self.assertEqual(fps, 30.0)
        self.assertEqual(pix, "yuv420p")
        self.assertFalse(audio)
        self.assertEqual(frames, max(round(dur * 30), 1))
        self.assertAlmostEqual(header, max(round(dur * 30), 1) / 30, delta=0.011)   # what finishing.probe_duration reads

    def test_every_template_gradient(self):
        for t, g in GOOD.items():
            with self.subTest(t):
                out = mg.render(g, 1.5, self.dir / f"{t}.mp4")
                self.check(out, 1.5)

    def test_non_round_duration(self):
        self.check(mg.render(GOOD["number"], 1.53, self.dir / "n153.mp4"), 1.53)

    def test_image_background(self):
        self.check(mg.render(GOOD["map_pin"], 1.5, self.dir / "pin_img.mp4", self.img), 1.5)

    def test_video_background_shorter_than_clip_loops(self):
        self.check(mg.render(GOOD["compare"], 1.5, self.dir / "cmp_vid.mp4", self.vid), 1.5)

    def test_gradient_moves(self):
        """No background -> brand gradient with subtle motion: first vs last frame differ once grain is averaged out."""
        out = mg.render({"type": "number", "value": 7}, 3.0, self.dir / "grad.mp4")
        def small(n):
            return subprocess.run([FF, "-v", "error", "-i", str(out), "-vf", f"select=eq(n\\,{n}),scale=27:48:flags=area",
                                   "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "gray", "-"], capture_output=True).stdout
        a, b = small(0)[27 * 30:], small(89)[27 * 30:]          # below the card
        self.assertGreater(sum(abs(x - y) for x, y in zip(a, b)) / len(a), 1.0)

    def test_missing_background(self):
        with self.assertRaises(FileNotFoundError):
            mg.render(GOOD["label"], 1.0, self.dir / "x.mp4", self.dir / "nope.mp4")


BAD = [
    ("not a dict", "must be a dict"),
    ({"type": "pie"}, "'type' must be one of"),
    ({"type": "number"}, "'value' is required"),
    ({"type": "number", "value": "274"}, "'value' is required and must be a number"),
    ({"type": "number", "value": 274, "colour": "red"}, "unknown field"),
    ({"type": "number", "value": 1, "decimals": 9}, "'decimals'"),
    ({"type": "number", "value": float("nan")}, "must be a number"),
    ({"type": "compare", "items": [{"label": "A", "value": 1}]}, "2 or 3 bars"),
    ({"type": "compare", "items": [{"label": "A", "value": 1}, {"label": "B", "value": 0}]}, "items[1]: 'value' must be a number > 0"),
    ({"type": "compare", "items": [{"label": "A", "value": 1}, {"value": 2}]}, "items[1]: 'label' is required"),
    ({"type": "compare", "items": [{"label": "A", "value": 1}, {"label": "B", "value": 2, "color": "blue"}]}, "'color'"),
    ({"type": "label", "text": "Lake", "x": 0.5}, "'y' must be a number between 0 and 1"),
    ({"type": "label", "text": "Lake", "x": 540, "y": 0.5}, "'x' must be a number between 0 and 1"),
    ({"type": "label", "x": 0.5, "y": 0.5}, "'text' is required"),
    ({"type": "label", "text": "x" * 61, "x": 0.5, "y": 0.5}, "max 60"),
    ({"type": "map_pin", "name": "  ", "x": 0.5, "y": 0.5}, "'name' must be a non-empty string"),
    ({"type": "timeline", "points": [{"date": 1979, "text": "a"}]}, "2 to 5 points"),
    ({"type": "timeline", "points": [{"date": 1979, "text": "a"}] * 6}, "2 to 5 points"),
    ({"type": "timeline", "points": [{"date": 1979, "text": "a"}, {"date": 1980}]}, "points[1]: 'text' is required"),
]


class TestValidation(unittest.TestCase):
    def test_bad_inputs(self):
        for g, msg in BAD:
            with self.subTest(g=str(g)[:60]):
                with self.assertRaises(mg.GraphicError) as cm:
                    mg.validate(g)
                self.assertIn(msg, str(cm.exception))

    def test_error_is_valueerror(self):
        self.assertTrue(issubclass(mg.GraphicError, ValueError))

    def test_bad_duration(self):
        with self.assertRaises(mg.GraphicError):
            mg.render(GOOD["number"], 0, Path(tempfile.gettempdir()) / "never.mp4")

    def test_good_inputs_normalise(self):
        for g in GOOD.values():
            self.assertEqual(mg.validate(g)["type"], g["type"])
        self.assertEqual(mg.validate({"type": "number", "value": 0.69})["decimals"], 2)
        self.assertEqual(mg.fmt(4600000000, 0), "4,600,000,000")


# graphics that stress the layout: long text, extreme target positions, 3 bars, 2 points, huge numbers
EDGE = [
    {"type": "number", "value": 4600000000, "unit": "years", "label": "Age of the Sun", "prefix": "~"},
    {"type": "number", "value": 0.0001, "decimals": 4, "unit": "g/cm³ (near vacuum)", "label": "Thinnest air"},
    {"type": "compare", "title": "Surface gravity", "unit": "m/s²", "note": "Jupiter pulls hardest",
     "items": [{"label": "Earth", "value": 9.81}, {"label": "Mars", "value": 3.71},
               {"label": "Jupiter", "value": 24.79}]},
    {"type": "compare", "items": [{"label": "Mount Everest", "value": 8849}, {"label": "Olympus Mons", "value": 21900}]},
    {"type": "label", "text": "The hottest spot on the whole crater rim right now", "sub": "about 600 °C", "x": 0.97, "y": 0.98},
    {"type": "label", "text": "Vent", "x": 0.02, "y": 0.02},
    {"type": "label", "text": "Sulfur crust", "x": 0.5, "y": 0.45},
    {"type": "map_pin", "name": "Kawah Ijen Volcano Complex", "sub": "East Java, Indonesia", "x": 0.95, "y": 0.08},
    {"type": "map_pin", "name": "Iceland", "x": 0.05, "y": 0.92},
    {"type": "timeline", "points": [{"date": "1610", "text": "Galileo discovers Europa"},
                                    {"date": "2030", "text": "Europa Clipper arrives at Jupiter"}]},
    {"type": "timeline", "title": "Three steps", "points": [{"date": "Day 1", "text": "Ice cracks open"},
                                                           {"date": "Day 2", "text": "Water rises"},
                                                           {"date": "Day 3", "text": "It freezes again"}]},
]


def _inside(box, zone):
    _, _, x0, y0, x1, y1 = box
    zl, zt, zr, zb = zone
    return x0 >= zl - 1 and y0 >= zt - 1 and x1 <= zr + 1 and y1 <= zb + 1


class TestSafeZone(unittest.TestCase):
    def test_brand_zone_is_consistent(self):
        sz = mg.BRAND["safe_zone"]
        self.assertLessEqual(sz["right"], 1080 * 0.88 + 1)          # right ~12 % reserved
        self.assertLessEqual(sz["bottom"], 1920 * 0.78 + 1)         # bottom ~22 % reserved
        self.assertLess(sz["content_bottom"], sz["caption_band"][0])  # graphics stay above the captions

    def test_fonts_exist(self):
        for role, f in mg.BRAND["fonts"].items():
            if not role.startswith("_"):
                self.assertTrue(Path(f["file"]).exists(), f["file"])

    def test_text_and_panels_inside_zone(self):
        for g in list(GOOD.values()) + EDGE:
            for dur in (1.5, 3.0):
                with self.subTest(g=str(g)[:70], dur=dur):
                    boxes = mg.layout(g, dur)
                    drawn = [b for b in boxes if b[1] in ("text", "panel")]
                    self.assertTrue(drawn)
                    for b in drawn:
                        self.assertTrue(_inside(b, mg.ZONE), f"{b} outside {mg.ZONE}")
                        cb0, cb1 = mg.BRAND["safe_zone"]["caption_band"]
                        self.assertFalse(b[3] < cb1 and b[5] > cb0, f"{b} overlaps the caption band")

    def test_final_text_does_not_overlap(self):
        for g in list(GOOD.values()) + EDGE:
            with self.subTest(g=str(g)[:70]):
                rec = []
                mg.frame_at(g, 2.95, 3.0, rec)
                txt = [b for b in rec if b[1] == "text"]
                for i, a in enumerate(txt):
                    for b in txt[i + 1:]:
                        ov = min(a[4], b[4]) - max(a[2], b[2]) > 2 and min(a[5], b[5]) - max(a[3], b[3]) > 2
                        self.assertFalse(ov, f"{a[0]} overlaps {b[0]}: {a} {b}")

    def test_label_box_does_not_cover_target(self):
        for g in [x for x in list(GOOD.values()) + EDGE if x["type"] in ("label", "map_pin")]:
            with self.subTest(g=str(g)[:70]):
                rec = []
                mg.frame_at(g, 2.95, 3.0, rec)
                tx, ty = g["x"] * 1080, g["y"] * 1920
                for b in rec:
                    if b[0] == "box":
                        inside = b[2] <= tx <= b[4] and b[3] <= ty <= b[5]
                        self.assertFalse(inside, f"callout box {b} covers the target ({tx:.0f}, {ty:.0f})")

    def test_animation_finishes_before_crossfade_tail(self):
        for g in GOOD.values():
            for dur in (1.5, 3.0, 6.0):
                _, anim = mg.timing(mg.validate(g), dur)
                self.assertLessEqual(anim, dur - mg.TM["tail_guard"] + 1e-6)


if __name__ == "__main__":
    unittest.main()
