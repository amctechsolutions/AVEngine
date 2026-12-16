"""Tests for ai_video.py. ZERO network: every requests call raises unless a test installs a fake.

Run:  python3 -m pytest -q tests/test_ai_video.py
The fal key is a fake injected through a monkeypatched loader; the real key file is never read.
"""
import json, re, shutil, subprocess, sys
from pathlib import Path

import pytest
import requests

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import ai_video as av  # noqa: E402

FAKE_KEY = "FAKEKEY-1234567890abcdef-SECRET"
REAL_NORMALISE = av.normalise  # captured before the autouse fixture swaps in a fake
FF = shutil.which("ffmpeg") or str(Path.home() / "bin" / "ffmpeg")


def _blocked(*a, **k):
    raise AssertionError("network call attempted without a fake")


@pytest.fixture(autouse=True)
def sandbox(monkeypatch, tmp_path):
    for fn in ("get", "post", "put", "request"):
        monkeypatch.setattr(requests, fn, _blocked)
    monkeypatch.setattr(av, "CACHE", tmp_path / "ai_video_cache")
    monkeypatch.setattr(av, "IMG_CACHE", tmp_path / "image_cache")
    monkeypatch.setattr(av, "NO_SPEND", False)
    monkeypatch.delenv("AVENGINE_NO_SPEND", raising=False)
    monkeypatch.delenv("FAL_KEY", raising=False)
    monkeypatch.setattr(av, "_load_fal_key", lambda: FAKE_KEY)
    monkeypatch.setattr(av, "normalise", _fake_normalise)
    monkeypatch.delitem(sys.modules, "viral_custom", raising=False)
    (tmp_path / "image_cache").mkdir()
    yield


def _fake_normalise(src, dst, seconds, ff=None):
    Path(dst).write_bytes(b"NORMALISED" + Path(src).read_bytes()[:10])
    return Path(dst)


def make_spec(tmp_path, segs=None, name="spec.json"):
    segs = segs if segs is not None else [
        {"label": "A", "text": "one two three four five six seven eight nine ten eleven twelve thirteen", "prompt": "stock scene"},
        {"label": "B", "text": "w " * 13, "prompt": "glowing blue fire at night", "ai": True},
        {"label": "C", "text": "w " * 26, "prompt": "liquid sulfur river", "ai": True},
    ]
    p = tmp_path / name
    p.write_text(json.dumps({"slug": "t", "segments": segs}))
    return p


class FakeResp:
    def __init__(self, code=200, js=None, text="", content=b""):
        self.status_code, self._js, self.text, self._content = code, js, text, content

    def json(self):
        return self._js

    def iter_content(self, n):
        yield self._content

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class FakeFal:
    """Scripted fal queue + CDN. statuses: list of status dicts returned in order (last repeats)."""

    def __init__(self, statuses=None, result=None, submit_code=200, video=b"V" * 5000, cancel_code=202, status_code=200):
        self.statuses = statuses or [{"status": "IN_QUEUE", "queue_position": 1}, {"status": "IN_PROGRESS"}, {"status": "COMPLETED"}]
        self.result = result if result is not None else {"video": {"url": "https://cdn.example/v.mp4"}}
        self.submit_code, self.video, self.cancel_code, self.status_code = submit_code, video, cancel_code, status_code
        self.calls, self.payloads, self.n = [], [], 0

    def post(self, url, json=None, headers=None, timeout=None):
        self.calls.append(("POST", url, dict(headers or {})))
        self.payloads.append(json)
        if self.submit_code >= 400:
            return FakeResp(self.submit_code, text=f"bad request for key {FAKE_KEY}")
        base = "https://queue.fal.run/owner/app/requests/rid1"
        return FakeResp(200, {"request_id": "rid1", "status_url": base + "/status", "response_url": base,
                              "cancel_url": base + "/cancel", "queue_position": 0})

    def get(self, url, headers=None, timeout=None, stream=False):
        self.calls.append(("GET", url, dict(headers or {})))
        if url.endswith("/status"):
            st = self.statuses[min(self.n, len(self.statuses) - 1)]
            self.n += 1
            return FakeResp(self.status_code, st)
        if url.startswith("https://queue.fal.run"):
            return FakeResp(200, self.result)
        return FakeResp(200, content=self.video)

    def put(self, url, headers=None, timeout=None):
        self.calls.append(("PUT", url, dict(headers or {})))
        return FakeResp(self.cancel_code, {})

    def install(self, mp):
        mp.setattr(requests, "post", self.post)
        mp.setattr(requests, "get", self.get)
        mp.setattr(requests, "put", self.put)
        return self


