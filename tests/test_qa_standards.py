"""Tests for standards.json-driven QA (qa_check.py) and captions_export.py.

Run:  python3 -m pytest -q tests/test_qa_standards.py      (or: python3 -m unittest tests.test_qa_standards)
Builds synthetic render folders in a temp dir with ffmpeg lavfi; never touches specs/, drafts/ or real renders.
"""
import json, shutil, subprocess, sys, tempfile, unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import qa_check  # noqa: E402
import captions_export  # noqa: E402

FF = qa_check.FF
OLD_KEYS = {"created", "video", "spec", "passed", "total", "fails", "warns", "checks"}
OLD_IDS = ["render_meta", "format", "length", "loudness", "audio_rate", "placeholders", "not_dry_run", "voice", "hook",
           "captions", "contact_sheet", "licenses", "ai_declared", "fact_check_flag", "publishable_folder", "sources"]

ASS_HEAD = ("[Script Info]\nScriptType: v4.00+\nPlayResX: 1080\nPlayResY: 1920\nWrapStyle: 2\nScaledBorderAndShadow: yes\n\n"
            "[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, "
            "Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, "
            "MarginR, MarginV, Encoding\n"
            "Style: Cap,Arial Black,80,&H00FFFFFF,&H000000FF,&H40000000,&H40000000,0,0,0,0,100,100,0,0,3,14,0,2,150,150,{mv},1\n\n"
            "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n")
HI = "{{\\c&H15CCFA&\\fscx108\\fscy108}}{w}{{\\c&HFFFFFF&\\fscx100\\fscy100}}"


def highlight_lines(phrase, t0, step):
    """finishing.py-style karaoke: one Dialogue per word, the whole phrase repeated with one word highlighted."""
    words, out = phrase.split(), []
    for k, w in enumerate(words):
        txt = " ".join(HI.format(w=x) if i == k else x for i, x in enumerate(words))
        st, en = t0 + k * step, t0 + (k + 1) * step
        out.append(f"Dialogue: 0,{_t(st)},{_t(en)},Cap,,0,0,0,,{{\\q2\\fs80}}{txt}")
    return out


def _t(s):
    cs = int(round(s * 100))
    return f"{cs // 360000}:{cs // 6000 % 60:02d}:{cs // 100 % 60:02d}.{cs % 100:02d}"


def ass(mv=565, extra=()):
    lines = highlight_lines("SPACE IS SILENT.", 0.0, 0.5) + highlight_lines("BUT ONE BLACK", 1.5, 0.5) + list(extra)
    return ASS_HEAD.format(mv=mv) + "\n".join(lines) + "\n"


def spec(slug, texts, sources=None, seg_sources=None):
    segs = [{"label": f"s{i}", "query": "q", "prompt": "p", "text": t} for i, t in enumerate(texts)]
    for i, src in (seg_sources or {}).items():
        segs[i]["source"] = src
    return {"slug": slug, "title": slug, "sources": sources if sources is not None else [{"title": "A", "url": "https://a.example"}],
            "segments": segs}


BASE_TEXTS = [
    "Space is silent. But one black hole is humming.",
    "The Perseus galaxy cluster sits two hundred and forty million light years away from us.",
    "Hot gas fills the cluster and can carry pressure waves outward from the centre.",
    "Astronomers turned those ripples into sound by scaling them up fifty seven octaves.",
    "What do you think a black hole sounds like?",
]
DISTINCT_TEXTS = [
    "Lakes of blue fire burn on an Indonesian volcano every night.",
    "Sulfuric gas escapes from cracks in the crater at high temperature and pressure.",
    "When it meets the air it ignites and burns with an electric blue flame.",
    "Miners still carry heavy baskets of sulfur up the crater wall by hand.",
    "Would you climb down into the crater at night?",
]


def sh(*args):
    subprocess.run([FF, "-hide_banner", "-loglevel", "error", "-y", *map(str, args)], check=True)


TMP = None
VIDEOS = {}


def setUpModule():
    global TMP
    TMP = Path(tempfile.mkdtemp(prefix="qa_std_test_"))
    src = ["-f", "lavfi", "-i", "testsrc2=s=1080x1920:r=30:d=3", "-f", "lavfi", "-i", "sine=f=440:sample_rate=48000:d=3"]
    for name, kbps in (("hi", 12000), ("mid", 4000), ("lo", 800)):
        out = TMP / f"video_{name}.mp4"
        sh(*src, "-vf", "noise=alls=60:allf=t+u", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
           "-b:v", f"{kbps}k", "-minrate", f"{kbps}k", "-maxrate", f"{kbps}k", "-bufsize", f"{kbps // 2}k",
           "-c:a", "aac", "-ar", "48000", "-shortest", out)
        VIDEOS[name] = out


