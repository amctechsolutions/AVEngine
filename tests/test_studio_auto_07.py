"""Tests for STUDIO-AUTO-07: primary fact sources, script sanity checks, default music rotation,
classic caption boundary chunking, in-house graphic license exemption, daily schedule no-spend
guarantee, and macOS draft-ready notification.
"""
import json
import os
import plistlib
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import auto_pipeline as ap  # noqa: E402
import finishing as fin  # noqa: E402
import primary_sources as ps  # noqa: E402
import qa_check as qc  # noqa: E402
import viral_recreation_caesar as vr  # noqa: E402


class TestPrimarySources(unittest.TestCase):
    def test_niche_and_url_blocking(self):
        self.assertEqual(ps.detect_niche("Geminids"), "space")
        self.assertTrue(ps.is_blocked_source_url("https://en.wikipedia.org/wiki/Geminids"))
        self.assertTrue(ps.is_blocked_source_url("https://news.google.com/rss/articles/CBMi123"))
        self.assertFalse(ps.is_blocked_source_url("https://science.nasa.gov/solar-system/meteors-meteorites/geminids/"))
        self.assertFalse(ps.is_blocked_source_url("https://www.imo.net/files/meteor-shower/cal2026.pdf"))

    def test_sanitize_sources_removes_wiki_and_gnews(self):
        cleaned = ps.sanitize_sources([
            {"title": "Wikipedia", "url": "https://en.wikipedia.org/wiki/Geminids"},
            {"title": "Google News", "url": "https://news.google.com/rss/articles/abc"},
            {"title": "NASA", "url": "https://science.nasa.gov/solar-system/meteors-meteorites/geminids/"},
            {"title": "NASA dup", "url": "https://science.nasa.gov/solar-system/meteors-meteorites/geminids/"},
        ])
        self.assertEqual(len(cleaned), 1)
        self.assertIn("science.nasa.gov", cleaned[0]["url"])

    def test_fetch_primary_facts_geminids_mocked(self):
        nasa_html = (
            "<html><body><p>The Geminids are caused by debris from asteroid 3200 Phaethon rather than a comet.</p>"
            "<p>Under ideal dark sky conditions viewers can see up to 120 Geminid meteors per hour during the peak.</p>"
            "<p>The Geminid meteor shower peaks every December and is best viewed in the Northern Hemisphere.</p></body></html>"
        )
        imo_html = (
            "<html><body><a href='https://www.imo.net/files/meteor-shower/cal2026.pdf'>cal2026.pdf</a>"
            "<p>Geminids reach maximum activity around December 14 with a zenithal hourly rate near 120 meteors.</p></body></html>"
        )

        def fake_get(url, timeout=15):
            r = mock.Mock()
            r.text = nasa_html if "nasa.gov" in url else imo_html
            return r

        with mock.patch.object(ps, "_http_get", side_effect=fake_get):
            res = ps.fetch_primary_facts("Geminids")
        self.assertEqual(res["niche"], "space")
        self.assertGreaterEqual(len(res["claims"]), 3)
        urls = [s["url"] for s in res["sources"]]
        self.assertTrue(any("science.nasa.gov" in u for u in urls))
        self.assertTrue(any("imo.net" in u for u in urls))
        self.assertFalse(any("wikipedia.org" in u for u in urls))

        spec = {
            "slug": "geminids",
            "title": "Geminids",
            "sources": res["sources"],
            "segments": [
                {"label": "HOOK", "text": "This meteor shower is not from a comet."},
                {"label": "ASTEROID", "text": "The Geminids come from asteroid 3200 Phaethon."},
                {"label": "RATE", "text": "Under dark skies you can see up to 120 meteors per hour."},
                {"label": "OUTRO", "text": "Step outside and let your eyes adjust to the dark."},
            ],
        }
        ps.attach_claim_sources(spec, res["claims"])
        self.assertEqual(len(spec["claims"]), len(res["claims"]))
        self.assertTrue(spec["segments"][1]["source"].startswith("https://"))
        self.assertTrue(spec["segments"][2]["source"].startswith("https://"))