# ---------- models file ----------

def test_models_file_is_consistent():
    m = av.load_models()
    assert m["default"] in m["models"] and m["best_quality"] in m["models"]
    for name, mm in m["models"].items():
        assert mm["price_per_second_usd"] > 0, name
        assert mm["endpoints"]["i2v"], name
        assert mm["durations"]["type"] in ("enum", "range"), name
        assert mm["duration_format"] in ("string", "int", "float", "s_suffix"), name
        assert mm["sources"] and mm["checked"] and "verify" in mm, name
    for name in (m["default"], m["best_quality"]):  # defaults must cover scenes with no still
        assert m["models"][name]["endpoints"]["t2v"]


def test_style_matches_viral_custom():
    try:
        import viral_custom
    except Exception as e:  # heavy renderer deps missing: nothing to compare against
        pytest.skip(f"viral_custom not importable: {e}")
    assert av.STYLE == viral_custom.STYLE


# ---------- estimate maths ----------

def test_allowed_seconds_rounding():
    enum = {"durations": {"type": "enum", "values": [5, 10]}}
    assert av.allowed_seconds(enum, 3.2) == (5.0, False)
    assert av.allowed_seconds(enum, 5.0) == (5.0, False)
    assert av.allowed_seconds(enum, 5.01) == (10.0, False)
    assert av.allowed_seconds(enum, 12) == (10.0, True)
    rng = {"durations": {"type": "range", "min": 3, "max": 15, "step": 1}}
    assert av.allowed_seconds(rng, 1.0) == (3.0, False)
    assert av.allowed_seconds(rng, 6.2) == (7.0, False)
    assert av.allowed_seconds(rng, 20) == (15.0, True)
    flt = {"durations": {"type": "range", "min": 2, "max": 10, "step": 0.1}}
    assert av.allowed_seconds(flt, 3.76) == (3.8, False)
    assert av.allowed_seconds(flt, 4.0) == (4.0, False)


def test_scene_seconds_sources(tmp_path):
    spec = {"segments": [{"text": "a " * 26}, {"text": "x", "seconds": 4.5}, {"text": ""}, {"text": "a " * 13}]}
    assert av.scene_seconds(spec, 0) == (round(26 / av.WPS + av.FADE, 2), "words")
    assert av.scene_seconds(spec, 1) == (4.5, "spec")
    assert av.scene_seconds(spec, 2) == (av.DEFAULT_SECONDS, "default")
    assert av.scene_seconds(spec, 3) == (round(13 / av.WPS, 2), "words")  # last scene: no crossfade


def test_estimate_totals_and_modes(tmp_path):
    spec = make_spec(tmp_path)
    est = av.estimate(spec, "kling-v2.6-pro")
    assert [r["scene"] for r in est["scenes"]] == [2, 3]
    # scene 2: 13 words / 2.6 + 0.3 = 5.3 s -> 10 s ; scene 3 (last): 26/2.6 = 10.0 s -> 10 s
    assert [r["seconds"] for r in est["scenes"]] == [10.0, 10.0]
    assert est["total_usd"] == pytest.approx(20 * 0.07)
    assert all(r["mode"] == "t2v" for r in est["scenes"])
    assert est["due_usd"] == est["total_usd"]
    est2 = av.estimate(spec, "kling-v2.6-pro", seconds=4)
    assert est2["total_usd"] == pytest.approx(2 * 5 * 0.07)