def tearDownModule():
    shutil.rmtree(TMP, ignore_errors=True)


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(dir=TMP))
        self.specs, self.drafts = self.dir / "specs", self.dir / "drafts"
        self.specs.mkdir()
        self.drafts.mkdir()
        self._saved = (qa_check.SPEC_DIRS, qa_check.STANDARDS_PATH)
        qa_check.SPEC_DIRS = [self.specs, self.drafts]
        qa_check.STANDARDS_PATH = ROOT / "standards.json"

    def tearDown(self):
        qa_check.SPEC_DIRS, qa_check.STANDARDS_PATH = self._saved

    def render(self, slug="testclip", video="hi", ass_text=None, spec_doc=None, render_meta=True):
        folder = self.dir / "renders" / f"{slug}_1796000000"
        folder.mkdir(parents=True)
        shutil.copy(VIDEOS[video], folder / f"{slug}.mp4")  # name must not start with "c"/"bg" (those are scene clips)
        if render_meta:
            (folder / "render.json").write_text(json.dumps({"spec": slug, "voice": "adam", "dry_run": False, "lang": "en",
                                                            "placeholders": [], "scene_starts": [0, 1.0, 2.0]}))
        (folder / "contact_sheet.png").write_bytes(b"x")
        if ass_text is not None:
            (folder / "captions.ass").write_text(ass_text, encoding="utf-8")
        if spec_doc is not None:
            (self.specs / f"{slug}.json").write_text(json.dumps(spec_doc))
        return folder

    @staticmethod
    def check(doc, cid):
        return next((c for c in doc["checks"] if c["id"] == cid), None)


class TestStandardsFile(Base):
    def test_valid_file_loads_and_matches_builtin_defaults(self):
        std, problem = qa_check.load_standards(ROOT / "standards.json")
        self.assertIsNone(problem)
        self.assertEqual(std["version"], "2026-12-06")
        for rid, rule in qa_check.DEFAULT_STANDARDS["rules"].items():
            for k, v in rule.items():
                self.assertEqual(std["rules"][rid][k], v, f"{rid}.{k} differs between standards.json and built-in defaults")
        for rid, rule in json.loads((ROOT / "standards.json").read_text())["rules"].items():
            for k in ("id", "label", "severity", "source", "note"):
                self.assertIn(k, rule, f"{rid} lacks {k}")
            self.assertIn(rule["severity"], ("fail", "warn"))

    def test_missing_file_uses_defaults_and_warns(self):
        qa_check.STANDARDS_PATH = self.dir / "nope.json"
        doc = qa_check.run(self.render(ass_text=ass(), spec_doc=spec("testclip", BASE_TEXTS)))
        self.assertEqual(doc["standards_version"], "builtin-2026-12-06")
        c = self.check(doc, "standards")
        self.assertEqual(c["status"], "warn")
        self.assertIn("missing", c["detail"])
        self.assertEqual(self.check(doc, "format")["label"], "Vertical 1080x1920, 30 fps")

    def test_invalid_file_uses_defaults_and_warns(self):
        bad = self.dir / "bad.json"
        bad.write_text("{not json")
        qa_check.STANDARDS_PATH = bad
        doc = qa_check.run(self.render(ass_text=ass()))
        self.assertEqual(self.check(doc, "standards")["status"], "warn")
        self.assertIn("invalid", self.check(doc, "standards")["detail"])

    def test_valid_file_no_standards_entry_and_thresholds_come_from_file(self):
        doc = qa_check.run(self.render(slug="a1", ass_text=ass()))
        self.assertIsNone(self.check(doc, "standards"))
        self.assertEqual(doc["standards_version"], "2026-12-06")
        custom = json.loads((ROOT / "standards.json").read_text())
        custom["version"] = "test-1"
        custom["rules"]["audio_rate"]["hz"] = 44100  # partial override, everything else merged from defaults
        del custom["rules"]["bitrate"]
        p = self.dir / "custom.json"
        p.write_text(json.dumps(custom))
        qa_check.STANDARDS_PATH = p
        doc = qa_check.run(self.render(slug="a2", ass_text=ass()))
        self.assertEqual(doc["standards_version"], "test-1")
        self.assertEqual(self.check(doc, "audio_rate")["status"], "warn")
        self.assertEqual(self.check(doc, "audio_rate")["label"], "Audio 44.1 kHz")
        self.assertIsNotNone(self.check(doc, "bitrate"))

    def test_overdue_review_warns(self):
        custom = json.loads((ROOT / "standards.json").read_text())
        custom["next_review"] = "2000-01-01"
        p = self.dir / "old.json"
        p.write_text(json.dumps(custom))
        qa_check.STANDARDS_PATH = p
        doc = qa_check.run(self.render(ass_text=ass()))
        self.assertIn("overdue", self.check(doc, "standards")["detail"])

    def test_bad_typed_value_falls_back_and_warns(self):
        custom = json.loads((ROOT / "standards.json").read_text())
        custom["rules"]["audio_rate"]["hz"] = "abc"
        custom["rules"]["format"]["fps"] = 29.97  # a real float must be kept, not truncated
        p = self.dir / "typed.json"
        p.write_text(json.dumps(custom))
        std, problem = qa_check.load_standards(p)
        self.assertEqual(std["rules"]["audio_rate"]["hz"], 48000)
        self.assertEqual(std["rules"]["format"]["fps"], 29.97)
        self.assertIn("audio_rate.hz", problem)
        qa_check.STANDARDS_PATH = p
        doc = qa_check.run(self.render(ass_text=ass()))  # must not crash
        self.assertEqual(self.check(doc, "standards")["status"], "warn")
        self.assertEqual(self.check(doc, "audio_rate")["status"], "pass")


