"""MODEL-SPLIT-09: normal models by default; the uncensored model only when chosen, never as a fallback."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import script_gen as sg


class _Resp:
    def __init__(self, text="ok"):
        self.text = text

    def raise_for_status(self):
        pass

    def json(self):
        return {"response": self.text}


@pytest.fixture
def posted(monkeypatch):
    """Capture which Ollama model each local call goes to; no network."""
    calls = []

    def fake_post(url, timeout=None, json=None, **kw):
        assert url == sg.URL, "only Ollama calls are expected in these tests"
        calls.append(json["model"])
        return _Resp()

    monkeypatch.setattr(sg.requests, "post", fake_post)
    return calls


def keys(monkeypatch, **k):
    monkeypatch.setattr(sg, "load_keys", lambda: dict(k))


def test_default_llm_is_free(monkeypatch):
    seen = {}

    class Stop(Exception):
        pass

    def fake_llm(backend, model=None):
        seen["backend"] = backend
        raise Stop

    monkeypatch.setattr(sg, "LLM", fake_llm)
    monkeypatch.setattr(sys, "argv", ["script_gen.py", "Termite mounds"])
    with pytest.raises(Stop):
        sg.main()
    assert seen["backend"] == "free"


def test_uncensored_resolves_to_uncensored_model(monkeypatch, posted):
    keys(monkeypatch)
    m = sg.LLM("uncensored")
    assert m.model == "scriptwriter-uncensored"
    assert m.started.startswith("uncensored:")
    m("hi", 0.5)
    assert posted == ["scriptwriter-uncensored"]


def test_free_without_keys_uses_normal_local(monkeypatch, posted):
    keys(monkeypatch)
    m = sg.LLM("free")
    assert m.label() == "local:scriptwriter"
    m("hi", 0.5)
    assert posted == ["scriptwriter"]


@pytest.mark.parametrize("backend", ["gemini", "groq"])
def test_missing_cloud_key_falls_back_to_normal(monkeypatch, posted, backend):
    keys(monkeypatch)
    m = sg.LLM(backend)
    assert m.label() == "local:scriptwriter"
    assert "uncensored" not in m.label()


@pytest.mark.parametrize("backend", ["gemini", "groq", "claude"])
def test_cloud_failure_mid_draft_falls_back_to_normal(monkeypatch, posted, backend):
    keys(monkeypatch, gemini="k", groq="k", gemini_model="g", groq_model="q")
    monkeypatch.setattr(sg.shutil, "which", lambda name: "/usr/bin/claude")
    monkeypatch.setattr(sg, "GAP", {"gemini": 0.0, "groq": 0.0, "claude": 0.0})

    def boom(self, prompt, temp):
        raise sg.CloudError("simulated outage")

    monkeypatch.setattr(sg.LLM, backend, boom)
    m = sg.LLM(backend)
    assert m.backend == backend
    m("hi", 0.5)
    assert m.label() == "local:scriptwriter"
    assert posted == ["scriptwriter"]


def test_fallback_target_is_never_uncensored():
    assert sg.LOCAL_MODEL == "scriptwriter"
    assert "uncensored" not in sg.LOCAL_MODEL
    assert sg.UNCENSORED_MODEL != sg.LOCAL_MODEL


def test_local_call_sends_line_only_system_and_no_thinking(monkeypatch):
    sent = {}

    def fake_post(url, timeout=None, json=None, **kw):
        sent.update(json)
        return _Resp()

    monkeypatch.setattr(sg.requests, "post", fake_post)
    keys(monkeypatch)
    for backend in ("local", "uncensored"):
        sent.clear()
        sg.LLM(backend)("hi", 0.5)
        assert sent["think"] is False and sent["system"] == sg.SYSTEM


def test_free_prefers_groq_then_gemini_then_local(monkeypatch, posted):
    keys(monkeypatch, groq="k-groq", gemini="k-gem", groq_model="q-primary", gemini_model="g-secondary")
    monkeypatch.setattr(sg, "GAP", {"gemini": 0.0, "groq": 0.0, "claude": 0.0})
    m = sg.LLM("free")
    assert m.label() == "groq:q-primary"

    calls = []
    def fail_groq(prompt, temp):
        calls.append("groq")
        raise sg.CloudError("HTTP 429")
    def ok_gemini(prompt, temp):
        calls.append("gemini")
        return "Secondary Gemini line."

    monkeypatch.setattr(m, "groq", fail_groq)
    monkeypatch.setattr(m, "gemini", ok_gemini)
    out = m("hi", 0.3)
    assert out == "Secondary Gemini line."
    assert calls == ["groq", "gemini"]
    assert m.label() == "gemini:g-secondary"

    # If secondary Gemini also fails, fall back to normal local (never uncensored)
    def fail_gemini(prompt, temp):
        raise sg.CloudError("HTTP 503")
    monkeypatch.setattr(m, "gemini", fail_gemini)
    m("hi again", 0.3)
    assert m.label() == "local:scriptwriter"
    assert posted == ["scriptwriter"]