def test_estimate_prefers_cached_still(tmp_path):
    import hashlib
    spec = make_spec(tmp_path)
    h = hashlib.sha256(("glowing blue fire at night" + av.STYLE).encode()).hexdigest()[:16]
    (av.IMG_CACHE / f"runpod_{h}.jpg").write_bytes(b"\xff" * 20000)
    est = av.estimate(spec)
    assert est["scenes"][0]["mode"] == "i2v" and est["scenes"][0]["source_image"].endswith(f"runpod_{h}.jpg")
    assert est["scenes"][1]["mode"] == "t2v"
    (av.IMG_CACHE / f"runpod_{h}.jpg").write_bytes(b"tiny")  # under 10 kB = not an approved still
    assert av.estimate(spec)["scenes"][0]["mode"] == "t2v"


def test_estimate_aliases_and_default():
    m = av.load_models()
    assert av.get_model(None)[0] == m["default"]
    assert av.get_model("best_quality")[0] == m["best_quality"]


# ---------- refusals (all must happen before the key loader or any HTTP) ----------

@pytest.fixture
def key_must_not_load(monkeypatch):
    def boom():
        raise AssertionError("key loaded before the gate passed")
    monkeypatch.setattr(av, "_load_fal_key", boom)


def test_refuse_without_confirm(tmp_path, key_must_not_load):
    with pytest.raises(av.SpendRefused, match="confirm"):
        av.generate(make_spec(tmp_path), None, None, 100.0)


def test_refuse_over_budget(tmp_path, key_must_not_load):
    with pytest.raises(av.SpendRefused, match="over the budget"):
        av.generate(make_spec(tmp_path), None, "kling-v3-pro", 0.10, confirm_spend=True)


def test_refuse_missing_budget(tmp_path, key_must_not_load):
    with pytest.raises(av.SpendRefused, match="max_usd"):
        av.generate(make_spec(tmp_path), None, None, None, confirm_spend=True)


@pytest.mark.parametrize("val", ["1", "true", "yes"])
def test_refuse_env_no_spend(tmp_path, monkeypatch, key_must_not_load, val):
    monkeypatch.setenv("AVENGINE_NO_SPEND", val)
    with pytest.raises(av.SpendRefused, match="AVENGINE_NO_SPEND"):
        av.generate(make_spec(tmp_path), None, None, 100.0, confirm_spend=True)


def test_refuse_module_and_viral_custom_flags(tmp_path, monkeypatch, key_must_not_load):
    monkeypatch.setattr(av, "NO_SPEND", True)
    with pytest.raises(av.SpendRefused, match="no-spend"):
        av.generate(make_spec(tmp_path), None, None, 100.0, confirm_spend=True)
    monkeypatch.setattr(av, "NO_SPEND", False)
    fake_vc = type(sys)("viral_custom")
    fake_vc.NO_SPEND, fake_vc.DRY_RUN = False, True
    monkeypatch.setitem(sys.modules, "viral_custom", fake_vc)
    with pytest.raises(av.SpendRefused, match="viral_custom"):
        av.generate(make_spec(tmp_path), None, None, 100.0, confirm_spend=True)
    monkeypatch.delitem(sys.modules, "viral_custom")
    fake_main = type(sys)("__main__")  # the renderer run as a script: python3 viral_custom.py --no-spend
    fake_main.__file__, fake_main.NO_SPEND, fake_main.DRY_RUN = str(ROOT / "viral_custom.py"), True, False
    monkeypatch.setitem(sys.modules, "__main__", fake_main)
    with pytest.raises(av.SpendRefused, match="viral_custom"):
        av.generate(make_spec(tmp_path), None, None, 100.0, confirm_spend=True)


def test_refuse_unknown_model(tmp_path, key_must_not_load):
    with pytest.raises(av.SpendRefused, match="unknown model"):
        av.generate(make_spec(tmp_path), None, "sora-9000", 100.0, confirm_spend=True)