class TestShape(Base):
    def test_qa_json_shape_unchanged_plus_version(self):
        folder = self.render(ass_text=ass(), spec_doc=spec("testclip", BASE_TEXTS))
        doc = qa_check.run(folder)
        on_disk = json.loads((folder / "qa.json").read_text())
        self.assertEqual(doc, on_disk)
        self.assertEqual(set(doc), OLD_KEYS | {"standards_version"})
        for c in doc["checks"]:
            self.assertEqual(set(c), {"id", "label", "status", "detail"})
            self.assertIn(c["status"], ("pass", "warn", "fail"))
        ids = [c["id"] for c in doc["checks"]]
        self.assertEqual(ids[:len(OLD_IDS)], OLD_IDS)  # old checks first, same order; new ones appended
        self.assertEqual(doc["total"], len(doc["checks"]))
        self.assertEqual(doc["passed"] + doc["fails"] + doc["warns"], doc["total"])

    def test_not_a_render_folder(self):
        self.assertIsNone(qa_check.run(self.dir))


class TestBitrate(Base):
    def test_levels(self):
        for name, want in (("hi", "pass"), ("mid", "warn"), ("lo", "fail")):
            with self.subTest(name):
                c = self.check(qa_check.run(self.render(slug=f"b{name}", video=name, ass_text=ass())), "bitrate")
                self.assertEqual(c["status"], want, c["detail"])
                self.assertIn("h264", c["detail"])
                self.assertIn("Mbps", c["detail"])


class TestSafeZone(Base):
    R = qa_check.DEFAULT_STANDARDS["rules"]["safe_zone"]

    def sz(self, text):
        p = self.dir / "c.ass"
        p.write_text(text, encoding="utf-8")
        return qa_check.safe_zone_check(p, self.R)

    def test_house_style_passes(self):
        self.assertEqual(self.sz(ass(565))[0], "pass")

    def test_inside_bottom_band_fails(self):
        st, det = self.sz(ass(150))
        self.assertEqual(st, "fail", det)

    def test_borderline_bottom_warns(self):
        # band 25% of 1920 = 480 px; MarginV 510 - box pad 14 = 496 px clear -> inside the 2% warn margin
        self.assertEqual(self.sz(ass(510))[0], "warn")

    def test_pos_override_into_right_buttons_fails(self):
        st, det = self.sz(ass(565, ["Dialogue: 0,0:00:04.00,0:00:05.00,Cap,,0,0,0,,{\\an5\\pos(1000,900)}LIKE AND SHARE"]))
        self.assertEqual(st, "fail", det)

    def test_an8_top_is_clear_of_bottom_band(self):
        self.assertEqual(self.sz(ass(565, ["Dialogue: 0,0:00:04.00,0:00:05.00,Cap,,0,0,0,,{\\an8}TOP"]))[0], "pass")

    def test_per_line_marginv_override(self):
        st, _ = self.sz(ass(565, ["Dialogue: 0,0:00:04.00,0:00:05.00,Cap,,0,0,100,,LOW LINE"]))
        self.assertEqual(st, "fail")

    def test_no_ass_warns_cannot_check(self):
        c = self.check(qa_check.run(self.render(ass_text=None)), "safe_zone")
        self.assertEqual(c["status"], "warn")
        self.assertIn("cannot check", c["detail"])

    def test_width_estimate_alone_only_warns(self):
        # 30 narrow glyphs at fs 80 estimate wider than the 12% band, but finishing.py fits real glyph width to 740 px,
        # so a margin-laid-out line is never failed on the estimate alone
        st, det = self.sz(ass(565, ["Dialogue: 0,0:00:04.00,0:00:05.00,Cap,,0,0,0,,{\\q2\\fs80}IIIII IIIII IIIII IIIII IIIII"]))
        self.assertEqual(st, "warn", det)
        self.assertIn("estimated", det)

    def test_combining_marks_not_counted(self):
        boxes, _, _ = qa_check.caption_boxes(ass(565, ["Dialogue: 0,0:00:04.00,0:00:05.00,Cap,,0,0,0,,{\\an8}ééé"]))
        self.assertIn(3, [b["chars"] for b in boxes])

    def test_run_reports_fail(self):
        self.assertEqual(self.check(qa_check.run(self.render(ass_text=ass(150))), "safe_zone")["status"], "fail")


