"""Tests for footage_match.py and stock_footage.search_matched (no network: HTTP and Ollama are mocked).

Run:  python3 -m pytest -q tests/test_footage_match.py      (or: python3 -m unittest tests.test_footage_match)
Every test redirects stock_footage.CACHE / MATCH_CACHE to a temp dir and stubs load_keys, so the real stock cache and
key file are never touched.
"""
import json, sys, tempfile, unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import footage_match as fm  # noqa: E402
import stock_footage as sf  # noqa: E402

FAKE_KEYS = {"pixabay": "PIXKEY", "pexels": "PEXKEY"}
JPEG = b"\xff\xd8\xff\xe0fakejpeg"


def pix_hit(i, tags="saturn, planet, rings", w="1280", h="720", dur=10):
    base = f"https://cdn.example/{i}"
    return {"id": i, "pageURL": f"https://pixabay.com/videos/id-{i}/", "tags": tags, "duration": dur, "user": "someone",
            "videos": {"medium": {"url": base + "_medium.mp4", "width": w, "height": h, "thumbnail": base + "_medium.jpg"},
                       "small": {"url": base + "_small.mp4", "width": "960", "height": "540", "thumbnail": base + "_small.jpg"},
                       "tiny": {"url": base + "_tiny.mp4", "width": "640", "height": "360", "thumbnail": base + "_tiny.jpg"}}}


class Resp:
    def __init__(self, data, status=200):
        self._d, self.status_code, self.ok, self.text = data, status, status < 400, json.dumps(data)

    def json(self):
        return self._d

    def raise_for_status(self):
        if not self.ok:
            raise sf.requests.HTTPError(str(self.status_code))