def test_refuse_no_ai_scenes(tmp_path, key_must_not_load):
    spec = make_spec(tmp_path, [{"text": "hi", "prompt": "x"}])
    with pytest.raises(av.SpendRefused, match="no ai scenes"):
        av.generate(spec, None, None, 100.0, confirm_spend=True)


def test_refuse_non_ai_or_missing_scene(tmp_path, key_must_not_load):
    with pytest.raises(av.SpendRefused, match="not marked"):
        av.generate(make_spec(tmp_path), [1], None, 100.0, confirm_spend=True)
    with pytest.raises(av.SpendRefused, match="does not exist"):
        av.generate(make_spec(tmp_path), [9], None, 100.0, confirm_spend=True)


def test_refuse_i2v_only_model_without_still(tmp_path, key_must_not_load):
    with pytest.raises(av.SpendRefused, match="no usable endpoint"):
        av.generate(make_spec(tmp_path), None, "wan-3.0", 100.0, confirm_spend=True)


# ---------- queue success / failure / timeout ----------

def test_generate_success_writes_provenance(tmp_path, monkeypatch):
    fal = FakeFal().install(monkeypatch)
    res = av.generate(make_spec(tmp_path), [2], "kling-v2.6-pro", 1.00, confirm_spend=True, sleep=lambda s: None, log=lambda *a: None)
    assert len(res) == 1 and Path(res[0]["clip"]).exists()
    prov = json.loads(Path(res[0]["provenance"]).read_text())
    for k in ("model", "endpoint", "prompt", "seconds", "usd_estimate", "created", "source_image"):
        assert k in prov
    assert prov["model"] == "kling-v2.6-pro" and prov["endpoint"] == "fal-ai/kling-video/v2.6/pro/text-to-video"
    assert prov["seconds"] == 10.0 and prov["usd_estimate"] == pytest.approx(0.7) and prov["source_image"] is None
    p = fal.payloads[0]
    assert p["duration"] == "10" and p["aspect_ratio"] == "9:16" and p["generate_audio"] is False
    assert fal.calls[0][1] == "https://queue.fal.run/fal-ai/kling-video/v2.6/pro/text-to-video"
    assert fal.calls[0][2]["Authorization"] == f"Key {FAKE_KEY}"
    cdn = [c for c in fal.calls if c[1].startswith("https://cdn.example")]
    assert cdn and "Authorization" not in cdn[0][2]  # key never sent to the CDN
    assert not list(av.CACHE.glob("*.pending.json"))
    # second run: cache hit, no HTTP, no key
    monkeypatch.setattr(av, "_load_fal_key", lambda: (_ for _ in ()).throw(AssertionError("key read on cache hit")))
    for fn in ("get", "post", "put"):
        monkeypatch.setattr(requests, fn, _blocked)
    res2 = av.generate(make_spec(tmp_path), [2], "kling-v2.6-pro", 0.01, confirm_spend=True, sleep=lambda s: None, log=lambda *a: None)
    assert res2[0]["cached"] is True  # due_usd is 0 so even a 1-cent budget passes


def test_generate_i2v_payload_uses_still(tmp_path, monkeypatch):
    import hashlib
    h = hashlib.sha256(("glowing blue fire at night" + av.STYLE).encode()).hexdigest()[:16]
    (av.IMG_CACHE / f"{h}.jpg").write_bytes(b"\xff\xd8" + b"\x00" * 20000)
    fal = FakeFal().install(monkeypatch)
    res = av.generate(make_spec(tmp_path), [2], "kling-v3-pro", 1.00, confirm_spend=True, sleep=lambda s: None, log=lambda *a: None)
    p = fal.payloads[0]
    assert p["start_image_url"].startswith("data:image/jpeg;base64,") and "aspect_ratio" not in p and p["duration"] == "6"
    prov = json.loads(Path(res[0]["provenance"]).read_text())
    assert prov["mode"] == "i2v" and prov["source_image"].endswith(f"{h}.jpg") and prov["source_image_sha256"]