class TestCaptionFile(Base):
    def test_missing_then_exported(self):
        folder = self.render(ass_text=ass())
        self.assertEqual(self.check(qa_check.run(folder), "caption_file")["status"], "warn")
        self.assertEqual(captions_export.export(folder)[0], 0)
        self.assertEqual(self.check(qa_check.run(folder), "caption_file")["status"], "pass")


class TestOriginality(Base):
    R = qa_check.DEFAULT_STANDARDS["rules"]["originality"]

    def score(self, other_texts, other_slug="other", where="drafts"):
        (getattr(self, where) / f"{other_slug}.json").write_text(json.dumps(spec(other_slug, other_texts)))
        me = self.specs / "mine.json"
        me.write_text(json.dumps(spec("mine", BASE_TEXTS)))
        return qa_check.originality_check(json.loads(me.read_text()), me, self.R)

    def test_distinct_passes(self):
        st, det = self.score(DISTINCT_TEXTS)
        self.assertEqual(st, "pass")
        self.assertIn("closest: other", det)

    def test_near_duplicate_fails(self):
        near = list(BASE_TEXTS)
        near[-1] = "Which planet would you visit first?"
        st, det = self.score(near)
        self.assertEqual(st, "fail", det)

    def test_partial_overlap_warns(self):
        mixed = BASE_TEXTS[:3] + DISTINCT_TEXTS[:1]  # Jaccard ~0.52
        st, det = self.score(mixed)
        self.assertEqual(st, "warn", det)

    def test_same_slug_and_language_variants_excluded(self):
        st, det = self.score(BASE_TEXTS, other_slug="mine_es", where="specs")
        self.assertEqual(st, "pass", det)
        self.assertIn("no other specs", det)

    def test_run_names_closest(self):
        (self.drafts / "twin.json").write_text(json.dumps(spec("twin", BASE_TEXTS)))
        c = self.check(qa_check.run(self.render(ass_text=ass(), spec_doc=spec("testclip", BASE_TEXTS))), "originality")
        self.assertEqual(c["status"], "fail")
        self.assertIn("twin", c["detail"])
        self.assertIn("1.00", c["detail"])


class TestClaimSources(Base):
    R = qa_check.DEFAULT_STANDARDS["rules"]["claim_sources"]

    def test_none_sourced_warns_and_lists_fact_scenes(self):
        st, det = qa_check.claim_sources_check(spec("x", BASE_TEXTS), self.R)
        self.assertEqual(st, "warn")
        self.assertIn("[2, 3, 4]", det)

    def test_all_sourced_passes_index_or_url(self):
        s = spec("x", BASE_TEXTS, sources=[{"title": "A", "url": "https://a"}, "plain string source"],
                 seg_sources={1: 0, 2: 1, 3: "https://nasa.gov/x"})
        self.assertEqual(qa_check.claim_sources_check(s, self.R)[0], "pass")

    def test_bad_index_counts_as_missing_never_fails(self):
        s = spec("x", BASE_TEXTS, seg_sources={1: 0, 2: 7, 3: True})
        st, det = qa_check.claim_sources_check(s, self.R)
        self.assertEqual(st, "warn")
        self.assertIn("[3, 4]", det)

    def test_hook_and_close_only(self):
        self.assertEqual(qa_check.claim_sources_check(spec("x", BASE_TEXTS[:2]), self.R)[0], "pass")


