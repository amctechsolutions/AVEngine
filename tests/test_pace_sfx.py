"""Tests for the pace (motion + punch-in reframes) and SFX layers in finishing.py.

Run:  python3 -m pytest -q tests/test_pace_sfx.py      (or: python3 -m unittest tests.test_pace_sfx)
Synthetic lavfi clips/audio in a temp dir only; the SFX library is built into the temp dir, never ~/faceless_content.
"""
import json, re, shutil, subprocess, sys, tempfile, unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import finishing as fin  # noqa: E402

FF = shutil.which("ffmpeg") or str(Path.home() / "bin" / "ffmpeg")

# audio_graph() output captured BEFORE the SFX change: with sfx=None it must stay byte-identical.
SNAP_NOMUSIC = ("[0:a]acompressor=threshold=0.1:ratio=4:attack=5:release=100:makeup=2,"
                "alimiter=limit=0.5:attack=2:release=50:level=false[mx]")
SNAP_MUSIC = ("[0:a]acompressor=threshold=0.1:ratio=4:attack=5:release=100:makeup=2,alimiter=limit=0.5:attack=2:release=50:"
              "level=false,asplit=2[vo][vsc];[1:a]atrim=0:30.000,asetpts=N/SR/TB,volume=-17.0dB,afade=t=in:d=0.8,"
              "afade=t=out:st=28.500:d=1.5[m0];[m0][vsc]sidechaincompress=threshold=0.015:ratio=8:attack=20:release=400:"
              "makeup=1[md];[vo][md]amix=inputs=2:duration=first:normalize=0[mx]")
SNAP_CLASSIC = "[2:a]volume=0.035[d];[1:a][d]amix=inputs=2:duration=first[a]"


def vinfo(path):
    err = subprocess.run([FF, "-hide_banner", "-i", str(path), "-map", "0:v", "-f", "null", "-"],
                         capture_output=True, text=True).stderr
    v = re.search(r"Video: \w+[^\n]*?, (yuv\w+)[^\n]*?, (\d+)x(\d+)[^\n]*?([\d.]+) fps", err)
    frames = int(re.findall(r"frame=\s*(\d+)", err)[-1])
    return {"pix": v.group(1), "w": int(v.group(2)), "h": int(v.group(3)), "fps": float(v.group(4)), "frames": frames}


class PaceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="pace_test_"))
        cls.clips = {}
        for name, d in (("short", 1.5), ("long", 4.3)):  # make_clip-like: 1080x1920 30 fps yuv420p
            p = cls.tmp / f"{name}.mp4"
            subprocess.run([FF, "-y", "-f", "lavfi", "-i", f"testsrc2=s=1080x1920:r=30:d={d}", "-c:v", "libx264",
                            "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(p)], check=True, capture_output=True)
            cls.clips[name] = p

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_off_is_untouched(self):
        out = self.tmp / "off.mp4"
        p, times = fin.pace_clip(self.clips["long"], out, FF, "off")
        self.assertEqual(p, self.clips["long"])
        self.assertEqual(times, [])
        self.assertFalse(out.exists())  # no re-encode, no filter at all

    def test_styles_keep_frames_size_fps(self):
        src = vinfo(self.clips["long"])
        for style in ("calm", "fast"):
            out = self.tmp / f"{style}.mp4"
            p, times = fin.pace_clip(self.clips["long"], out, FF, style, seed=1, tail=0.3)
            got = vinfo(p)
            self.assertEqual(got["frames"], src["frames"], style)
            self.assertEqual((got["w"], got["h"], got["pix"]), (1080, 1920, "yuv420p"))
            self.assertAlmostEqual(got["fps"], 30.0, places=2)
            self.assertTrue(times, f"{style}: a 4.3 s scene should get at least one reframe")

    def test_pull_out_survives_frames_past_planned_end(self):
        # make_clip cuts with -t %.2f, so a clip can hold a frame more than planned; z must stay >= 1 there (EINVAL before)
        for seed in (0, 1):
            vf, _ = fin.pace_filter(4.0, "calm", seed=seed, tail=0.3)
            r = subprocess.run([FF, "-v", "error", "-i", str(self.clips["long"]), "-vf", vf, "-f", "null", "-"],
                               capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr[-300:])

    def test_short_scene_gets_no_reframes(self):
        _, times = fin.pace_clip(self.clips["short"], self.tmp / "s.mp4", FF, "fast")
        self.assertEqual(times, [])

    def test_reframes_avoid_edges_and_crossfade(self):
        for style in ("calm", "fast"):
            for vis in (2.3, 3.5, 5.0, 8.4):
                times, segs = fin.pace_plan(vis, style)
                self.assertEqual(len(segs), len(times) + 1)
                self.assertEqual(segs[0], (1.0, 0.0))  # starts wide, so the incoming crossfade matches
                for t in times:
                    self.assertGreaterEqual(t, fin.PACE_EDGE)
                    self.assertLessEqual(t, vis - fin.PACE_EDGE)
                for z, off in segs:
                    self.assertLessEqual(abs(off), 0.5 - 0.5 / z + 1e-9)  # window stays inside the frame
        self.assertGreater(len(fin.pace_plan(8.4, "fast")[0]), len(fin.pace_plan(8.4, "calm")[0]))


class SfxTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="sfx_test_"))
        cls.lib = fin.build_sfx_library(FF, folder=cls.tmp)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_audio_graph_unchanged_without_sfx(self):
        self.assertEqual(fin.audio_graph("0:a", 30.0)[0], SNAP_NOMUSIC)
        self.assertEqual(fin.audio_graph("0:a", 30.0, music="1:a")[0], SNAP_MUSIC)
        self.assertEqual(fin.audio_graph("1:a", 30.0, mode="classic", hum="2:a")[0], SNAP_CLASSIC)
        self.assertEqual(fin.audio_graph("0:a", 30.0, sfx=[])[0], SNAP_NOMUSIC)

    def test_library(self):
        meta = json.loads((self.tmp / "library.json").read_text())
        self.assertEqual({e["name"] for e in meta}, {"whoosh", "hit", "riser", "pop"})
        for e in meta:
            self.assertTrue((self.tmp / e["file"]).exists())
            self.assertEqual(e["license"], "generated in-house (ffmpeg synthesis)")
            self.assertAlmostEqual(e["peak"], fin.SFX_PEAK_DB, delta=0.3)
            self.assertAlmostEqual(e["duration"], fin.SFX_RECIPES[e["name"]][0], delta=0.03)

    def test_plan_times(self):
        starts = [0.0, 3.0, 6.5, 10.0, 14.0]
        words = [{"text": "in", "start": 1.0}, {"text": "1862,", "start": 7.0}, {"text": "120", "start": 7.4},
                 {"text": "160", "start": 9.0}]
        calm = fin.sfx_plan(starts, 18.0, "calm", reveal=5, words=words, cut_offset=0.15)
        wh = [e["t"] for e in calm if e["name"] == "whoosh"]
        self.assertEqual(wh, [round(3.0 + 0.15 - 0.35, 3), round(10.0 + 0.15 - 0.35, 3)])  # every 2nd cut only
        self.assertEqual([e["t"] for e in calm if e["name"] == "hit"], [14.15])
        self.assertFalse([e for e in calm if e["name"] in ("pop", "riser")])
        fast = fin.sfx_plan(starts, 18.0, "fast", reveal=5, words=words, cut_offset=0.15)
        self.assertEqual(len([e for e in fast if e["name"] == "whoosh"]), 3)  # every cut except the reveal's
        riser = [e for e in fast if e["name"] == "riser"][0]
        self.assertAlmostEqual(riser["t"] + fin.SFX_ANCHOR["riser"], 14.15, places=3)  # riser ends on the hit
        self.assertEqual([e["t"] for e in fast if e["name"] == "pop"], [7.0, 9.0])  # numbers, >= 1 s apart
        self.assertEqual([e["t"] for e in fin.sfx_plan([0.0, 0.1], 5.0, "fast")], [0.0])  # clamped at 0

    def test_graph_places_events(self):
        ev = [{"name": "whoosh", "t": 2.8, "gain_db": -22.0}, {"name": "hit", "t": 10.15, "gain_db": -19.0}]
        args, tagged = fin.sfx_input_args(ev, 1, folder=self.tmp)
        self.assertEqual(args, ["-i", str(self.tmp / "whoosh.wav"), "-i", str(self.tmp / "hit.wav")])
        g, lab = fin.audio_graph("0:a", 20.0, sfx=tagged)
        self.assertEqual(lab, "mx")
        self.assertIn("[1:a]aformat=sample_rates=48000:channel_layouts=stereo,volume=-22.0dB,adelay=delays=2800:all=1", g)
        self.assertIn("[2:a]aformat=sample_rates=48000:channel_layouts=stereo,volume=-19.0dB,adelay=delays=10150:all=1", g)
        self.assertTrue(g.startswith(SNAP_NOMUSIC[:-4] + "[mx0]"))

    def test_mixed_sample_is_mastered(self):
        total = 12.0
        voice = ("anoisesrc=c=pink:a=0.3:d=12:r=48000,bandpass=f=700:width_type=o:w=2,"
                 "volume='0.4+0.6*gt(sin(2*PI*2.3*t),0)':eval=frame")  # speech-like on/off pink noise
        ev = fin.sfx_plan([0.0, 3.0, 6.0, 9.0], total, "fast", reveal=4, cut_offset=0.15)
        s_args, tagged = fin.sfx_input_args(ev, 1, folder=self.tmp)
        g, lab = fin.audio_graph("0:a", total, sfx=tagged)
        wav, _ = fin.master_audio(FF, ["-f", "lavfi", "-i", voice, *s_args], g, lab, total, self.tmp)
        err = subprocess.run([FF, "-hide_banner", "-nostats", "-i", str(wav), "-af", "ebur128=peak=true", "-f", "null", "-"],
                             capture_output=True, text=True).stderr
        summ = err[err.rfind("Summary:"):]
        i = float(re.search(r"I:\s+(-?[\d.]+) LUFS", summ).group(1))
        tp = float(re.search(r"Peak:\s+(-?[\d.]+) dBFS", summ).group(1))
        self.assertLessEqual(abs(i + 14.0), 1.0, f"integrated {i} LUFS")
        self.assertLessEqual(tp, -1.0, f"true peak {tp} dBFS")
        self.assertIn("48000 Hz", subprocess.run([FF, "-hide_banner", "-i", str(wav)], capture_output=True, text=True).stderr)


class FinalEncodeTests(unittest.TestCase):
    def test_final_args(self):
        a = fin.final_video_args()
        for k, v in (("-profile:v", "high"), ("-pix_fmt", "yuv420p"), ("-movflags", "+faststart"), ("-b:v", "10M")):
            self.assertEqual(a[a.index(k) + 1], v)


if __name__ == "__main__":
    unittest.main()