def test_poll_failure_reported(tmp_path, monkeypatch):
    FakeFal(statuses=[{"status": "IN_PROGRESS"}, {"status": "COMPLETED", "error": "content policy", "error_type": "safety"}]).install(monkeypatch)
    with pytest.raises(av.FalError, match="content policy"):
        av.generate(make_spec(tmp_path), [2], None, 1.00, confirm_spend=True, sleep=lambda s: None, log=lambda *a: None)
    assert not list(av.CACHE.glob("*.mp4")) and not list(av.CACHE.glob("*.pending.json"))


def test_poll_timeout_cancels_and_keeps_pending(tmp_path, monkeypatch):
    fal = FakeFal(statuses=[{"status": "IN_QUEUE"}]).install(monkeypatch)
    t = iter(range(0, 10000, 100))
    with pytest.raises(av.PollTimeout):
        av.generate(make_spec(tmp_path), [2], None, 1.00, confirm_spend=True, poll_timeout=250,
                    sleep=lambda s: None, clock=lambda: next(t), log=lambda *a: None)
    assert any(c[0] == "PUT" and c[1].endswith("/cancel") for c in fal.calls)
    assert len(list(av.CACHE.glob("*.pending.json"))) == 1
    # rerun resumes the same request id instead of submitting (and paying) again
    fal2 = FakeFal().install(monkeypatch)
    av.generate(make_spec(tmp_path), [2], None, 1.00, confirm_spend=True, sleep=lambda s: None, log=lambda *a: None)
    assert not any(c[0] == "POST" for c in fal2.calls)
    assert not list(av.CACHE.glob("*.pending.json"))


def test_poll_unit_success_and_bad_status(monkeypatch):
    job = {"request_id": "r", "status_url": "https://queue.fal.run/o/a/requests/r/status",
           "response_url": "https://queue.fal.run/o/a/requests/r", "cancel_url": "https://queue.fal.run/o/a/requests/r/cancel"}
    FakeFal().install(monkeypatch)
    assert av.poll(job, FAKE_KEY, sleep=lambda s: None)["video"]["url"]
    FakeFal(statuses=[{"status": "WEIRD"}]).install(monkeypatch)
    with pytest.raises(av.GenerationFailed, match="unexpected status"):
        av.poll(job, FAKE_KEY, sleep=lambda s: None)


def test_result_without_video_url(tmp_path, monkeypatch):
    FakeFal(result={"images": []}).install(monkeypatch)
    with pytest.raises(av.GenerationFailed, match="video.url"):
        av.generate(make_spec(tmp_path), [2], None, 1.00, confirm_spend=True, sleep=lambda s: None, log=lambda *a: None)


# ---------- key hygiene ----------

def test_key_never_in_output(tmp_path, monkeypatch, capsys):
    logs = []
    FakeFal(submit_code=401).install(monkeypatch)  # error body echoes the key
    with pytest.raises(av.GenerationFailed) as ei:
        av.generate(make_spec(tmp_path), [2], None, 1.00, confirm_spend=True, sleep=lambda s: None, log=logs.append)
    assert FAKE_KEY not in str(ei.value)
    FakeFal(statuses=[{"status": "COMPLETED", "error": f"boom {FAKE_KEY}"}]).install(monkeypatch)
    with pytest.raises(av.GenerationFailed) as ei:
        av.generate(make_spec(tmp_path), [2], None, 1.00, confirm_spend=True, sleep=lambda s: None, log=logs.append)
    assert FAKE_KEY not in str(ei.value)
    FakeFal().install(monkeypatch)
    res = av.generate(make_spec(tmp_path), [2], None, 1.00, confirm_spend=True, sleep=lambda s: None, log=logs.append)
    out = capsys.readouterr()
    blob = out.out + out.err + "\n".join(map(str, logs)) + Path(res[0]["provenance"]).read_text()
    for f in av.CACHE.iterdir():
        blob += f.read_bytes().decode("latin-1")
    assert FAKE_KEY not in blob