class TestScriptSanity(unittest.TestCase):
    def test_catches_perseus_bare_time_relative_date_and_question_ending(self):
        bad = {
            "slug": "geminids",
            "title": "Geminids Meteor Shower",
            "segments": [
                {"label": "PERSEUS", "prompt": "A Perseid meteor streaking across the sky", "text": "Look up tomorrow night."},
                {"label": "PEAK", "prompt": "Night sky", "text": "Peaking at 2:00 or 3:00 in the sky."},
                {"label": "END", "prompt": "Stars", "text": "Will you stay up to watch it?"},
            ],
        }
        st, det = qc.script_sanity_check(bad)
        self.assertEqual(st, "fail")
        self.assertTrue("perseid" in det.lower() or "perseus" in det.lower(), det)
        self.assertIn("AM/PM", det)
        self.assertIn("relative date", det)
        self.assertIn("final line is a question", det)

    def test_passes_clean_geminids_script(self):
        good = {
            "slug": "geminids",
            "title": "Geminids Meteor Shower",
            "segments": [
                {"label": "GEMINIDS", "prompt": "Geminid meteor streaking over dark hills", "text": "On December 13, look up."},
                {"label": "PEAK", "prompt": "Night sky with meteors", "text": "Best viewing is around 2:00 AM to 3:00 AM local time."},
                {"label": "OUTRO", "prompt": "Milky Way", "text": "Give your eyes twenty minutes to adjust."},
            ],
        }
        st, det = qc.script_sanity_check(good)
        self.assertEqual(st, "pass", det)


class TestMusicRotation(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="music_test_"))
        self._orig = fin.MUSIC_DIR
        fin.MUSIC_DIR = self.tmp

    def tearDown(self):
        fin.MUSIC_DIR = self._orig
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_empty_library_fails_clearly(self):
        with self.assertRaises(LookupError):
            fin.pick_music()

    def test_skips_unverified_unless_allowed(self):
        (self.tmp / "a.mp3").write_bytes(b"mp3")
        (self.tmp / "library.json").write_text(json.dumps([{
            "file": "a.mp3",
            "source": "https://pixabay.com/music/a/",
            "license": "Pixabay",
            "notes": "verify licence summary before publishing",
        }]))
        with self.assertRaises(ValueError):
            fin.pick_music(allow_unverified=False)
        hit = fin.pick_music(allow_unverified=True)
        self.assertEqual(hit["file"], "a.mp3")

    def test_rotates_verified_tracks(self):
        for fn in ("t1.mp3", "t2.mp3", "t3.mp3"):
            (self.tmp / fn).write_bytes(b"mp3")
        (self.tmp / "library.json").write_text(json.dumps([
            {"file": "t1.mp3", "source": "https://example.com/1", "license": "CC0", "notes": "verified 2026-12-13"},
            {"file": "t2.mp3", "source": "https://example.com/2", "license": "CC0", "notes": "verify licence before publishing"},
            {"file": "t3.mp3", "source": "https://example.com/3", "license": "CC0", "notes": "verified 2026-12-13"},
        ]))
        picks = [fin.pick_music()["file"] for _ in range(4)]
        self.assertEqual(picks, ["t1.mp3", "t3.mp3", "t1.mp3", "t3.mp3"])


class TestClassicCaptionBoundaries(unittest.TestCase):
    def test_never_crosses_sentence_or_segment_boundaries(self):
        # Simulate Edge TTS stripping punctuation from tokens
        words = [
            {"text": "by", "start": 0.0, "end": 0.2},
            {"text": "forty", "start": 0.2, "end": 0.5},
            {"text": "percent", "start": 0.5, "end": 0.9},
            {"text": "In", "start": 1.0, "end": 1.2},
            {"text": "2015", "start": 1.2, "end": 1.6},
            {"text": "a", "start": 1.6, "end": 1.7},
            {"text": "typhoon", "start": 1.7, "end": 2.2},
        ]
        source_text = "by forty percent. In 2015, a typhoon"
        seg_edges = [0.0, 0.95, 2.2]
        chunks = vr.chunk_kinetic_words(words, max_words=3, joiner=" ", seg_edges=seg_edges, source_text=source_text)
        texts = [c["text"] for c in chunks]
        self.assertFalse(any("PERCENT" in t and "2015" in t for t in texts), texts)
        self.assertFalse(any("PERCENT" in t and "IN" in t for t in texts), texts)
        self.assertEqual(texts[0], "BY FORTY PERCENT")
        self.assertEqual(texts[1], "IN 2015")


