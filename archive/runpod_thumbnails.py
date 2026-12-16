#!/usr/bin/env python3
"""
YouTube thumbnail generation on the existing on-demand RunPod FLUX/SDXL pod.
Reuses FluxPodSession from runpod_images.py — same cost-safety pattern
(pod terminated in a finally/atexit/signal handler, dead-man timer, balance
check before launch). This script does NOT start a second kind of pod; it
just asks the same session for 1280x720 images instead of 1080x1920 B-roll.

  python3 runpod_thumbnails.py --spec specs/agentforce_first_agent_demo.json --variants 3
  python3 runpod_thumbnails.py --prompt "..." --out thumbnails/custom.jpg

Thumbnails are generated WITHOUT title text baked in (image models render
legible text poorly) — overlay the title locally with Pillow afterward.
"""
import argparse
import json
import time
from pathlib import Path

from runpod_images import FluxPodSession, balance

OUT_DIR = Path(__file__).with_name("thumbnails")


def load_prompt_from_spec(spec_path: Path) -> tuple[str, str]:
    spec = json.loads(spec_path.read_text())
    prompt = spec.get("thumbnail_prompt")
    if not prompt:
        raise SystemExit(f"{spec_path} has no 'thumbnail_prompt' field — add one or pass --prompt directly.")
    return spec.get("slug", spec_path.stem), prompt


def main():
    ap = argparse.ArgumentParser()
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--spec", type=Path, help="Course/short spec JSON with a thumbnail_prompt field")
    src.add_argument("--prompt", type=str, help="Raw prompt, skip spec lookup")
    ap.add_argument("--slug", type=str, default="thumbnail", help="Used for output filenames when --prompt is given")
    ap.add_argument("--variants", type=int, default=3, help="Number of seed variants to generate in one pod session")
    ap.add_argument("--width", type=int, default=1280)
    ap.add_argument("--height", type=int, default=720)
    ap.add_argument("--out", type=Path, help="Single explicit output path (overrides --variants to 1)")
    a = ap.parse_args()

    if a.spec:
        slug, prompt = load_prompt_from_spec(a.spec)
    else:
        slug, prompt = a.slug, a.prompt

    OUT_DIR.mkdir(exist_ok=True)
    variants = 1 if a.out else a.variants

    b0 = balance()
    print(f"RunPod balance: ${b0:.2f}")
    with FluxPodSession() as s:
        t0 = time.time()
        for i in range(variants):
            out = a.out if a.out else OUT_DIR / f"{slug}_{i+1}.jpg"
            s.image(prompt, out, seed=100 + i, width=a.width, height=a.height)
            print(f"  variant {i+1}/{variants} -> {out}")
        print(f"generated {variants} thumbnail(s) in {time.time()-t0:.1f}s")
    print(f"spent approx ${b0 - balance():.3f}")


if __name__ == "__main__":
    main()
