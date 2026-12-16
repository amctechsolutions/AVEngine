"""GET-SCRIPT-10: link -> transcript. yt-dlp, whisper and Ollama are mocked; no network."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import get_script as gs

YT_AUTO_VTT = """WEBVTT
Kind: captions
Language: en

00:00:00.160 --> 00:00:02.310 align:start position:0%

Airplane<00:00:00.640><c> windows</c><00:00:01.040><c> used</c><00:00:01.300><c> to</c><00:00:01.500><c> be</c><00:00:01.800><c> square.</c>

00:00:02.310 --> 00:00:02.320 align:start position:0%
Airplane windows used to be square.


00:00:02.320 --> 00:00:04.800 align:start position:0%
Airplane windows used to be square.
Then<00:00:02.700><c> three</c><00:00:03.000><c> planes</c><00:00:03.400><c> broke</c><00:00:03.800><c> apart.</c>
"""


def test_parse_vtt_dedupes_youtube_rolling_lines():
    segs = gs.parse_vtt(YT_AUTO_VTT)
    assert [s["text"] for s in segs] == ["Airplane windows used to be square.", "Then three planes broke apart."]
    assert segs[0]["start"] == 0.16 and segs[1]["start"] == 2.32


def test_parse_vtt_short_timestamps_and_entities():
    segs = gs.parse_vtt("WEBVTT\n\n00:01.000 --> 00:02.500\nFish &amp; chips\n")
    assert segs == [{"start": 1.0, "end": 2.5, "text": "Fish & chips"}]


def test_stats_hook_and_pace():
    segs = [{"start": 0.0, "end": 2.0, "text": "one two three"}, {"start": 2.5, "end": 6.0, "text": "four five six seven"}]
    st = gs.stats(segs, duration=6.0)
    assert st == {"words": 7, "words_per_min": 70, "hook": "one two three four five six seven"}
    assert gs.stats(segs, duration=60)["words_per_min"] == 7


def test_slugify():
    assert gs.slugify("Why Airplane Windows Are Round?!") == "why_airplane_windows_are_round"
    assert gs.slugify("") == "clip"


def test_missing_local_file_exits(tmp_path):
    with pytest.raises(SystemExit):
        gs.fetch(str(tmp_path / "nope.mp4"), tmp_path)


def test_local_file_goes_to_whisper(tmp_path):
    f = tmp_path / "clip.mp4"
    f.write_bytes(b"x")
    meta, segs, audio = gs.fetch(str(f), tmp_path)
    assert segs is None and audio == f and meta["title"] == "clip"


def _fake_run_factory(info, write_vtt=None, write_audio=False):
    calls = []

    def fake_run(cmd, capture_output=True, text=True, timeout=None):
        calls.append(cmd)
        if "-J" in cmd:
            return SimpleNamespace(returncode=0, stdout=json.dumps(info), stderr="")
        out = Path(cmd[cmd.index("-o") + 1]).parent
        if "--skip-download" in cmd and write_vtt:
            (out / "subs.en.vtt").write_text(write_vtt)
        if "bestaudio/best" in cmd and write_audio:
            (out / "audio.m4a").write_bytes(b"x")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    return fake_run, calls


def test_link_with_captions_skips_audio(monkeypatch, tmp_path):
    info = {"title": "T", "id": "abc", "duration": 5, "automatic_captions": {"en": [{}]}, "webpage_url": "https://y/abc"}
    fake, calls = _fake_run_factory(info, write_vtt=YT_AUTO_VTT)
    monkeypatch.setattr(gs, "ytdlp_exe", lambda: "yt-dlp")
    monkeypatch.setattr(gs.subprocess, "run", fake)
    meta, segs, audio = gs.fetch("https://youtube.com/shorts/abc", tmp_path)
    assert audio is None and len(segs) == 2 and meta["engine"] == "captions:en"
    assert not any("bestaudio/best" in c for c in calls)


def test_link_without_captions_downloads_audio_only(monkeypatch, tmp_path):
    info = {"title": "Reel", "id": "r1", "duration": 30}
    fake, calls = _fake_run_factory(info, write_audio=True)
    monkeypatch.setattr(gs, "ytdlp_exe", lambda: "yt-dlp")
    monkeypatch.setattr(gs.subprocess, "run", fake)
    meta, segs, audio = gs.fetch("https://www.instagram.com/reel/r1", tmp_path, cookies="chrome")
    assert segs is None and audio.name == "audio.m4a"
    assert all("--cookies-from-browser" in c for c in calls)


def test_label_speakers_uses_normal_model_only(monkeypatch):
    sent = {}

    class R:
        def raise_for_status(self):
            pass

        def json(self):
            return {"response": json.dumps({"speakers": ["A", "B", "A"]})}

    import requests

    def fake_post(url, timeout=None, json=None):
        sent.update(json)
        return R()

    monkeypatch.setattr(requests, "post", fake_post)
    segs = [{"start": i, "end": i + 1, "text": t} for i, t in enumerate(["hi", "hey", "bye"])]
    note = gs.label_speakers(segs, 2)
    assert sent["model"] == "scriptwriter" and "uncensored" not in sent["model"]
    assert [s["speaker"] for s in segs] == ["A", "B", "A"] and "guessed" in note


def test_label_speakers_rejects_bad_answer(monkeypatch):
    class R:
        def raise_for_status(self):
            pass

        def json(self):
            return {"response": json.dumps({"speakers": ["A"]})}

    import requests
    monkeypatch.setattr(requests, "post", lambda *a, **k: R())
    segs = [{"start": 0, "end": 1, "text": "x"}, {"start": 1, "end": 2, "text": "y"}]
    assert "skipped" in gs.label_speakers(segs, 2)
    assert all("speaker" not in s for s in segs)


def test_main_writes_txt_and_json_and_cleans_temp(monkeypatch, tmp_path):
    f = tmp_path / "talk.mp4"
    f.write_bytes(b"x")
    made = []
    real_mkdtemp = gs.tempfile.mkdtemp
    monkeypatch.setattr(gs.tempfile, "mkdtemp", lambda prefix="": made.append(real_mkdtemp(prefix=prefix)) or made[-1])
    monkeypatch.setattr(gs, "transcribe", lambda audio, model="small": (
        [{"start": 0.5, "end": 2.0, "text": "Hello there."}, {"start": 4.0, "end": 6.0, "text": "General Kenobi."}], "en", 6.0))
    rec = gs.main([str(f), "--out", str(tmp_path / "out")])
    assert rec["engine"] == "whisper:small" and rec["hook"] == "Hello there."
    assert (tmp_path / "out" / "talk.txt").read_text().count("[0:") == 2
    assert json.loads((tmp_path / "out" / "talk.json").read_text())["words"] == 4
    assert not Path(made[0]).exists()


def test_parse_vtt_keeps_spoken_numbers_but_drops_cue_ids():
    vtt = "WEBVTT\n\n1\n00:00.000 --> 00:01.000\nIt happened in\n\n2\n00:01.000 --> 00:02.000\n2015\n"
    assert [s["text"] for s in gs.parse_vtt(vtt)] == ["It happened in", "2015"]