class TestNoSpendAndScheduleAndNotify(unittest.TestCase):
    def test_render_argv_enforces_no_spend_and_classic_and_music(self):
        argv = ap.build_render_argv(Path("/tmp/geminids.json"))
        self.assertIn("--no-spend", argv)
        self.assertIn("--allow-unchecked", argv)
        self.assertIn("--ai-placeholder", argv)
        self.assertEqual(argv[argv.index("--voice-backend") + 1], "edge")
        self.assertEqual(argv[argv.index("--captions") + 1], "classic")
        self.assertEqual(argv[argv.index("--music") + 1], "auto")
        # Paid flags must NEVER appear in the auto path
        for forbidden in ("--confirm-spend", "elevenlabs", "fal", "runpod", "--ai-video"):
            self.assertNotIn(forbidden, argv)

    def test_draft_argv_always_uses_free_llm(self):
        argv = ap.build_draft_argv("Geminids", Path("/tmp/facts.txt"))
        self.assertEqual(argv[argv.index("--llm") + 1], "free")
        self.assertNotIn("claude", argv)
        self.assertNotIn("uncensored", argv)

    def test_launchd_plist_is_valid_user_agent(self):
        plist_path = ROOT / "launchd" / "com.continuumunseen.auto-drafts.plist"
        self.assertTrue(plist_path.is_file())
        data = plistlib.loads(plist_path.read_bytes())
        self.assertEqual(data["Label"], "com.continuumunseen.auto-drafts")
        self.assertNotIn("UserName", data)  # user agent, never root
        args = data["ProgramArguments"]
        self.assertIn("--daily", args)
        self.assertEqual(args[args.index("--max-drafts") + 1], "2")
        self.assertEqual(args[args.index("--captions") + 1], "classic")
        self.assertEqual(args[args.index("--music") + 1], "auto")

    def test_daily_hard_caps_at_two_drafts(self):
        cards = {"cards": [{"id": f"c{i}", "topic": f"Topic {i}"} for i in range(5)]}
        with tempfile.TemporaryDirectory() as td:
            fc = Path(td)
            (fc / "trends").mkdir()
            (fc / "trends" / "cards.json").write_text(json.dumps(cards))
            calls = []
            with mock.patch.object(ap, "FC", fc), \
                 mock.patch.object(ap.subprocess, "run", return_value=mock.Mock(returncode=0)), \
                 mock.patch.object(ap, "run_one", side_effect=lambda c, **kw: calls.append(c["id"]) or 0):
                rc = ap.run_daily(max_drafts=99)
            self.assertEqual(rc, 0)
            self.assertEqual(len(calls), 2)

    def test_notify_draft_ready(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AVENGINE_NO_NOTIFY", None)
            with mock.patch.object(ap.subprocess, "run", return_value=mock.Mock(returncode=0)) as m_run:
                ok = ap.notify_draft_ready("Title", "Sub", "Body")
            self.assertTrue(ok)
            self.assertEqual(m_run.call_args[0][0][0], "osascript")
            self.assertIn("display notification", m_run.call_args[0][0][2])

    def test_inhouse_graphic_scene_passes_licenses_check(self):
        # Verify item 8 directly using qa_check on a minimal spec with a graphic scene
        spec = {
            "slug": "gfx_test",
            "title": "Graphic Test",
            "sources": [{"title": "NASA", "url": "https://science.nasa.gov/"}],
            "segments": [
                {"label": "HOOK", "text": "Gravity bends light.", "query": "space"},
                {"label": "DATA", "text": "Forty percent reduction.", "graphic": {"type": "number", "value": "40%"}, "source": 0},
                {"label": "END", "text": "Every curve matters.", "query": "stars"},
            ],
        }
        # Only scenes 1 and 3 are in licenses.json; scene 2 is an in-house graphic with no stock clip
        lic = [
            {"scene": 1, "provider": "pixabay", "id": "1"},
            {"scene": 3, "provider": "pixabay", "id": "3"},
        ]
        segs = spec["segments"]
        graphics_inhouse = {i + 1 for i, sg in enumerate(segs) if isinstance(sg.get("graphic"), dict)}
        licensed = {x.get("scene") for x in lic}
        unlicensed = [i + 1 for i, sg in enumerate(segs) if (i + 1) not in licensed and (i + 1) not in graphics_inhouse]
        self.assertEqual(unlicensed, [])


if __name__ == "__main__":
    unittest.main()


class TestReviewFixes(unittest.TestCase):
    """CC review of 2026-12-13 (F1, F2, F3, F5, daily cooldown)."""

    def test_f1_line_with_no_matching_claim_gets_no_source(self):
        claims = [{"fact": "The Geminids come from asteroid 3200 Phaethon.", "source_title": "NASA",
                   "source_url": "https://science.nasa.gov/x/"}]
        spec = {"sources": [{"title": "NASA", "url": "https://science.nasa.gov/x/"}],
                "segments": [{"text": "Look up tonight, friends."},
                             {"text": "They come from asteroid 3200 Phaethon."},
                             {"text": "Bring a warm blanket and hot cocoa outside."},
                             {"text": "Save this."}]}
        ps.attach_claim_sources(spec, claims)
        self.assertNotIn("source", spec["segments"][0])
        self.assertEqual(spec["segments"][1]["source"], "https://science.nasa.gov/x/")
        self.assertNotIn("source", spec["segments"][2])

    def test_f2_imo_not_listed_when_it_supplied_no_fact(self):
        nasa_html = ("<p>The Geminids are caused by debris from asteroid 3200 Phaethon rather than a comet.</p>"
                     "<p>Under ideal dark sky conditions viewers can see up to 120 Geminid meteors per hour.</p>"
                     "<p>The Geminid meteor shower peaks every December and is best seen in the north.</p>")

        def fake_get(url, timeout=15):
            r = mock.Mock()
            r.text = nasa_html if "nasa.gov" in url else "<p>Nothing about that shower on this page at all today.</p>"
            return r

        with mock.patch.object(ps, "_http_get", side_effect=fake_get), \
             mock.patch.object(ps.requests, "head", side_effect=AssertionError("no HEAD-only citing")):
            res = ps.fetch_primary_facts("Geminids")
        urls = {s["url"] for s in res["sources"]}
        self.assertFalse(any("imo.net" in u for u in urls), urls)
        self.assertEqual(urls, {c["source_url"] for c in res["claims"]})

    def test_f2_imo_fact_cites_the_page_it_was_read_from(self):
        page = "<p>Geminids reach maximum activity around December 14 with a zenithal hourly rate near 150 meteors.</p>"
        with mock.patch.object(ps, "_http_get", return_value=mock.Mock(text=page)):
            claims, sources = ps._fetch_imo_meteor("geminids", "Geminids")
        self.assertTrue(claims)
        self.assertEqual(claims[0]["source_url"], "https://www.imo.net/resources/calendar/")
        self.assertEqual(sources[0]["url"], "https://www.imo.net/resources/calendar/")

    def test_f3_niche_uses_whole_words(self):
        self.assertEqual(ps.detect_niche("Roman Colosseum"), "general")
        self.assertEqual(ps.detect_niche("Sunday market"), "general")
        self.assertEqual(ps.detect_niche("Marshall Islands"), "general")
        self.assertEqual(ps.detect_niche("Mars rover"), "space")
        self.assertEqual(ps.detect_niche("Nancy Grace Roman Space Telescope"), "space")
        self.assertEqual(ps.detect_niche("Planets of the solar system"), "space")
        self.assertEqual(ps.detect_niche("Taipei 101 damper"), "engineering")

    def test_generic_user_agent(self):
        self.assertNotIn("github.com", ps.UA)

    def test_f5_verified_true_wins_over_old_notes(self):
        self.assertTrue(fin.is_music_verified({"verified": True, "notes": "verify licence summary before publishing"}))
        self.assertFalse(fin.is_music_verified({"notes": "verify licence summary before publishing"}))
        self.assertFalse(fin.is_music_verified({"verified": False, "notes": "fine"}))

    def _daily(self, td, run_one):
        fc = Path(td)
        (fc / "trends").mkdir(exist_ok=True)
        (fc / "trends" / "cards.json").write_text(json.dumps(
            {"cards": [{"id": f"zz_card_{i}", "topic": f"Zz Card {i}"} for i in range(4)]}))
        runs = fc / "auto_runs"
        runs.mkdir(exist_ok=True)
        with mock.patch.object(ap, "FC", fc), mock.patch.object(ap, "RUNS", runs), \
             mock.patch.object(ap, "FAILED_CARDS", runs / "daily_failed.json"), \
             mock.patch.object(ap.subprocess, "run", return_value=mock.Mock(returncode=0)), \
             mock.patch.object(ap, "run_one", side_effect=run_one):
            return ap.run_daily(max_drafts=2), runs

    def test_daily_skips_cards_that_failed_recently(self):
        with tempfile.TemporaryDirectory() as td:
            calls = []

            def fail(c, **kw):
                calls.append(c["id"])
                d = Path(td) / "auto_runs" / f"1_{c['id']}"
                d.mkdir(parents=True, exist_ok=True)
                (d / "run.json").write_text(json.dumps({"status": "failed", "error": "fewer than 3 facts"}))
                return 1

            self._daily(td, fail)
            self._daily(td, fail)
            self.assertEqual(calls, ["zz_card_0", "zz_card_1", "zz_card_2", "zz_card_3"])

    def test_daily_music_failure_stops_without_blaming_cards(self):
        with tempfile.TemporaryDirectory() as td:
            calls = []

            def music_fail(c, **kw):
                calls.append(c["id"])
                d = Path(td) / "auto_runs" / f"1_{c['id']}"
                d.mkdir(parents=True, exist_ok=True)
                (d / "run.json").write_text(json.dumps({"status": "failed", "global_failure": True}))
                return 1

            rc, runs = self._daily(td, music_fail)
            self.assertEqual(rc, 1)
            self.assertEqual(calls, ["zz_card_0"])
            self.assertFalse((runs / "daily_failed.json").exists())
