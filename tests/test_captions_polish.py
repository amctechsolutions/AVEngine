#!/usr/bin/env python3
"""Unit + end-to-end tests for the finishing tools (stdlib unittest).

pytest is not installed in this environment, so these run on unittest:
  python3 -m unittest discover -s tests -v
Everything is synthetic (ffmpeg tones/testsrc) — zero external API calls.
"""
import json, shutil, subprocess, sys, tempfile, unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
import captions_polish as cp
import hook_finisher as hf

HERE = Path(__file__).parent.parent


def ffmpeg(*args):
    subprocess.run(["ffmpeg", "-y", "-v", "error", *args],
                   check=True, capture_output=True, text=True)


def words_fixture(first_start=0.2):
    """Two sentences, unit tokens, 13 words total."""
    texts = ["This", "signal", "crosses", "in", "40", "µs", "flat.",
             "That", "is", "99%", "faster", "for", "$5", "total!"]
    words, t = [], first_start
    for text in texts:
        words.append({"word": text, "start": round(t, 2), "end": round(t + 0.22, 2)})
        t += 0.25
    return words


class TestCaptions(unittest.TestCase):
    def test_cards_max_words_and_no_sentence_join(self):
        words = cp.parse_words(words_fixture())
        cards = cp.build_cards(words, max_words=5)
        self.assertTrue(all(c["words"] <= 5 for c in cards))
        # No card mixes sentence 0 and sentence 1 words.
        for c in cards:
            self.assertIn(c["sentence"], (0, 1))
        # Sentence 0 has 7 words -> balanced 4+3, never 5+2 or 5+1.
        s0 = [c["words"] for c in cards if c["sentence"] == 0]
        self.assertEqual(s0, [4, 3])
        # First card of sentence 1 starts after sentence 0's last word ends.
        s1_first = next(c for c in cards if c["sentence"] == 1)
        self.assertGreaterEqual(s1_first["start"], words[6]["end"])

    def test_units_preserved_verbatim(self):
        words = cp.parse_words(words_fixture())
        cards = cp.build_cards(words, max_words=5)
        srt, ass = cp.render_srt(cards), cp.render_ass(cards)
        for token in ("µs", "99%", "$5"):
            self.assertIn(token, srt)
            self.assertIn(token, ass)
        self.assertNotIn("Μ", srt)   # µ never uppercased to capital mu
        self.assertNotIn("Μ", ass)

    def test_hook_late_flagged(self):
        words = cp.parse_words(words_fixture(first_start=3.2))
        hook = cp.check_hook(words, cp.split_sentences(words), 2.5)
        self.assertTrue(hook["hook_late"])
        self.assertTrue(any("HOOK LATE" in w for w in hook["warnings"]))

    def test_hook_ok_when_tight(self):
        words = cp.parse_words(words_fixture(first_start=0.2))
        hook = cp.check_hook(words, cp.split_sentences(words), 2.5)
        self.assertFalse(hook["hook_late"])
        self.assertFalse(hook["hook_too_long"])   # 7 words * 0.25s = 1.72s
        self.assertEqual(hook["warnings"], [])

    def test_polish_writes_files(self):
        with tempfile.TemporaryDirectory() as td:
            report = cp.polish(cp.parse_words(words_fixture()),
                               str(Path(td) / "caps"))
            self.assertTrue(report["ok"])
            self.assertTrue(Path(report["srt"]).exists())
            self.assertTrue(Path(report["ass"]).exists())
            self.assertIn("µs", Path(report["srt"]).read_text(encoding="utf-8"))


class TestCaptionsExportFallback(unittest.TestCase):
    """Verify captions_export.export() falls back to captions_polish on classic-caption renders."""

    def test_export_uses_word_timestamps_when_no_ass(self):
        import captions_export as ce
        words = [
            {"word": "GPS", "start": 0.0, "end": 0.4},
            {"word": "gains", "start": 0.4, "end": 0.8},
            {"word": "38", "start": 0.8, "end": 1.1},
            {"word": "µs.", "start": 1.1, "end": 1.6},
            {"word": "That's", "start": 1.8, "end": 2.2},
            {"word": "99%", "start": 2.2, "end": 2.6},
            {"word": "for", "start": 2.6, "end": 2.9},
            {"word": "$5.", "start": 2.9, "end": 3.4},
        ]
        with tempfile.TemporaryDirectory() as td:
            folder = Path(td)
            (folder / "word_timestamps.json").write_text(json.dumps(words), encoding="utf-8")
            code, msg = ce.export(folder)
            self.assertEqual(code, 0, msg)
            srt_path = folder / "captions.srt"
            self.assertTrue(srt_path.is_file())
            srt = srt_path.read_text(encoding="utf-8")
            for tok in ("µs", "99%", "$5"):
                self.assertIn(tok, srt)
            self.assertIn("-->", srt)