class Base(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        tmp = Path(self.td.name)
        self.patches = [mock.patch.object(sf, "CACHE", tmp), mock.patch.object(sf, "MATCH_CACHE", tmp / "match_cache.json"),
                        mock.patch.object(sf, "load_keys", lambda: dict(FAKE_KEYS))]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.td.cleanup()


# ------------------------------------------------------------------ parsing

class ParseTests(unittest.TestCase):
    def test_messy_outputs(self):
        cases = {
            "SHOWS: rings of Saturn\nSCORE: 8": 8.0,
            "**Score:** 7/10 - a planet": 7.0,
            "Shows - a wooden table\nScore = 2 out of 10": 2.0,
            "I'd rate it 9/10": 9.0,
            "SCORE: 80": 8.0,  # percent-style answer
            "Confidence 60%": 6.0,
            "3": 3.0,
            "Yes, it clearly does.": 7.0,
            "No.": 1.0,
            "SHOWS: two birds\nSCORE: 4.5": 4.5,
        }
        for text, want in cases.items():
            self.assertEqual(fm.parse(text)[0], want, text)

    def test_unparseable(self):
        for text in ["", "I cannot tell from this image.", "SCORE: <0-10>; SUBJECT: <No planet shown>",
                     "SHOWS: (what the image shows, 3-8 words)\nSCORE: (a single whole number from 0 to 10)",
                     "between 3 and 7"]:
            self.assertIsNone(fm.parse(text)[0], text)

    def test_shows_extracted_and_numbers_in_description_ignored(self):
        s, shows = fm.parse("SHOWS: 3 penguins on ice")
        self.assertIsNone(s)  # the '3' is part of the description, not a score
        self.assertEqual(shows, "3 penguins on ice")

    def test_sanity_cap(self):
        self.assertEqual(fm.sanity_cap(8, "a wooden table top", "Saturn would float in water", "saturn"), (4.0, True))
        self.assertEqual(fm.sanity_cap(8, "planet saturn with rings", "Saturn would float", "saturn"), (8, False))
        self.assertEqual(fm.sanity_cap(8, "", "Saturn would float", "saturn"), (8, False))  # nothing named: no cap
        self.assertEqual(fm.sanity_cap(3, "a wooden table", "Saturn", "saturn"), (3, False))

    def test_prompt_contains_line_and_query(self):
        p = fm.build_prompt("A blood-red stream pours from Taylor Glacier.", "glacier ice", "a snowy mountain glacier")
        self.assertIn("blood-red stream", p)
        self.assertIn("glacier ice", p)
        self.assertIn("a snowy mountain glacier", p)
        self.assertNotIn("blood", fm.CAPTION_PROMPT.lower())


# ------------------------------------------------------------------ score(): median, retry, early stop

class ScoreTests(unittest.TestCase):
    """score_frame = blind caption (vision call, narration NOT in the prompt) + text-only judgment."""

    def run_score(self, replies, captions=None, **kw):
        it = iter(replies)
        caps = iter(captions or ["saturn planet with rings in space"] * 9)
        seen = []

        def fake_ask(prompt, image_bytes=None, num_predict=48):
            seen.append((prompt, image_bytes))
            if image_bytes is not None:
                return next(caps)
            return next(it)
        with mock.patch.object(fm, "collect_frames", lambda x, n=3: [JPEG] * 3), \
                mock.patch.object(fm, "hstack", lambda frames, height=320: None), \
                mock.patch.object(fm, "ask", side_effect=fake_ask):
            r = fm.score(["a", "b", "c"], "Saturn would float in water.", "saturn planet", **kw)
        self.seen = seen
        judge_calls = sum(1 for _, img in seen if img is None)
        return r, judge_calls

    def test_caption_is_blind_and_judge_has_no_image(self):
        self.run_score(["SCORE: 7"] * 3)
        for prompt, img in self.seen:
            if img is not None:
                self.assertNotIn("Saturn would float", prompt)  # narration never reaches the vision call
            else:
                self.assertIn("Saturn would float", prompt)
                self.assertIn("saturn planet with rings", prompt)

    def test_median_of_three(self):
        r, n = self.run_score(["SCORE: 9", "SCORE: 2", "SCORE: 7"])
        self.assertEqual(r["score"], 7.0)
        self.assertEqual(n, 3)
        self.assertEqual(r["model"], fm.MODEL)

    def test_retry_once_on_unparseable(self):
        r, n = self.run_score(["I think so", "SCORE: 8 planet", "SCORE: 8", "SCORE: 8"])
        self.assertEqual(n, 4)  # frame 1 needed a retry
        self.assertEqual(r["score"], 8.0)

    def test_unparseable_twice_skips_frame(self):
        r, _ = self.run_score(["???", "???", "SCORE: 6", "SCORE: 4"])
        self.assertEqual(r["score"], 5.0)  # median of the two parsed frames

    def test_all_unparseable(self):
        r, _ = self.run_score(["???"] * 6)
        self.assertIsNone(r["score"])
        self.assertIn("unparseable", r["reason"])

    def test_early_stop_when_two_frames_decide(self):
        r, n = self.run_score(["SCORE: 1", "SCORE: 2", "SCORE: 9"], stop_below=6)
        self.assertEqual(n, 2)
        self.assertLess(r["score"], 6)
        r, n = self.run_score(["SCORE: 9", "SCORE: 8", "SCORE: 1"], stop_at=8)
        self.assertEqual(n, 2)
        self.assertGreaterEqual(r["score"], 8)

    def test_wrong_subject_is_capped(self):
        r, _ = self.run_score(["SCORE: 8"] * 3, captions=["a wooden table surface in a kitchen"] * 3)
        self.assertEqual(r["score"], 4.0)
        self.assertIn("capped", r["reason"])

    def test_strip_one_vision_call_with_panel_captions(self):
        calls = []

        def fake_ask(prompt, image_bytes=None, num_predict=48):
            calls.append(image_bytes is not None)
            if image_bytes is not None:
                self.assertNotIn("Saturn", prompt)
                return "LEFT: saturn planet with rings\nMIDDLE: wooden table in kitchen\nRIGHT: saturn planet close up"
            return "SCORE: 9" if "saturn" in prompt.split("frame shows")[1] else "SCORE: 1"
        with mock.patch.object(fm, "collect_frames", lambda x, n=3: [JPEG] * 3), \
                mock.patch.object(fm, "hstack", lambda frames, height=320: JPEG), \
                mock.patch.object(fm, "ask", side_effect=fake_ask):
            r = fm.score("clip.mp4", "Saturn would float in water.", "saturn")
        self.assertEqual(r["mode"], "strip")
        self.assertEqual(calls.count(True), 1)  # ONE vision call for three frames
        self.assertEqual(r["score"], 9.0)  # median of 9, 1, 9
        self.assertEqual(len(r["captions"]), 3)

    def test_strip_blended_fallback(self):
        def fake_ask(prompt, image_bytes=None, num_predict=48):
            return "Saturn planet with rings in all three frames." if image_bytes is not None else "SCORE: 8"
        with mock.patch.object(fm, "collect_frames", lambda x, n=3: [JPEG] * 3), \
                mock.patch.object(fm, "hstack", lambda frames, height=320: JPEG), \
                mock.patch.object(fm, "ask", side_effect=fake_ask):
            r = fm.score("clip.mp4", "Saturn floats.", "saturn")
        self.assertEqual(r["mode"], "strip-blended")
        self.assertEqual(r["score"], 8.0)

    def test_cached_captions_skip_vision(self):
        def fake_ask(prompt, image_bytes=None, num_predict=48):
            self.assertIsNone(image_bytes)
            return "SCORE: 7"
        with mock.patch.object(fm, "ask", side_effect=fake_ask), \
                mock.patch.object(fm, "collect_frames", side_effect=AssertionError("frames must not be loaded")):
            r = fm.score("clip.mp4", "Saturn floats.", "saturn", captions=["saturn planet rings", "saturn planet"])
        self.assertEqual((r["score"], r["mode"]), (7.0, "cached-captions"))

    def test_parse_panels(self):
        self.assertEqual(fm.parse_panels("LEFT: a glacier\nMIDDLE: a peak\nRIGHT: rocks", 3), ["a glacier", "a peak", "rocks"])
        self.assertEqual(fm.parse_panels("**Left frame:** red car\n**Right frame:** blue car", 2), ["red car", "blue car"])
        self.assertEqual(fm.parse_panels("1. a dog\n2. a cat\n3. a bird", 3), ["a dog", "a cat", "a bird"])
        self.assertIsNone(fm.parse_panels("LEFT: a dog\nRIGHT: a cat", 3))  # middle missing -> blended fallback
        self.assertIsNone(fm.parse_panels("LEFT: ...\nRIGHT: x", 2))  # echoed template

    def test_no_frames(self):
        with mock.patch.object(fm, "collect_frames", lambda x, n=3: []):
            self.assertIsNone(fm.score("x.mp4", "line", "q")["score"])

    def test_ollama_down_raises_visionunavailable(self):
        with mock.patch.object(fm.requests, "post", side_effect=fm.requests.ConnectionError("refused")):
            with self.assertRaises(fm.VisionUnavailable):
                fm.ask("p", JPEG)
        with mock.patch.object(fm.requests, "get", side_effect=fm.requests.ConnectionError("refused")):
            self.assertFalse(fm.available())


# ------------------------------------------------------------------ search() unchanged + width/height

class SearchCompatTests(Base):
    def test_pixabay_search_unchanged_plus_resolution(self):
        hits = [pix_hit(1, tags="wood, table"), pix_hit(2, w="1080", h="1920"), pix_hit(3)]
        with mock.patch.object(sf.requests, "get", return_value=Resp({"hits": hits})):
            hit = sf.search("saturn planet", providers=["pixabay"])
        self.assertEqual(hit["id"], 2)  # same ranking as before: tag overlap, then portrait first
        self.assertEqual(set(hit) - {"width", "height"},
                         {"id", "url", "page", "author", "duration", "tags", "provider", "query", "license"})
        self.assertIsInstance(hit["width"], int)
        self.assertIsInstance(hit["height"], int)
        self.assertNotIn("match", hit)
        self.assertNotIn("previews", hit)

    def test_pixabay_first_hit_identical_to_legacy_logic(self):
        hits = [pix_hit(1, tags="wood, table"), pix_hit(2, tags="saturn"), pix_hit(3, tags="saturn planet"), pix_hit(4, dur=1)]
        with mock.patch.object(sf.requests, "get", return_value=Resp({"hits": hits})):
            self.assertEqual(sf.search("saturn planet", providers=["pixabay"])["id"], 3)  # full tag overlap wins
            self.assertEqual(sf.search("saturn planet", providers=["pixabay"], exclude={3})["id"], 2)
            self.assertIsNone(sf.search("saturn planet", providers=["pixabay"], strict=True, exclude={3}))
            hit = sf.search("saturn planet", providers=["pixabay"])
        self.assertEqual((hit["width"], hit["height"]), (1280, 720))
        self.assertEqual(hit["url"], "https://cdn.example/3_medium.mp4")

    def test_pexels_resolution_fields(self):
        vids = {"videos": [
            {"id": 7, "duration": 2, "url": "p7", "user": {"name": "a"}, "video_files": [{"file_type": "video/mp4", "height": 1920, "width": 1080, "link": "l7"}]},
            {"id": 8, "duration": 9, "url": "p8", "user": {"name": "b"}, "image": "poster8.jpg",
             "video_files": [{"file_type": "video/mp4", "height": 1280, "width": 720, "link": "l8a"},
                             {"file_type": "video/mp4", "height": 1920, "width": 1080, "link": "l8b"}],
             "video_pictures": [{"nr": i, "picture": f"pic{i}.jpg"} for i in range(6)]}]}
        with mock.patch.object(sf.requests, "get", return_value=Resp(vids)):
            hit = sf.search("x", providers=["pexels"])
            hits = list(sf._pexels_iter("x", 3.0, ()))
        self.assertEqual((hit["id"], hit["url"], hit["width"], hit["height"]), (8, "l8b", 1080, 1920))
        self.assertEqual(hits[0][1], ["pic0.jpg", "pic3.jpg", "pic5.jpg"])  # start / middle / end stills

    def test_no_providers_raises(self):
        with mock.patch.object(sf, "available", lambda: []):
            with self.assertRaises(sf.NoStock):
                sf.search("x")
            with self.assertRaises(sf.NoStock):
                sf.search_matched("x", "line")


# ------------------------------------------------------------------ search_matched()

class SearchMatchedTests(Base):
    def setUp(self):
        super().setUp()
        hits = [pix_hit(1, tags="saturn, wood"), pix_hit(2, tags="saturn, planet"), pix_hit(3, tags="saturn, space")]
        self.get = mock.patch.object(sf.requests, "get", return_value=Resp({"hits": hits}))
        self.get.start()
        self.avail = mock.patch.object(fm, "available", lambda timeout=3: True)
        self.avail.start()

    def tearDown(self):
        self.get.stop()
        self.avail.stop()
        super().tearDown()

    def fake_score(self, table):
        calls = []

        def f(previews, line, query, **kw):
            vid = int(previews[0]["video"].split("/")[-1].split("_")[0])
            calls.append(vid)
            return {"score": table[vid], "reason": f"clip {vid}", "model": fm.MODEL, "frames": [], "seconds": 1.0}
        return f, calls

    def test_picks_best_scoring_candidate(self):
        f, calls = self.fake_score({1: 2.0, 2: 7.0, 3: 5.0})
        with mock.patch.object(fm, "score", f):
            hit = sf.search_matched("saturn", "Saturn would float in water.", providers=["pixabay"])
        self.assertEqual(hit["id"], 2)
        self.assertEqual(hit["match"]["score"], 7.0)
        self.assertEqual([c["id"] for c in hit["match"]["checked"]], [1, 2, 3])
        self.assertEqual(hit["provider"], "pixabay")
        self.assertIn("width", hit)
        for k in ("id", "url", "page", "author", "duration", "provider", "query", "license"):
            self.assertIn(k, hit)

    def test_min_score_rejection_returns_none(self):
        f, _ = self.fake_score({1: 2.0, 2: 5.0, 3: 4.0})
        with mock.patch.object(fm, "score", f):
            self.assertIsNone(sf.search_matched("saturn", "Saturn floats.", providers=["pixabay"], min_score=6))

    def test_n_limits_candidates_and_good_enough_stops(self):
        f, calls = self.fake_score({1: 2.0, 2: 9.0, 3: 10.0})
        with mock.patch.object(fm, "score", f):
            hit = sf.search_matched("saturn", "Saturn floats.", providers=["pixabay"], n=4)
        self.assertEqual(hit["id"], 2)
        self.assertEqual(calls, [1, 2])  # stopped once 9 >= good_enough
        f, calls = self.fake_score({1: 2.0, 2: 3.0, 3: 10.0})
        with mock.patch.object(fm, "score", f):
            self.assertIsNone(sf.search_matched("saturn", "Saturn sinks.", providers=["pixabay"], n=2))
        self.assertEqual(calls, [1, 2])

    def test_cache_hit_skips_vision(self):
        f, calls = self.fake_score({1: 2.0, 2: 7.0, 3: 5.0})
        with mock.patch.object(fm, "score", f):
            sf.search_matched("saturn", "Saturn would float in water.", providers=["pixabay"])
            self.assertEqual(len(calls), 3)
            hit = sf.search_matched("saturn", "Saturn would float in water.", providers=["pixabay"])
            self.assertEqual(len(calls), 3)  # all three served from match_cache.json
            self.assertEqual(hit["id"], 2)
            sf.search_matched("saturn", "A different line.", providers=["pixabay"])
            self.assertEqual(len(calls), 6)  # new line -> new keys
        cache = json.loads(sf.MATCH_CACHE.read_text())
        self.assertEqual(len(cache), 6)
        self.assertTrue(all(k.startswith("pixabay:") for k in cache))

    def test_captions_reused_for_a_new_line(self):
        seen = []

        def f(previews, line, query, captions=None, **kw):
            seen.append(captions)
            vid = int(previews[0]["video"].split("/")[-1].split("_")[0])
            return {"score": 7.0, "reason": "r", "model": fm.MODEL, "frames": [], "mode": "cached-captions" if captions else "strip",
                    "captions": captions or [f"caption {vid}"], "seconds": 1.0}
        with mock.patch.object(fm, "score", f):
            sf.search_matched("saturn", "Line one.", providers=["pixabay"], n=1)
            sf.search_matched("saturn", "Line two.", providers=["pixabay"], n=1)
        self.assertEqual(seen, [None, ["caption 1"]])

    def test_fallback_when_ollama_down(self):
        with mock.patch.object(fm, "available", lambda timeout=3: False):
            hit = sf.search_matched("saturn", "Saturn floats.", providers=["pixabay"])
        self.assertEqual(hit["id"], sf.search("saturn", providers=["pixabay"])["id"])
        self.assertIsNone(hit["match"]["score"])
        self.assertEqual(hit["match"]["reason"], "vision model unavailable")

    def test_fallback_when_ollama_dies_midway(self):
        def boom(*a, **k):
            raise fm.VisionUnavailable("connection refused")
        with mock.patch.object(fm, "score", boom):
            hit = sf.search_matched("saturn", "Saturn floats.", providers=["pixabay"])
        self.assertIsNotNone(hit)
        self.assertIsNone(hit["match"]["score"])

    def test_unexpected_scoring_error_does_not_crash(self):
        def weird(*a, **k):
            raise KeyError("response")
        with mock.patch.object(fm, "score", weird):
            self.assertIsNone(sf.search_matched("saturn", "Saturn floats.", providers=["pixabay"]))


if __name__ == "__main__":
    unittest.main()
