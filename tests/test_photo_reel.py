"""Tests for PHOTO-REEL-14 backend (photo_reel.py, qa_check slideshow warning, viral_custom consent gate)."""
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import photo_reel as pr  # noqa: E402
import qa_check as qc  # noqa: E402


def _make_jpeg_with_gps(w=640, h=480):
    im = Image.new("RGB", (w, h), (30, 120, 200))
    exif = im.getexif()
    exif[0x010F] = "TestCamera"
    exif[0x8825] = {1: "N", 2: (30, 0, 0), 3: "W", 4: (97, 0, 0)}  # GPSInfo IFD tag
    buf = io.BytesIO()
    im.save(buf, format="JPEG", exif=exif.tobytes())
    return buf.getvalue()


class TestPhotoIngestion(unittest.TestCase):
    def test_detect_image_type_magic_bytes(self):
        self.assertEqual(pr.detect_image_type(b"\xff\xd8\xff\xe0" + b"\x00" * 16), "jpeg")
        self.assertEqual(pr.detect_image_type(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16), "png")
        self.assertEqual(pr.detect_image_type(b"RIFF\x12\x34\x56\x78WEBP" + b"\x00" * 8), "webp")
        self.assertEqual(pr.detect_image_type(b"\x00\x00\x00\x18ftypheic" + b"\x00" * 8), "heic")
        self.assertIsNone(pr.detect_image_type(b"<html>not an image</html>"))
        self.assertIsNone(pr.detect_image_type(b"#!/bin/sh\nrm -rf /"))

    def test_rejects_oversized_photo(self):
        big = b"\xff\xd8\xff\xe0" + b"\x00" * (pr.MAX_PHOTO_BYTES + 1)
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(ValueError):
                pr.ingest_photo_bytes(big, Path(td) / "photo_01.jpg")

    def test_rejects_fake_extension_bytes(self):
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(ValueError):
                pr.ingest_photo_bytes(b"definitely not a jpeg", Path(td) / "photo_01.jpg")

    def test_strips_exif_and_gps_and_upscales_to_1080_mode_0600(self):
        raw = _make_jpeg_with_gps(640, 480)
        # Sanity: input really has EXIF
        in_im = Image.open(io.BytesIO(raw))
        self.assertTrue(len(in_im.getexif()) > 0)

        with tempfile.TemporaryDirectory() as td:
            dest = Path(td) / "photo_01.jpg"
            info = pr.ingest_photo_bytes(raw, dest)
            self.assertEqual(info["width"], 1080)
            self.assertEqual(stat.S_IMODE(os.stat(dest).st_mode), 0o600)
            out_im = Image.open(dest)
            self.assertEqual(len(out_im.getexif()), 0)
            self.assertIsNone(out_im.info.get("exif"))


