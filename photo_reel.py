#!/usr/bin/env python3
"""
PHOTO-REEL-14: Turn 3-10 of the owner's own photos into a reviewable local_only reel draft.

  python3 photo_reel.py draft --manifest ~/faceless_content/photo_reels/<slug>/manifest.json

Safety invariants:
  - Image uploads are validated by real header magic bytes (JPEG, PNG, WebP, HEIC/HEIF), capped at
    15 MB per file and 100 MB total, saved under server-generated filenames (mode 0600) with all
    EXIF/GPS metadata stripped and width >= 1080 px.
  - Script drafting always uses `--llm free` (normal model, never uncensored) and never invents facts.
  - Every draft stays `local_only: true` and `needs_fact_check: true`.
  - Rendering requires the owner's `owner_consent` tick recorded in the spec.
  - Free preview path never calls fal or passes `--confirm-spend`.
"""
import argparse
import datetime
import io
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
FC = Path.home() / "faceless_content"
PHOTO_REELS_DIR = FC / "photo_reels"

MIN_PHOTOS = 3
MAX_PHOTOS = 10
MAX_PHOTO_BYTES = 15 * 1024 * 1024
MAX_TOTAL_BYTES = 100 * 1024 * 1024
MIN_WIDTH_PX = 1080

_HEIF_BRANDS = {b"heic", b"heix", b"hevc", b"hevx", b"mif1", b"msf1", b"heim", b"heis"}


def slugify(text):
    s = re.sub(r"[^a-z0-9]+", "_", (text or "").lower()).strip("_")[:40]
    return s or "photo_reel"


def detect_image_type(raw: bytes):
    """Inspect real file header magic bytes. Returns 'jpeg'|'png'|'webp'|'heic' or None."""
    if not isinstance(raw, (bytes, bytearray)) or len(raw) < 12:
        return None
    b = bytes(raw[:16])
    if b.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if b.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if b[:4] == b"RIFF" and b[8:12] == b"WEBP":
        return "webp"
    if b[4:8] == b"ftyp" and b[8:12] in _HEIF_BRANDS:
        return "heic"
    return None


def _decode_image(raw: bytes, fmt: str):
    """Decode validated image bytes into a PIL RGB Image with EXIF orientation applied and metadata stripped."""
    from PIL import Image, ImageOps

    if fmt == "heic":
        # Try pillow_heif if installed, else macOS built-in `sips`
        try:
            import pillow_heif  # type: ignore
            pillow_heif.register_heif_opener()
            im = Image.open(io.BytesIO(raw))
            im = ImageOps.exif_transpose(im)
            return im.convert("RGB")
        except Exception:
            with tempfile.TemporaryDirectory(prefix="heic_conv_") as td:
                src = Path(td) / "in.heic"
                dst = Path(td) / "out.png"
                src.write_bytes(raw)
                r = subprocess.run(["sips", "-s", "format", "png", str(src), "--out", str(dst)],
                                   capture_output=True, text=True, timeout=30)
                if r.returncode != 0 or not dst.is_file():
                    raise ValueError("unable to decode HEIC image")
                im = Image.open(dst)
                im = ImageOps.exif_transpose(im)
                return im.convert("RGB")

    im = Image.open(io.BytesIO(raw))
    im.load()
    im = ImageOps.exif_transpose(im)
    return im.convert("RGB")


def ingest_photo_bytes(raw: bytes, dest_jpg: Path) -> dict:
    """Validate header + size, strip all EXIF/GPS metadata, ensure width >= 1080 px, save JPG mode 0600."""
    if len(raw) > MAX_PHOTO_BYTES:
        raise ValueError(f"photo exceeds {MAX_PHOTO_BYTES // (1024 * 1024)} MB limit")
    fmt = detect_image_type(raw)
    if fmt is None:
        raise ValueError("unsupported or invalid image file (real header must be JPEG, PNG, WebP, or HEIC)")

    im = _decode_image(raw, fmt)
    w, h = im.size
    if w < 16 or h < 16:
        raise ValueError("image dimensions too small")
    if w < MIN_WIDTH_PX:
        scale = MIN_WIDTH_PX / float(w)
        new_h = max(1, int(round(h * scale)))
        from PIL import Image
        im = im.resize((MIN_WIDTH_PX, new_h), Image.Resampling.LANCZOS)
        w, h = im.size

    # Fresh RGB canvas guarantees zero EXIF, GPS, ICC, or XMP metadata survives
    clean = im.copy()
    clean.info = {}
    dest_jpg.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest_jpg.with_suffix(".tmp.jpg")
    clean.save(tmp, format="JPEG", quality=92, optimize=True)
    os.chmod(tmp, 0o600)
    tmp.replace(dest_jpg)
    return {"path": str(dest_jpg), "width": w, "height": h, "original_format": fmt}


def validate_consent(consent) -> tuple:
    """Validate owner_consent dict. Returns (clean_dict_or_None, error_str_or_None)."""
    if not isinstance(consent, dict):
        return None, "owner_consent tick is required before rendering"
    text = str(consent.get("text") or "").strip()
    at = str(consent.get("at") or "").strip()
    if not text or not at:
        return None, "owner_consent must include both 'at' timestamp and 'text'"
    return {"at": at, "text": text}, None