class TestCaptionsExport(Base):
    def test_srt_merged_numbered_stripped(self):
        folder = self.render(ass_text=ass(565, ["Dialogue: 0,0:00:03.10,0:00:04.00,Cap,,0,0,0,,{\\k20}IS{\\k30} HUMMING\\NLINE TWO"]))
        code, msg = captions_export.export(folder)
        self.assertEqual(code, 0, msg)
        srt = (folder / "captions.srt").read_text(encoding="utf-8")
        self.assertEqual(srt, "1\n00:00:00,000 --> 00:00:01,500\nSPACE IS SILENT.\n\n"
                              "2\n00:00:01,500 --> 00:00:03,000\nBUT ONE BLACK\n\n"
                              "3\n00:00:03,100 --> 00:00:04,000\nIS HUMMING\nLINE TWO\n\n")
        self.assertNotIn("{", srt)
        self.assertNotIn("\\", srt)

    def test_exit_codes(self):
        self.assertEqual(captions_export.export(self.dir / "missing")[0], 2)
        folder = self.render(ass_text=ASS_HEAD.format(mv=565))
        self.assertEqual(captions_export.export(folder)[0], 1)
        self.assertFalse((folder / "captions.srt").exists())

    def test_cli(self):
        folder = self.render(ass_text=ass())
        r = subprocess.run([sys.executable, str(ROOT / "captions_export.py"), str(folder)], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(subprocess.run([sys.executable, str(ROOT / "captions_export.py")], capture_output=True).returncode, 2)


class TestQA1AndQA2(Base):
    def test_qa1_ignores_pace_intermediates_and_prefers_spec_mp4(self):
        # Put a bogus low-bitrate p0.mp4 that sorts before testclip.mp4; QA must pick testclip.mp4
        folder = self.render(slug="testclip", video="hi", ass_text=ass(), spec_doc=spec("testclip", BASE_TEXTS))
        shutil.copy(VIDEOS["lo"], folder / "p0.mp4")
        shutil.copy(VIDEOS["lo"], folder / "c0.mp4")
        shutil.copy(VIDEOS["lo"], folder / "bg.mp4")
        doc = qa_check.run(folder)
        self.assertEqual(Path(doc["video"]).name, "testclip.mp4")
        self.assertEqual(self.check(doc, "bitrate")["status"], "pass")

    def test_qa1_ignores_p0_even_without_render_json(self):
        folder = self.render(slug="zzz_final", video="hi", ass_text=ass(), render_meta=False)
        shutil.copy(VIDEOS["lo"], folder / "p0.mp4")
        doc = qa_check.run(folder)
        self.assertEqual(Path(doc["video"]).name, "zzz_final.mp4")

    def test_qa1_cleanup_intermediates_preserves_final_outputs(self):
        import viral_custom as vc
        folder = self.render(slug="perseus", video="hi", ass_text=ass())
        for fn in ("c0.mp4", "p0.mp4", "p1.mp4", "bg.mp4", "bg_g0.mp4", "s0.jpg", "th0.png", "c0.bg.png"):
            (folder / fn).write_bytes(b"tmp")
        (folder / "licenses.json").write_text("[]")
        vc._cleanup_intermediates(folder)
        for fn in ("c0.mp4", "p0.mp4", "p1.mp4", "bg.mp4", "bg_g0.mp4", "s0.jpg", "th0.png", "c0.bg.png"):
            self.assertFalse((folder / fn).exists(), fn)
        for keep in ("perseus.mp4", "render.json", "contact_sheet.png", "captions.ass", "licenses.json"):
            self.assertTrue((folder / keep).exists(), keep)

    def test_qa2_hero_scene_allows_5s_hook_non_hero_warns_at_4_2s(self):
        s_hero = spec("heroclip", BASE_TEXTS)
        s_hero["segments"][0]["hero"] = True
        f_hero = self.render(slug="heroclip", video="hi", ass_text=ass(), spec_doc=s_hero)
        (f_hero / "render.json").write_text(json.dumps({
            "spec": "heroclip", "voice": "adam", "dry_run": False, "lang": "en",
            "placeholders": [], "scene_starts": [0.0, 4.2, 8.0],
        }))
        c_hero = self.check(qa_check.run(f_hero), "hook")
        self.assertEqual(c_hero["status"], "pass", c_hero)
        self.assertIn("hero", c_hero["label"])

        s_std = spec("stdclip", BASE_TEXTS)
        f_std = self.render(slug="stdclip", video="hi", ass_text=ass(), spec_doc=s_std)
        (f_std / "render.json").write_text(json.dumps({
            "spec": "stdclip", "voice": "adam", "dry_run": False, "lang": "en",
            "placeholders": [], "scene_starts": [0.0, 4.2, 8.0],
        }))
        c_std = self.check(qa_check.run(f_std), "hook")
        self.assertEqual(c_std["status"], "warn", c_std)


if __name__ == "__main__":
    unittest.main()