class TestPhotoReelDraftAndGates(unittest.TestCase):
    def test_build_draft_maps_photos_credits_and_blocks_uncensored(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            photos = []
            for i in range(1, 4):
                p = td / f"photo_0{i}.jpg"
                pr.ingest_photo_bytes(_make_jpeg_with_gps(1080, 1920), p)
                photos.append({"path": str(p), "caption": f"Scene {i} view", "animate": i == 2})
            manifest = td / "manifest.json"
            manifest.write_text(json.dumps({
                "slug": "bridge_test",
                "topic": "Suspension Bridge Cables",
                "title": "How Bridge Cables Hold Up",
                "facts": [
                    "Each main cable contains thousands of thin steel wires spun together.",
                    "Vertical suspender ropes transfer the roadway weight up to the main cables.",
                    "Massive concrete anchorages pull against the tension at both ends.",
                ],
                "photos": photos,
                "owner_consent": {"at": "2026-12-13T14:00:00Z", "text": "Every recognisable person agreed."},
            }))

            with self.assertRaises(ValueError):
                pr.build_draft_from_manifest(manifest, llm_mode="uncensored", drafts_dir=td / "drafts")

            import script_gen as sg
            fake_llm = mock.Mock()
            fake_llm.started = "local:scriptwriter"
            fake_llm.label.return_value = "local:scriptwriter"
            fake_llm.notes = []
            lines = iter([
                ("These steel cables carry an entire highway across open water.", True),
                ("Thousands of thin steel wires are spun together inside each cable.", True),
                ("Vertical suspender ropes transfer the full roadway weight upward.", True),
                ("Massive concrete anchorages lock that constant tension into bedrock.", True),
                ("Every graceful curve of a suspension bridge is pure tension.", True),
            ])
            with mock.patch.object(sg, "LLM", return_value=fake_llm), \
                 mock.patch.object(sg, "ask", side_effect=lambda *a, **kw: next(lines)):
                out = pr.build_draft_from_manifest(manifest, llm_mode="free", drafts_dir=td / "drafts")

            spec = json.loads(out.read_text())
            self.assertEqual(spec["slug"], "bridge_test_photos")
            self.assertTrue(spec["photo_reel"])
            self.assertTrue(spec["local_only"])
            self.assertTrue(spec["needs_fact_check"])
            self.assertEqual(spec["owner_consent"]["text"], "Every recognisable person agreed.")
            # 1 hook + 3 photos + 1 closing = 5 segments
            self.assertEqual(len(spec["segments"]), 5)
            for sg_item in spec["segments"]:
                self.assertTrue(Path(sg_item["image"]).is_file())
                self.assertEqual(sg_item["credit"]["provider"], "owner")
                self.assertEqual(sg_item["credit"]["license"], "owner's own photo")
            # Only photo 2 (segment index 2) had animate=True -> ai=True
            self.assertTrue(spec["segments"][2].get("ai"))
            self.assertFalse(spec["segments"][1].get("ai"))

    def test_viral_custom_refuses_photo_reel_without_consent(self):
        with tempfile.TemporaryDirectory() as td:
            spec_p = Path(td) / "no_consent.json"
            spec_p.write_text(json.dumps({
                "slug": "no_consent",
                "title": "Test",
                "photo_reel": True,
                "local_only": True,
                "needs_fact_check": True,
                "segments": [{"label": "A", "text": "Hello world.", "image": "/tmp/x.jpg"}],
            }))
            r = subprocess.run(
                [sys.executable, str(ROOT / "viral_custom.py"), "--spec", str(spec_p),
                 "--voice-backend", "edge", "--no-spend", "--allow-unchecked"],
                capture_output=True, text=True, timeout=30,
            )
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("owner_consent", r.stderr + r.stdout)

    def test_slideshow_warning(self):
        still_spec = {
            "segments": [
                {"label": "1", "text": "a", "image": "/tmp/1.jpg"},
                {"label": "2", "text": "b", "image": "/tmp/2.jpg"},
            ]
        }
        st, det = qc.slideshow_check(still_spec, meta={"ai_clips": []})
        self.assertEqual(st, "warn")
        self.assertIn("slideshow", det.lower())

        # With an animated clip -> pass
        st2, _ = qc.slideshow_check(still_spec, meta={"ai_clips": [{"scene": 1}]})
        self.assertEqual(st2, "pass")

        # With a graphic card -> pass
        mixed = {"segments": [{"image": "/tmp/1.jpg"}, {"graphic": {"type": "number"}}]}
        st3, _ = qc.slideshow_check(mixed, meta={"ai_clips": []})
        self.assertEqual(st3, "pass")

    def test_p1_ai_video_uses_owners_pinned_photo_and_records_sha256(self):
        import hashlib
        import ai_video as av

        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            photo = td / "photo_02.jpg"
            pr.ingest_photo_bytes(_make_jpeg_with_gps(1080, 1920), photo)
            expected_sha = hashlib.sha256(photo.read_bytes()).hexdigest()

            spec = {
                "slug": "p1_test_photos",
                "title": "P1 Test",
                "photo_reel": True,
                "local_only": True,
                "segments": [
                    {"label": "HOOK", "text": "Opening line.", "image": str(photo), "source": 0},
                    {
                        "label": "BRIDGE",
                        "text": "Steel cables hold the deck.",
                        "image": str(photo),
                        "ai": True,
                        "prompt": "Subtle cinematic push-in on bridge cable",
                        "source": 0,
                    },
                ],
            }
            spec_p = td / "p1_test_photos.json"
            spec_p.write_text(json.dumps(spec))

            # still_for must return the owner's pinned photo, never None
            self.assertEqual(av.still_for(spec["segments"][1]), photo)

            # estimate must choose i2v (not t2v) with source_image == owner's photo
            est = av.estimate(spec_p, scenes=[2], takes=1)
            self.assertEqual(len(est["scenes"]), 1)
            self.assertEqual(est["scenes"][0]["mode"], "i2v")
            self.assertEqual(Path(est["scenes"][0]["source_image"]), photo)

            # Provenance sha256 matches the owner's photo AND cached_clip_for finds it for P3
            old_cache = av.CACHE
            av.CACHE = td / "ai_cache"
            try:
                fake_mp4 = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 32
                with mock.patch.object(av, "_load_fal_key", return_value="k"), \
                     mock.patch.object(av, "submit", return_value={"request_id": "req-1", "status_url": "https://fal.test/s", "response_url": "https://fal.test/r"}), \
                     mock.patch.object(av, "poll", return_value={"video": {"url": "https://fal.test/out.mp4"}}), \
                     mock.patch.object(av, "download", side_effect=lambda url, dst: Path(dst).write_bytes(fake_mp4)), \
                     mock.patch.object(av, "normalise", side_effect=lambda src, dst, sec, ff=None: Path(dst).write_bytes(Path(src).read_bytes())):
                    res = av.generate(spec_p, scenes=[2], model=None, max_usd=5.0, confirm_spend=True, takes=1)
                prov = json.loads(Path(res[0]["provenance"]).read_text())
                self.assertEqual(prov["source_image_sha256"], expected_sha)
                self.assertEqual(prov["mode"], "i2v")

                # P3: cached_clip_for must find this clip with model=None
                hit = av.cached_clip_for(spec, 2, model=None)
                self.assertIsNotNone(hit)
                self.assertEqual(Path(hit[0]), Path(res[0]["clip"]))
            finally:
                av.CACHE = old_cache


if __name__ == "__main__":
    unittest.main()