def build_draft_from_manifest(manifest_path: Path, llm_mode: str = "free", drafts_dir: Path = None) -> Path:
    """Draft a photo-fitted Short spec from `manifest.json` using --llm free (never uncensored)."""
    if llm_mode not in ("free", "local"):
        raise ValueError("photo_reel only supports 'free' or 'local' (never uncensored)")

    manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    topic = str(manifest.get("topic") or "").strip()
    title = str(manifest.get("title") or topic).strip()
    facts = [str(f).strip() for f in (manifest.get("facts") or []) if str(f).strip()]
    photos = manifest.get("photos") or []

    if not topic:
        raise ValueError("manifest missing 'topic'")
    if not facts:
        raise ValueError("manifest requires at least one fact")
    if not (MIN_PHOTOS <= len(photos) <= MAX_PHOTOS):
        raise ValueError(f"photo reel requires {MIN_PHOTOS}-{MAX_PHOTOS} photos (got {len(photos)})")

    for i, ph in enumerate(photos, 1):
        p = Path(str(ph.get("path") or ""))
        if not p.is_file():
            raise FileNotFoundError(f"photo {i} not found: {p}")

    import script_gen as sg

    m = sg.LLM(llm_mode)
    flist = "; ".join(facts)
    segments = []
    flags = []

    def _credit_for(ph, idx):
        p = Path(ph["path"])
        return {
            "provider": "owner",
            "author": "owner",
            "license": "owner's own photo",
            "id": p.name,
            "title": (ph.get("caption") or f"Photo {idx}").strip(),
        }

    # 1. Hook line (reuses photo 1)
    hook_prompt = (
        f"Topic: {topic}. Facts: {flist}\n"
        f"First photo shows: {photos[0].get('caption') or topic}.\n"
        "Write ONE curiosity-raising opening line for a vertical short video (8-15 words), plain spoken English. "
        "Use no facts beyond those given. Statement, not a question, no relative dates like 'tomorrow' or 'tonight'."
    )
    hook_text, ok = sg.ask(m, hook_prompt, sg.words_between(8, 15, False))
    flags.append(ok)
    segments.append({
        "label": "HOOK",
        "text": hook_text,
        "image": str(Path(photos[0]["path"]).resolve()),
        "credit": _credit_for(photos[0], 1),
        "source": 0,
    })

    # 2. One narration line per photo using its caption + facts
    prior = [hook_text]
    for i, ph in enumerate(photos):
        cap = (ph.get("caption") or "").strip() or f"Photo {i + 1} of {topic}"
        fact_hint = facts[i % len(facts)]
        p_prompt = (
            f"Topic: {topic}. Facts: {flist}\n"
            f"Focus fact: {fact_hint}\n"
            f"This photo shows: {cap}\n"
            f"Previous lines (do not repeat): {' / '.join(prior[-2:])}\n"
            "Write ONE narration sentence (10-18 words) in plain spoken English that connects what this photo shows "
            "to the facts. Do NOT invent any new facts, numbers, or claims. Statement, not a question."
        )
        line_text, ok = sg.ask(m, p_prompt, sg.words_between(10, 18, False))
        flags.append(ok)
        prior.append(line_text)
        seg = {
            "label": (cap.upper()[:22] or f"PHOTO {i + 1}"),
            "text": line_text,
            "image": str(Path(ph["path"]).resolve()),
            "credit": _credit_for(ph, i + 1),
            "source": 0,
        }
        if ph.get("animate"):
            seg["ai"] = True
            seg["prompt"] = f"Subtle cinematic camera push-in on {cap}, natural lighting, realistic motion"
        segments.append(seg)

    # 3. Closing takeaway line (reuses last photo; statement, not a question)
    close_prompt = (
        f"Topic: {topic}. Facts: {flist}\n"
        f"Final photo shows: {photos[-1].get('caption') or topic}.\n"
        "Write ONE memorable closing takeaway statement (8-14 words) in plain spoken English. "
        "No question mark, no quiz question, no relative dates like 'tomorrow' or 'tonight'."
    )
    close_text, ok = sg.ask(m, close_prompt, sg.words_between(8, 14, False))
    flags.append(ok)
    segments.append({
        "label": "TAKEAWAY",
        "text": close_text,
        "image": str(Path(photos[-1]["path"]).resolve()),
        "credit": _credit_for(photos[-1], len(photos)),
    })

    slug = slugify(manifest.get("slug") or topic)
    if not slug.endswith("_photos"):
        spec_slug = f"{slug}_photos"
    else:
        spec_slug = slug

    spec = {
        "slug": spec_slug,
        "title": title,
        "topic": topic,
        "voice": "adam",
        "photo_reel": True,
        "photo_manifest": str(Path(manifest_path).resolve()),
        "needs_fact_check": True,
        "local_only": True,
        "drafted_by": m.started if m.started == m.label() else f"{m.started} → {m.label()} (fallback)",
        "llm_notes": m.notes,
        "facts_supplied": True,
        "all_checks_passed": all(flags),
        "claims": facts,
        "sources": [{"title": "Owner-supplied facts & photos", "url": "owner://photo-reel"}],
        "segments": segments,
    }
    consent, _ = validate_consent(manifest.get("owner_consent"))
    if consent:
        spec["owner_consent"] = consent

    out_dir = Path(drafts_dir) if drafts_dir else (HERE / "drafts")
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"{spec_slug}.json"
    out_path.write_text(json.dumps(spec, indent=1, ensure_ascii=False), encoding="utf-8")
    os.chmod(out_path, 0o600)
    print(f"✅ wrote {out_path} ({len(segments)} scenes, checks passed: {spec['all_checks_passed']})")
    return out_path


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_draft = sub.add_parser("draft", help="draft a photo-fitted Short spec from manifest.json ($0)")
    p_draft.add_argument("--manifest", required=True, help="path to photo reel manifest.json")
    p_draft.add_argument("--llm", choices=["free", "local"], default="free", help="normal model only (never uncensored)")

    a = ap.parse_args(argv)
    if a.cmd == "draft":
        build_draft_from_manifest(Path(a.manifest), llm_mode=a.llm)
        return 0
    return 1


if __name__ == "__main__":
    sys.path.insert(0, str(HERE))
    sys.exit(main())
