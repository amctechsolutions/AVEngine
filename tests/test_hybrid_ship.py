"""Tests for HYBRID-SHIP-06 backend (B1 hero keyframes, B2 hero i2v + takes, B3 motion graphics in renderer)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import ai_video as av
import viral_custom as vc


def _write_json(path: Path, data: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return path


def _make_tiny_mp4(path: Path, dur: float = 1.0) -> Path:
    ff = av.ffmpeg_bin()
    subprocess.run(
        [ff, "-y", "-loglevel", "error", "-f", "lavfi", "-i", f"color=c=black:s=1080x1920:r=30:d={dur}",
         "-c:v", "libx264", "-pix_fmt", "yuv420p", str(path)],
        check=True,
    )
    return path


def test_b1_hero_keyframes_estimate_spend_gate_and_mocked_generate(tmp_path, monkeypatch):
    monkeypatch.setattr(av, "IMG_CACHE", tmp_path / "img_cache")
    monkeypatch.setattr(av, "NO_SPEND", False)
    monkeypatch.delenv("AVENGINE_NO_SPEND", raising=False)

    # Spec with >1 hero scene is rejected
    bad_spec = _write_json(
        tmp_path / "bad.json",
        {"slug": "bad", "segments": [{"hero": True, "text": "a"}, {"hero": True, "text": "b"}]},
    )
    with pytest.raises(av.SpendRefused, match="at most 1 hero"):
        av.estimate_hero_keyframes(bad_spec)

    spec = _write_json(
        tmp_path / "hero.json",
        {
            "slug": "hero_test",
            "segments": [
                {"hero": True, "ai": True, "label": "HERO", "text": "Look at this.", "prompt": "cosmic whirlpool"},
                {"label": "TWO", "text": "Second scene.", "prompt": "stars"},
            ],
        },
    )
    est = av.estimate_hero_keyframes(spec)
    assert est["scene"] == 1
    assert len(est["candidates"]) == 3
    assert est["due_usd"] == pytest.approx(0.12, abs=1e-4)

    # Refuses without confirm_spend
    with pytest.raises(av.SpendRefused):
        av.generate_hero_keyframes(spec, tmp_path / "out", max_usd=0.50, confirm_spend=False)

    # Refuses when over max_usd
    with pytest.raises(av.SpendRefused, match="over the budget"):
        av.generate_hero_keyframes(spec, tmp_path / "out", max_usd=0.05, confirm_spend=True)

    # Refuses when AVENGINE_NO_SPEND is set
    monkeypatch.setenv("AVENGINE_NO_SPEND", "1")
    with pytest.raises(av.SpendRefused, match="no-spend"):
        av.generate_hero_keyframes(spec, tmp_path / "out", max_usd=0.50, confirm_spend=True)
    monkeypatch.delenv("AVENGINE_NO_SPEND", raising=False)

    # Mocked still generation writes cand_1..3.jpg + hero.json and caches
    calls = []

    def fake_still(model, prompt, seed, key):
        calls.append((model, seed))
        return b"\xff\xd8\xff" + bytes([seed % 256]) * 2000

    doc = av.generate_hero_keyframes(spec, tmp_path / "out", max_usd=0.20, confirm_spend=True, still_fn=fake_still)
    assert len(calls) == 3
    assert doc["scene"] == 1
    assert len(doc["candidates"]) == 3
    for k in (1, 2, 3):
        assert (tmp_path / "out" / "hero" / f"cand_{k}.jpg").is_file()
    assert (tmp_path / "out" / "hero" / "hero.json").is_file()

    # Second call hits cache (0 new calls, $0 cost)
    doc2 = av.generate_hero_keyframes(spec, tmp_path / "out2", max_usd=0.20, confirm_spend=True, still_fn=fake_still)
    assert len(calls) == 3
    assert doc2["total_usd"] == 0.0


def test_b2_multitake_estimate_and_picked_hero_clip_resolution(tmp_path, monkeypatch):
    monkeypatch.setattr(av, "CACHE", tmp_path / "ai_cache")
    monkeypatch.setattr(av, "IMG_CACHE", tmp_path / "img_cache")
    spec = _write_json(
        tmp_path / "s.json",
        {
            "slug": "perseus",
            "segments": [
                {"hero": True, "ai": True, "label": "HERO", "text": "Black holes sing.", "prompt": "black hole", "seconds": 4.0}
            ],
        },
    )
    still = tmp_path / "picked.jpg"
    still.write_bytes(b"\xff\xd8\xff" + b"a" * 2000)

    est = av.estimate(spec, model="kling-v3-pro", scenes=[1], takes=2, source_image_override=str(still))
    assert len(est["scenes"]) == 2
    assert est["scenes"][0]["take"] == 1
    assert est["scenes"][1]["take"] == 2
    assert est["scenes"][0]["id"] != est["scenes"][1]["id"]
    assert est["scenes"][0]["mode"] == "i2v"

    # Put a cached picked clip into ai_video.CACHE and desk_state.json
    cid = est["scenes"][1]["id"]
    av.CACHE.mkdir(parents=True, exist_ok=True)
    _make_tiny_mp4(av.CACHE / f"{cid}.mp4", dur=1.0)
    _write_json(av.CACHE / f"{cid}.json", {"id": cid, "model": "kling-v3-pro", "scene": 1, "take": 2})
    desk = _write_json(
        tmp_path / "desk_state.json",
        {"short:spec:perseus": {"hero_take": {"scene": 1, "clip_id": cid}}},
    )
    monkeypatch.setattr(vc, "DESK_STATE", desk)
    picks = vc._load_desk_picks("perseus")
    resolved = vc._resolve_picked_hero_clip(picks, 1)
    assert resolved is not None
    mp4, prov, model = resolved
    assert mp4.name == f"{cid}.mp4"
    assert model == "kling-v3-pro"


def test_b3_graphic_scene_renders_without_stock(tmp_path):
    out = tmp_path / "graphic_scene.mp4"
    graphic = {"type": "number", "value": 274, "unit": "moons", "label": "Saturn"}
    res = vc._render_graphic_scene(graphic, 1.5, out, bg_clip=None)
    assert Path(res).is_file()
    assert Path(res).stat().st_size > 1000


def test_r2_r3_no_spend_ai_video_fallback_cached_clip_and_no_raw_clip_path(tmp_path, monkeypatch):
    monkeypatch.setattr(av, "CACHE", tmp_path / "ai_cache")
    monkeypatch.setattr(av, "IMG_CACHE", tmp_path / "img_cache")
    monkeypatch.setattr(vc, "NO_SPEND", True)

    # R3: raw filesystem path in hero_take.clip is ignored (clip_id -> cache only)
    arbitrary = _make_tiny_mp4(tmp_path / "outside.mp4", dur=0.5)
    assert vc._resolve_picked_hero_clip({"hero_take": {"scene": 1, "clip": str(arbitrary)}}, 1) is None

    spec_dict = {
        "slug": "r2_test",
        "segments": [
            {"hero": True, "ai": True, "label": "HERO", "text": "Opening hook.", "prompt": "whirlpool", "seconds": 3.0},
            {"ai": True, "label": "BROLL", "text": "Second scene.", "prompt": "stars", "seconds": 2.0},
        ],
    }
    spec_path = _write_json(tmp_path / "r2.json", spec_dict)

    # Guard: av.generate must NEVER be called under NO_SPEND
    def forbidden_generate(*args, **kwargs):
        raise AssertionError("av.generate must not be called under NO_SPEND")

    monkeypatch.setattr(av, "generate", forbidden_generate)

    # R2a: --ai-video hero with no pick under NO_SPEND returns None (falls back to still/placeholder, does not crash)
    rec = vc._try_ai_video_scene(spec_dict, str(spec_path), spec_dict["segments"][0], 1, 1.0, tmp_path / "c0.mp4", {}, "hero")
    assert rec is None

    # R2b: --ai-video all with a cached non-hero MiniMax clip uses the cache without calling av.generate
    est = av.estimate(spec_dict, model=None, scenes=[2])
    cid = est["scenes"][0]["id"]
    av.CACHE.mkdir(parents=True, exist_ok=True)
    _make_tiny_mp4(av.CACHE / f"{cid}.mp4", dur=1.0)
    _write_json(av.CACHE / f"{cid}.json", {"id": cid, "model": est["model"], "scene": 2})

    out_c1 = tmp_path / "c1.mp4"
    rec2 = vc._try_ai_video_scene(spec_dict, str(spec_path), spec_dict["segments"][1], 2, 1.0, out_c1, {}, "all")
    assert rec2 is not None
    assert rec2["scene"] == 2
    assert out_c1.is_file()

