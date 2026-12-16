"""VIDEO-BREAKDOWN-12: scene parsing, breakdown.json schema, and the copy check on "Make my version". No network, no models."""
import json
import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import breakdown as bk  # noqa: E402

SHOWINFO = """[Parsed_showinfo_1 @ 0x7f] n:   0 pts:  51200 pts_time:2.0     duration:512
[Parsed_showinfo_1 @ 0x7f] n:   1 pts: 120000 pts_time:4.6875  duration:512
[Parsed_showinfo_1 @ 0x7f] n:   2 pts: 122000 pts_time:4.8     duration:512
[Parsed_showinfo_1 @ 0x7f] n:   3 pts: 230000 pts_time:9.1     duration:512
"""
FFI = "Input #0, mov,mp4\n  Duration: 00:00:12.48, start: 0.000000, bitrate: 900 kb/s\n"
EBUR = """[Parsed_ebur128_0 @ 0x7f] t: 1.2  M: -20.1 S: -120.7  I: -19.0 LUFS
[Parsed_ebur128_0 @ 0x7f] Summary:

  Integrated loudness:
    I:         -14.3 LUFS
    Threshold: -24.6 LUFS

  Loudness range:
    LRA:         5.2 LU
"""


def test_parse_duration_and_scene_times():
    assert bk.parse_duration(FFI) == 12.48
    assert bk.parse_duration("no duration here") is None
    assert bk.parse_scene_times(SHOWINFO) == [2.0, 4.69, 4.8, 9.1]
    assert bk.parse_scene_times("") == []


def test_parse_loudness_uses_summary_not_running_values():
    assert bk.parse_loudness(EBUR) == {"integrated_lufs": -14.3, "range_lu": 5.2}
    assert bk.parse_loudness("") == {"integrated_lufs": None, "range_lu": None}


def test_shots_from_cuts_merges_flashes_and_covers_whole_video():
    shots = bk.shots_from_cuts([2.0, 4.69, 4.8, 9.1], 12.48)
    assert [(s["start"], s["end"]) for s in shots] == [(0.0, 2.0), (2.0, 4.8), (4.8, 9.1), (9.1, 12.48)]
    assert [s["n"] for s in shots] == [1, 2, 3, 4]
    assert bk.shots_from_cuts([], 5.0) == [{"start": 0.0, "end": 5.0, "n": 1}]
    first_flash = bk.shots_from_cuts([0.2, 3.0], 6.0)            # flash at the start joins the next shot
    assert [(s["start"], s["end"]) for s in first_flash] == [(0.0, 3.0), (3.0, 6.0)]
    assert bk.shots_from_cuts([7.0, -1.0], 5.0)[-1]["end"] == 5.0  # cuts outside the video are ignored


def test_pick_frames_spreads_and_keeps_ends():
    assert bk.pick_frames(5, 12) == [0, 1, 2, 3, 4]
    picked = bk.pick_frames(30, 6)
    assert picked[0] == 0 and picked[-1] == 29 and len(picked) == 6
    assert bk.pick_frames(30, 1) == [0]


def test_words_in_and_speech_coverage():
    segs = [{"start": 0.0, "end": 2.0, "text": "one"}, {"start": 1.5, "end": 4.0, "text": "two"}, {"start": 8.0, "end": 9.0, "text": "three"}]
    assert bk.words_in(segs, 0.0, 2.0) == "one"
    assert bk.words_in(segs, 2.0, 10.0) == "two three"
    assert bk.speech_coverage(segs, 10.0) == 0.5                 # 0-4 and 8-9, overlaps merged
    assert bk.speech_coverage([], 10.0) == 0.0
    assert bk.speech_coverage(segs, 0) is None


def test_copy_check_catches_any_four_word_run():
    src = "Taipei 101 has a giant steel ball that sways to cancel the wind"
    assert bk.copied_from("A giant steel ball that sways inside the tower", src) == "a giant steel ball"
    assert bk.copied_from("Engineers hung a huge pendulum near the top floors", src) is None
    assert bk.copied_from("Giant, steel; BALL that!", src) == "giant steel ball that"     # punctuation/case do not hide copying
    assert bk.copied_from("steel ball", src) is None                                      # shorter than 4 words


def test_beat_plan_merges_same_beats_and_keeps_counts():
    bd = {"transcript": [
        {"start": 0, "end": 2, "text": "Stop scrolling right now", "beat": "hook"},
        {"start": 2, "end": 5, "text": "This kettle boils in one minute", "beat": "fact"},
        {"start": 5, "end": 7, "text": "and it is quiet", "beat": "fact"},
        {"start": 7, "end": 9, "text": "Tap the link", "beat": "cta"}]}
    assert bk.beat_plan(bd) == [{"beat": "hook", "words": 4, "seconds": 2},
                                {"beat": "fact", "words": 10, "seconds": 5},
                                {"beat": "cta", "words": 3, "seconds": 2}]


