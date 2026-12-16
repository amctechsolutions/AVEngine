"""Owner 12-12: "Uncensored is only for local, it won't go to channel". youtube_publish.gates() must refuse such specs."""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import youtube_publish as yp  # noqa: E402


def _gates(tmp_path, monkeypatch, drafted_by):
    (tmp_path / "specs").mkdir()
    (tmp_path / "specs" / "edgy.json").write_text(json.dumps({"slug": "edgy", "drafted_by": drafted_by}))
    monkeypatch.setattr(yp, "HERE", tmp_path)
    monkeypatch.setattr(yp, "STATE", tmp_path / "desk_state.json")
    monkeypatch.setattr(yp, "newest_render", lambda slug: (None, None, None))
    ok, problems, _ = yp.gates("edgy")
    return ok, problems


def test_uncensored_spec_never_uploads(tmp_path, monkeypatch):
    ok, problems = _gates(tmp_path, monkeypatch, "Uncensored:x → local:scriptwriter (fallback)")   # any uncensored line counts
    assert ok is False
    assert any("uncensored model" in p for p in problems)


def test_normal_spec_has_no_uncensored_problem(tmp_path, monkeypatch):
    ok, problems = _gates(tmp_path, monkeypatch, "local:scriptwriter")
    assert not any("uncensored" in p for p in problems)