def test_cli_key_never_in_stderr(tmp_path, monkeypatch, capsys):
    FakeFal(submit_code=500).install(monkeypatch)
    rc = av.main(["generate", str(make_spec(tmp_path)), "--scenes", "2", "--max-usd", "1", "--confirm-spend"])
    out = capsys.readouterr()
    assert rc == 4 and FAKE_KEY not in out.out + out.err


# ---------- CLI ----------

def test_cli_estimate_and_unconfirmed(tmp_path, monkeypatch, capsys, key_must_not_load):
    spec = str(make_spec(tmp_path))
    assert av.main(["estimate", spec, "--model", "kling-v2.6-pro"]) == 0
    assert "total $1.40" in capsys.readouterr().out
    assert av.main(["generate", spec, "--scenes", "2"]) == 2
    assert "--confirm-spend" in capsys.readouterr().out
    assert av.main(["generate", spec, "--model", "nope", "--confirm-spend", "--max-usd", "9"]) == 3


# ---------- ffmpeg normalise (real, local, free) ----------

@pytest.mark.skipif(not Path(FF).exists(), reason="ffmpeg not installed")
def test_normalise_real_ffmpeg(tmp_path):
    src = tmp_path / "src.mp4"
    subprocess.run([FF, "-y", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=size=720x1280:rate=24:duration=2",
                    "-f", "lavfi", "-i", "sine=duration=2", "-shortest", "-pix_fmt", "yuv420p", str(src)], check=True)
    for secs in (1.5, 3.2):  # trim, and extend by holding the last frame
        dst = tmp_path / f"o{secs}.mp4"
        REAL_NORMALISE(src, dst, secs, FF)
        info = subprocess.run([FF, "-hide_banner", "-i", str(dst), "-map", "0:v", "-f", "null", "-"],
                              capture_output=True, text=True).stderr  # no ffprobe on this Mac: parse ffmpeg's report
        streams = [l for l in info.splitlines() if "Stream #0:" in l and "Input" not in l][:2]
        assert "Audio:" not in info.split("Stream mapping")[0]  # audio stripped
        assert "1080x1920" in streams[0] and " 30 fps" in streams[0]
        frames = int(re.findall(r"frame=\s*(\d+)", info)[-1])
        assert frames == round(secs * 30)


def test_timeout_cancel_200_forgets_request(tmp_path, monkeypatch):
    FakeFal(statuses=[{"status": "IN_QUEUE"}], cancel_code=200).install(monkeypatch)
    t = iter(range(0, 10000, 100))
    with pytest.raises(av.FalError, match="cancelled"):
        av.generate(make_spec(tmp_path), [2], None, 1.00, confirm_spend=True, poll_timeout=250,
                    sleep=lambda s: None, clock=lambda: next(t), log=lambda *a: None)
    assert not list(av.CACHE.glob("*.pending.json"))


def test_resume_of_vanished_request_clears_pending(tmp_path, monkeypatch):
    t = iter(range(0, 10000, 100))
    FakeFal(statuses=[{"status": "IN_PROGRESS"}], cancel_code=400).install(monkeypatch)
    with pytest.raises(av.PollTimeout):
        av.generate(make_spec(tmp_path), [2], None, 1.00, confirm_spend=True, poll_timeout=250,
                    sleep=lambda s: None, clock=lambda: next(t), log=lambda *a: None)
    assert len(list(av.CACHE.glob("*.pending.json"))) == 1
    FakeFal(status_code=404).install(monkeypatch)
    with pytest.raises(av.FalError, match="not found"):
        av.generate(make_spec(tmp_path), [2], None, 1.00, confirm_spend=True, sleep=lambda s: None, log=lambda *a: None)
    assert not list(av.CACHE.glob("*.pending.json"))  # next run may resubmit


def test_float_duration_priced_conservatively():
    _, m = av.get_model("minimax-h3-max-turbo")
    assert av.priced_seconds(m, 3.8) == 5.0   # ceil(3.8 + 0.7)
    assert av.priced_seconds(m, 4.3) == 5.0
    _, k = av.get_model("kling-v3-pro")
    assert av.priced_seconds(k, 4.0) == 4.0