class TestSfx(unittest.TestCase):
    def test_make_sfx(self):
        with tempfile.TemporaryDirectory() as td:
            made = hf.make_sfx(td)
            self.assertEqual(sorted(made), ["impact", "pop", "riser", "whoosh"])
            for name, info in made.items():
                self.assertTrue(Path(info["path"]).exists(), name)
                self.assertGreater(info["duration_s"], 0.05, name)
                self.assertAlmostEqual(info["peak_dbfs"], hf.SFX_PEAK_DBFS, delta=0.6)


class TestFinishEndToEnd(unittest.TestCase):
    """Synthetic 6s Short: voice tone + music tone + two SFX cues."""

    @classmethod
    def setUpClass(cls):
        cls.td = tempfile.TemporaryDirectory()
        td = Path(cls.td.name)
        cls.video = td / "in.mp4"
        # 720x1280 (not 1080x1920) to exercise scale/pad.
        ffmpeg("-f", "lavfi", "-i", "testsrc2=size=720x1280:rate=30:duration=6",
               "-f", "lavfi", "-i", "sine=frequency=330:sample_rate=48000:duration=6",
               "-map", "0:v", "-map", "1:a", "-c:v", "libx264", "-preset", "veryfast",
               "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", str(cls.video))
        cls.voice = td / "voice.wav"
        ffmpeg("-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=6",
               "-af", "volume=0.4", "-ac", "2", "-c:a", "pcm_s16le", str(cls.voice))
        cls.music = td / "music.wav"
        ffmpeg("-f", "lavfi", "-i", "sine=frequency=220:sample_rate=48000:duration=6",
               "-af", "volume=0.25", "-ac", "2", "-c:a", "pcm_s16le", str(cls.music))
        cls.sfx_dir = td / "sfx"
        hf.make_sfx(cls.sfx_dir)
        cls.cues = td / "cues.json"
        cls.cues.write_text(json.dumps([
            {"time": 1.0, "sfx": "whoosh"},
            {"time": 3.0, "sfx": "pop", "gain_db": -16},
            {"time": 99.0, "sfx": "impact"},      # past end: skipped
        ]), encoding="utf-8")
        cls.out = td / "final.mp4"
        r = subprocess.run(
            [sys.executable, str(HERE / "hook_finisher.py"), "finish",
             "--video", str(cls.video), "--out", str(cls.out),
             "--voiceover", str(cls.voice), "--music", str(cls.music),
             "--cues", str(cls.cues), "--sfx-dir", str(cls.sfx_dir),
             "--preset", "veryfast"],
            capture_output=True, text=True)
        cls.cli_stdout, cls.cli_stderr, cls.cli_rc = r.stdout, r.stderr, r.returncode
        cls.report = json.loads(r.stdout) if r.stdout.strip() else {}

    @classmethod
    def tearDownClass(cls):
        cls.td.cleanup()

    def test_cli_ok_and_report_on_stdout(self):
        self.assertEqual(self.cli_rc, 0, self.cli_stderr[-2000:])
        self.assertTrue(self.report["ok"], self.report)
        self.assertEqual(len(self.report["cues_applied"]), 2)  # 99s cue skipped

    def test_output_specs(self):
        self.assertTrue(self.out.exists())
        info = hf.verify_output(self.out)
        self.assertEqual((info["width"], info["height"]), (1080, 1920))
        self.assertEqual(info["sample_rate"], 48000)
        self.assertEqual(info["channels"], 2)
        self.assertAlmostEqual(info["duration_s"], 6.0, delta=0.35)

    def test_loudness_and_true_peak(self):
        info = hf.verify_output(self.out)
        self.assertAlmostEqual(info["measured_lufs"], -14.0, delta=1.0)
        self.assertLessEqual(info["true_peak_dbtp"], -1.5)


if __name__ == "__main__":
    unittest.main()