def test_label_beats_falls_back_to_heuristic_on_bad_model_answer():
    segs = [{"text": "a"}, {"text": "b"}, {"text": "c"}]
    with mock.patch.object(bk, "ollama", return_value={"beats": ["hook", "nonsense", "cta"]}) as m:
        beats, how = bk.label_beats(segs)
    assert beats == ["hook", "fact", "cta"] and how.startswith("heuristic") and m.call_count == 2
    with mock.patch.object(bk, "ollama", side_effect=[{"beats": ["hook", "cta"]}, {"beats": ["hook", "fact", "cta"]}]) as m:
        beats, how = bk.label_beats(segs)
    assert beats == ["hook", "fact", "cta"] and how == "local:scriptwriter"
    assert "exactly 3 lines" in m.call_args_list[1][0][1]          # the retry says what was wrong
    with mock.patch.object(bk, "ollama", return_value={"beats": ["hook", "twist", "loop"]}) as m:
        beats, how = bk.label_beats(segs)
    assert beats == ["hook", "twist", "loop"] and how == "local:scriptwriter"
    assert m.call_args[0][0] == "scriptwriter"                    # normal model, never the uncensored one


def _fake_analyze_env(tmp_path, monkeypatch, vision_calls):
    import get_script as gs
    video = tmp_path / "clip.mp4"
    video.write_bytes(b"x")
    segs = [{"start": 0.0, "end": 2.5, "text": "You will not believe this"},
            {"start": 2.5, "end": 8.0, "text": "The tower hides a giant ball"},
            {"start": 8.0, "end": 12.0, "text": "Comment what you think"}]
    monkeypatch.setattr(bk, "OUT_ROOT", tmp_path / "breakdowns")
    monkeypatch.setattr(gs, "fetch", lambda src, work, cookies=None: ({"title": "Clip Test", "source_file": str(video)}, None, video))
    monkeypatch.setattr(gs, "transcribe", lambda audio, model="small": (segs, "en", 12.48))
    monkeypatch.setattr(bk, "download_video", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no download for files")))

    def fake_ff(args, timeout=900):
        if "-af" in args:
            return 0, EBUR
        if "-vf" in args and any("showinfo" in a for a in args):
            return 0, SHOWINFO
        if "-frames:v" in args:
            Path(args[-1]).write_bytes(b"jpg")
            return 0, ""
        return 1, FFI
    monkeypatch.setattr(bk, "run_ff", fake_ff)

    def fake_ollama(model, prompt, images=None, **kw):
        if images:
            vision_calls.append(kw.get("keep_alive"))
            return {"shows": "a tower", "shot": "wide", "onscreen_text": "WAIT", "caption_style": "white bold"}
        return {"beats": ["hook", "fact", "cta"]}
    monkeypatch.setattr(bk, "ollama", fake_ollama)


def test_analyze_writes_schema_without_upload(tmp_path, monkeypatch):
    calls = []
    _fake_analyze_env(tmp_path, monkeypatch, calls)
    out = bk.analyze("clip.mp4", max_frames=2)
    bd = json.loads(Path(out).read_text())
    assert bd["schema"] == "breakdown/1" and bd["slug"] == "clip_test"
    for key in ("source", "duration", "engines", "summary", "hook", "structure", "shots", "captions", "audio", "transcript", "note"):
        assert key in bd, key
    assert bd["engines"]["uploaded_anywhere"] is False and bd["engines"]["shots"] == "local:qwen2.5vl:3b"
    assert bd["engines"]["transcript"] == "whisper:small" and bd["engines"]["structure"] == "local:scriptwriter"
    assert len(bd["shots"]) == 4 and bd["duration"] == 12.48
    described = [s for s in bd["shots"] if s["shows"]]
    assert [s["n"] for s in described] == [1, 4]                  # capped at 2, first and last
    assert all("not described" in s["note"] for s in bd["shots"] if not s["shows"])
    assert calls == ["5m", 0]                                      # vision model unloaded after the last frame
    assert all((Path(out).parent / s["keyframe"]).is_file() for s in bd["shots"])
    assert [b["beat"] for b in bd["structure"]] == ["hook", "fact", "cta"]
    assert bd["hook"]["text"] == "You will not believe this The tower hides a giant ball"   # lines starting in the first 3 s
    assert bd["hook"]["shots"] == [1, 2]                           # shots starting in the first 3 s
    assert bd["audio"]["integrated_lufs"] == -14.3 and bd["audio"]["voice"] == "mostly speech"
    assert bd["captions"]["onscreen_text_frames"] == 2


def _write_bd(tmp_path):
    bd = {"source": {"url": "https://youtu.be/x"}, "transcript": [
        {"start": 0, "end": 2, "text": "Taipei 101 has a giant steel ball", "beat": "hook"},
        {"start": 2, "end": 6, "text": "it sways to cancel the wind and keeps people calm", "beat": "fact"},
        {"start": 6, "end": 8, "text": "would you stand next to it", "beat": "cta"}]}
    p = tmp_path / "bd.json"
    p.write_text(json.dumps(bd))
    return p


class FakeLLM:
    def __init__(self, answers):
        self.answers, self.notes, self.prompts = list(answers), [], []
        self.started = "local:scriptwriter"

    def label(self):
        return self.started

    def __call__(self, prompt, temp):
        self.prompts.append(prompt)
        return self.answers.pop(0)


def test_make_my_version_rejects_copied_lines_and_writes_local_only_draft(tmp_path, monkeypatch):
    import script_gen as sg
    llm = FakeLLM([
        "Taipei 101 has a giant steel ball hidden inside",     # copied -> rejected, retried
        "Hoover Dam hides a secret most visitors never hear",
        "Its turbines hum at a low steady pitch day and night",
        "Would you dare to listen at night",
    ])
    monkeypatch.setattr(sg, "LLM", lambda *a, **k: llm)
    monkeypatch.setattr(sg, "visual", lambda m, line: ("dam", "a concrete dam", True))
    monkeypatch.setattr(sg, "mark_ai", lambda segs: [])
    monkeypatch.setattr(bk, "HERE", tmp_path)
    out = bk.make_my_version(str(_write_bd(tmp_path)), "Hoover Dam hum")
    spec = json.loads(Path(out).read_text())
    assert out.parent == tmp_path / "drafts"
    assert spec["local_only"] is True and spec["needs_fact_check"] is True
    assert [s["beat"] for s in spec["segments"]] == ["hook", "fact", "cta"]
    assert spec["segments"][0]["text"] == "Hoover Dam hides a secret most visitors never hear"
    assert "copies the original" in llm.prompts[1]                 # rejection reason fed back
    assert spec["structure_from"]["beats"] == ["hook", "fact", "cta"]
    source = "Taipei 101 has a giant steel ball it sways to cancel the wind and keeps people calm would you stand next to it"
    assert all(bk.copied_from(s["text"], source) is None for s in spec["segments"])


def test_make_my_version_never_keeps_a_copied_line_after_retries(tmp_path, monkeypatch):
    import script_gen as sg
    copy = "Taipei 101 has a giant steel ball"
    llm = FakeLLM([copy] * 3 + ["Hoover Dam turbines spin quietly beneath tons of water"] + ["Would you dare to listen at night"])
    monkeypatch.setattr(sg, "LLM", lambda *a, **k: llm)
    monkeypatch.setattr(sg, "visual", lambda m, line: ("dam", "a dam", True))
    monkeypatch.setattr(sg, "mark_ai", lambda segs: [])
    monkeypatch.setattr(bk, "HERE", tmp_path)
    spec = json.loads(Path(bk.make_my_version(str(_write_bd(tmp_path)), "Hoover Dam hum")).read_text())
    assert spec["segments"][0]["text"] == "" and spec["all_checks_passed"] is False


def test_ad_version_needs_product_facts_and_uses_adwriter(tmp_path, monkeypatch):
    import script_gen as sg
    import pytest
    with pytest.raises(SystemExit):
        bk.make_my_version(str(_write_bd(tmp_path)), "Acme kettle", facts=None, ad=True)
    seen = []
    llm = FakeLLM(["Meet the Acme kettle that boils fast", "It boils one litre in ninety seconds flat today",
                   "Tap the link to see it"])
    monkeypatch.setattr(sg, "LLM", lambda *a, **k: seen.append(a) or llm)
    monkeypatch.setattr(bk, "ADS_DIR", tmp_path / "ads")
    out = bk.make_my_version(str(_write_bd(tmp_path)), "Acme kettle", facts=["Boils 1 litre in 90 seconds"], ad=True)
    spec = json.loads(Path(out).read_text())
    assert seen == [("local", "adwriter")]
    assert out.parent == tmp_path / "ads" and spec["local_only"] is True and spec["claims"] == ["Boils 1 litre in 90 seconds"]
    assert [s["emotion"] for s in spec["segments"]] == ["hook", "fact", "cta"]
    assert "invent no claims" in llm.prompts[0]


def test_main_rejects_bad_args():
    import pytest
    with pytest.raises(SystemExit):
        bk.main([])
    with pytest.raises(SystemExit):
        bk.main(["clip.mp4", "--max-frames", "0"])
    with pytest.raises(SystemExit):
        bk.main(["--make-my-version", "x"])


def test_needs_finer_cuts_on_long_shots():
    assert bk.needs_finer_cuts([{"start": 0, "end": 2}, {"start": 2, "end": 27.3}])
    assert not bk.needs_finer_cuts([{"start": 0, "end": 2}, {"start": 2, "end": 9.9}])


def test_too_similar_catches_self_repeats():
    a = "When wind pushes the tower in one direction, the ball lags behind and swings against it"
    b = "When wind pushes the tower one way, this massive ball lags behind, swinging against it"
    assert bk.too_similar(a, b)
    assert not bk.too_similar(a, "You can watch the damper from the observatory on floor 89")


import unittest
import breakdown as bd


class TestBreakdownPolish16(unittest.TestCase):
    def test_b1_no_transcript_never_claims_voice_or_music(self):
        bd_doc = {
            "duration": 40.0,
            "steps": {"transcript": "skipped (--skip-transcript)", "shots": "detected", "ocr": "done", "loudness": "done"},
            "cuts_low_confidence": False,
            "shots": [{"n": 1, "start": 0.0, "end": 2.5}, {"n": 2, "start": 2.5, "end": 6.0}],
            "audio": {"integrated_lufs": -14.2, "range_lu": 3.0, "voice": None},
            "captions": {"onscreen_text_frames": 2},
            "transcript": [],
        }
        rev = bd.review_breakdown(bd_doc)
        by_id = {c["id"]: c for c in rev["checks"]}
        self.assertIn("skipped", by_id["hook_speech"]["detail"].lower())
        self.assertIn("no voice/music claims", by_id["sound_no_speech"]["detail"].lower())
        self.assertNotIn("mostly speech", json.dumps(rev).lower())

    def test_b2_cuts_low_confidence_on_soft_fade_case(self):
        # 12-12 case: 2 shots detected in a 35s video -> <= 1 shot per 10s -> low confidence
        two_shots = [{"n": 1, "start": 0.0, "end": 18.0}, {"n": 2, "start": 18.0, "end": 35.0}]
        self.assertTrue(bd.cuts_low_confidence(two_shots, 35.0))
        # 10 shots in 35s -> normal confidence
        ten_shots = [{"n": i + 1, "start": i * 3.5, "end": (i + 1) * 3.5} for i in range(10)]
        self.assertFalse(bd.cuts_low_confidence(ten_shots, 35.0))

    def test_b4_review_detects_no_speech_and_passes_clean_short(self):
        segs = [{"start": 0.2, "end": 4.0, "text": "Opening hook"}, {"start": 7.5, "end": 12.0, "text": "Second line"}]
        bd_doc = {
            "duration": 15.0,
            "steps": {"transcript": "done", "shots": "detected", "ocr": "done", "loudness": "done"},
            "cuts_low_confidence": False,
            "shots": [{"n": 1, "start": 0.0, "end": 2.4}, {"n": 2, "start": 2.4, "end": 7.0}, {"n": 3, "start": 7.0, "end": 15.0}],
            "audio": {"integrated_lufs": -14.0, "wpm": 155},
            "captions": {"onscreen_text_frames": 3},
            "transcript": segs,
        }
        rev = bd.review_breakdown(bd_doc)
        by_id = {c["id"]: c for c in rev["checks"]}
        self.assertEqual(by_id["hook_speech"]["status"], "pass")
        self.assertEqual(by_id["hook_cut"]["status"], "pass")
        self.assertEqual(by_id["sound_lufs"]["status"], "pass")
        self.assertTrue(any("no speech 4.0-7.5s" in v for v in rev["verdicts"]))

    def test_ocr_skipped_string_is_not_doubled(self):
        bd_doc = {
            "duration": 20.0,
            "steps": {"transcript": "done", "shots": "detected", "ocr": "skipped (--skip-ocr)", "loudness": "done"},
            "shots": [{"n": 1, "start": 0.0, "end": 5.0}],
            "audio": {"lufs": -14.0, "wpm": 150},
            "transcript": [{"start": 0.0, "end": 4.0, "text": "Hello world."}],
        }
        rev = bd.review_breakdown(bd_doc)
        cap = next(c for c in rev["checks"] if c["id"] == "captions_text")
        self.assertEqual(cap["detail"], "skipped (--skip-ocr)")
        self.assertNotIn("skipped (skipped", cap["detail"])

    def test_b7_b8_b10_profile_refuses_under_3_and_gap_skips_unmeasured(self):
        import breakdown_profile as bp

        ref1 = {
            "slug": "ref_one",
            "duration": 40.0,
            "steps": {"transcript": "done", "shots": "detected", "ocr": "skipped (--skip-ocr)", "loudness": "done"},
            "cuts_low_confidence": True,
            "shots": [{"n": 1, "start": 0.0, "end": 40.0}],
            "audio": {"lufs": -14.5, "wpm": 155},
            "captions": {"onscreen_text_frames": 0},
            "structure": [{"beat": "hook", "start": 0.0, "end": 4.0}, {"beat": "payoff", "start": 28.0, "end": 36.0}],
            "transcript": [
                {"start": 0.0, "end": 4.0, "text": "Throw a ball up and watch it slow down."},
                {"start": 4.0, "end": 12.0, "text": "Gravity pulls every object back unless it reaches escape speed."},
            ],
        }
        # B7: fewer than 3 references refuses to give averages
        p2 = bp.build_niche_profile([ref1, ref1], "science")
        self.assertFalse(p2["ready"])
        self.assertIsNone(p2["averages"])
        self.assertIn("need at least 3", p2["reason"])
        self.assertIsNone(bp.profile_to_script_hints(p2))

        # With 3 references, averages are computed ONLY for measured fields (ocr & low-conf cuts stay None)
        p3 = bp.build_niche_profile([ref1, ref1, ref1], "science")
        self.assertTrue(p3["ready"])
        self.assertIsNotNone(p3["averages"]["wpm"])
        self.assertIsNone(p3["averages"]["onscreen_text_frames"])
        self.assertIsNone(p3["averages"]["cuts_per_min"])

        # B8 + B10: gap report only compares measured fields and prints honest limits
        target = {
            "slug": "our_short",
            "duration": 40.0,
            "steps": {"transcript": "done", "shots": "detected", "ocr": "skipped (--skip-ocr)", "loudness": "done"},
            "cuts_low_confidence": False,
            "shots": [{"n": i, "start": i * 2.0, "end": (i + 1) * 2.0} for i in range(10)],
            "audio": {"lufs": -14.0, "wpm": 120},
            "structure": [{"beat": "hook", "start": 0.0, "end": 5.0}, {"beat": "payoff", "start": 36.0, "end": 40.0}],
            "transcript": [
                {"start": 1.2, "end": 5.0, "text": "This opening hook starts late and has a few extra words to trigger advice."},
                {"start": 5.0, "end": 16.0, "text": " ".join(["word"] * 24) + "."},
            ],
        }
        gap = bp.build_gap_report(target, p3)
        self.assertNotIn("onscreen_text_frames", gap["compared_fields"])
        self.assertNotIn("cuts_per_min", gap["compared_fields"])
        self.assertIn("onscreen_text_frames", gap["skipped_fields"])
        self.assertTrue(len(gap["edits"]) >= 2)
        for ed in gap["edits"]:
            self.assertIn(ed["field"], gap["compared_fields"])
        self.assertIn("Craft metrics only", gap["limits"])
        self.assertIn("promise of views", gap["limits"].lower())

    def test_b9_script_gen_hints_off_unchanged_and_opt_in_bounds(self):
        import breakdown_profile as bp
        import script_gen as sg
        # Default (hints off) keeps original 9-16 hook and 10-20 line bounds
        self.assertIsNone(bp.profile_to_script_hints(None))
        self.assertIsNone(bp.profile_to_script_hints({"ready": False, "averages": {"hook_words": 10}}))
        # Ready profile (>=3 refs) returns clamped safe hints
        hints = bp.profile_to_script_hints({
            "ready": True,
            "niche": "science",
            "reference_count": 3,
            "averages": {"hook_words": 11, "median_line_words": 14, "payoff_pct": 70.0},
        })
        self.assertEqual(hints["hook_words"], (8, 14))
        self.assertEqual(hints["line_words"], (10, 18))
        self.assertEqual(hints["payoff_pct"], 70.0)
        # Check script_gen CLI accepts --profile (default None)
        src = (Path(__file__).resolve().parent.parent / "script_gen.py").read_text(encoding="utf-8")
        self.assertIn('"--profile"', src)
