#!/usr/bin/env python3
"""
Script drafter. FACTS come in, the model only PHRASES them, one scene per call, each call validated and retried.
Whatever the model, the draft stays local_only + needs_fact_check: the owner verifies every claim.

  python3 script_gen.py "Termite mounds" --facts facts.txt        # facts.txt: one verified fact per line (recommended)
  python3 script_gen.py "Termite mounds"                          # model brainstorms facts itself (UNRELIABLE, flagged)
  --llm free    (default) groq if its key exists, else gemini, else local   (also what auto_pipeline.py uses)
  --llm local   Ollama on this Mac, model "scriptwriter" (normal Gemma 4); free, offline, slow on this machine
  --llm uncensored  Ollama, model "scriptwriter-uncensored" (abliterated Gemma 4). ONLY when chosen explicitly:
                it is never a fallback, and drafted_by starts with "uncensored:" so the draft shows it (MODEL-SPLIT-09)
  --llm gemini  Google Gemini Flash, FREE tier key  "gemini"  in ~/.ai_video_keys.json
  --llm groq    Groq free tier,           key  "groq"    in ~/.ai_video_keys.json
  --llm claude  `claude -p` on the owner's Claude plan (uses plan quota; never an API key) — for final scripts, by hand
Optional keys-file overrides: "gemini_model", "groq_model" (otherwise picked from the provider's model list at run time).
Zero spend: create the Gemini key in a Google project WITHOUT billing, and keep Groq on the Free plan (no card);
then a limit hit is a 429, never a charge. Any cloud failure falls back to the NORMAL local model for the rest of the draft.
Style: lines from APPROVED shorts (/studio: Posted, or Ready + fact-check signed; spec in specs/) are shown as tone examples,
newest 4, never their facts; a line that copies an example's wording is rejected. --no-style turns this off.
Only the topic, the fact sentences and those approved (public) lines are sent; never keys or personal data.
Output: drafts/<slug>.json with local_only + needs_fact_check; viral_custom.py renders it only into local_only/.
"""
import argparse, json, os, re, requests, shutil, subprocess, tempfile, time
from pathlib import Path

HERE = Path(__file__).parent
URL = "http://localhost:11434/api/generate"
KEYS_FILE = Path.home() / ".ai_video_keys.json"
GEMINI = "https://generativelanguage.googleapis.com/v1beta"
GROQ = "https://api.groq.com/openai/v1"
GROQ_PREFER = ["openai/gpt-oss-120b", "qwen/qwen3.6-27b", "openai/gpt-oss-20b"]
LOCAL_MODEL = "scriptwriter"                       # normal model: the only fallback
UNCENSORED_MODEL = "scriptwriter-uncensored"       # abliterated: explicit --llm uncensored only, never a fallback
OLLAMA_BACKENDS = ("local", "uncensored")
SYSTEM = "You are a narrow text tool for a science video script. Reply with ONLY the requested line: no preamble, no labels, no markdown."
GAP = {"gemini": 4.0, "groq": 2.0, "claude": 0.0}  # min seconds between cloud calls (free-tier rate limits)
ABSTRACT = {"concept", "idea", "mystery", "science", "nature", "power", "history", "life", "world", "thing", "wonder", "secret"}


class CloudError(Exception):
    pass


def load_keys():
    try:
        return json.loads(KEYS_FILE.read_text())
    except Exception:
        return {}


def http(method, url, key_header, **kw):
    """Cloud call with bounded retries on free-tier limits (429/5xx). Never logs headers."""
    for attempt in range(2):
        try:
            r = requests.request(method, url, headers=key_header, timeout=30, **kw)
        except requests.RequestException as e:
            err = f"network: {type(e).__name__}"
        else:
            if r.ok:
                return r.json()
            err = f"HTTP {r.status_code}"
            if r.status_code not in (429, 500, 502, 503, 504):
                raise CloudError(err)
            ra = r.headers.get("retry-after", "")
            if ra.replace(".", "", 1).isdigit():
                time.sleep(min(float(ra), 15)); continue
        if attempt == 0:
            time.sleep(4)
    raise CloudError(err + " (after retries)")


def pick_gemini(key):
    names = [m["name"].split("/", 1)[1] for m in http("GET", f"{GEMINI}/models?pageSize=1000", {"x-goog-api-key": key}).get("models", [])
             if "generateContent" in m.get("supportedGenerationMethods", [])]
    bad = ("lite", "image", "tts", "live", "audio", "preview", "exp", "embedding", "thinking", "native")
    best = [(float(m.group(1)), -len(n), n) for n in names if not any(b in n for b in bad)
            for m in [re.match(r"gemini-(\d+(?:\.\d+)?)-flash", n)] if m]
    if best:
        return max(best)[2]
    if "gemini-flash-latest" in names:
        return "gemini-flash-latest"
    raise CloudError("no stable Gemini Flash model in the model list (set \"gemini_model\" in the keys file)")


def pick_groq(key):
    ids = [m["id"] for m in http("GET", f"{GROQ}/models", {"Authorization": f"Bearer {key}"}).get("data", [])]
    for m in GROQ_PREFER:
        if m in ids:
            return m
    raise CloudError("none of the preferred Groq models is listed (set \"groq_model\" in the keys file)")


class LLM:
    """llm(prompt, temp) -> text. Starts on the requested backend; on any cloud failure switches to local for the rest of the run."""

    def __init__(self, backend, model=None):
        keys = load_keys()
        self._keys = keys
        self._free_mode = backend == "free"
        self.notes = []
        if backend == "free":
            backend = "groq" if keys.get("groq") else "gemini" if keys.get("gemini") else "local"
            if backend == "local":
                self.notes.append("free: no groq/gemini key yet, using local")
        self.backend, self.model, self.key, self.last = backend, model, keys.get(backend), 0.0
        try:
            if backend in ("gemini", "groq") and not self.key:
                raise CloudError(f'no "{backend}" key in {KEYS_FILE}')
            if backend == "gemini":
                self.model = model or keys.get("gemini_model") or pick_gemini(self.key)
            elif backend == "groq":
                self.model = model or keys.get("groq_model") or pick_groq(self.key)
            elif backend == "claude":
                self.exe = shutil.which("claude")
                if not self.exe:
                    raise CloudError("claude CLI not found")
                self.model = model or "default"
        except CloudError as e:
            self.fallback(str(e))
        if self.backend == "local":
            self.model = self.model or LOCAL_MODEL
        elif self.backend == "uncensored":
            self.model = self.model or UNCENSORED_MODEL
            self.notes.append("uncensored model chosen explicitly")
        self.started = self.label()
        print(f"LLM: {self.started}" + (f"  ({'; '.join(self.notes)})" if self.notes else ""))

    def label(self):
        return f"{self.backend}:{self.model}"

    def fallback(self, why):
        prev = self.backend
        self.notes.append(f"{prev} failed: {why}")
        if self._free_mode and prev == "groq" and self._keys.get("gemini"):
            try:
                gkey = self._keys["gemini"]
                gmodel = self._keys.get("gemini_model") or pick_gemini(gkey)
                print(f"⚠️ {prev} unavailable ({why}) → gemini:{gmodel} for the rest of this draft")
                self.backend, self.model, self.key = "gemini", gmodel, gkey
                return
            except CloudError as ge:
                self.notes.append(f"gemini failed: {ge}")
        print(f"⚠️ {prev} unavailable ({why}) → local model {LOCAL_MODEL} for the rest of this draft")
        self.backend, self.model = "local", LOCAL_MODEL

    def __call__(self, prompt, temp):
        while self.backend not in OLLAMA_BACKENDS:
            time.sleep(max(0.0, self.last + GAP[self.backend] - time.time()))
            try:
                return getattr(self, self.backend)(prompt, temp)
            except CloudError as e:
                self.fallback(str(e))
            finally:
                self.last = time.time()
        # system: same narrow "only the line" instruction the cloud backends get (the Modelfile's own system asks for JSON).
        # think=False: Gemma 4 otherwise spends the whole 120-token budget thinking and returns nothing (MODEL-SPLIT-09).
        r = requests.post(URL, timeout=300, json={"model": self.model, "stream": False, "prompt": prompt, "system": SYSTEM,
                                                  "think": False, "options": {"temperature": temp, "num_predict": 120}})
        r.raise_for_status()
        return r.json()["response"]

    def gemini(self, prompt, temp):
        d = http("POST", f"{GEMINI}/models/{self.model}:generateContent", {"x-goog-api-key": self.key}, json={
            "systemInstruction": {"parts": [{"text": SYSTEM}]}, "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": temp, "maxOutputTokens": 2048}})
        parts = ((d.get("candidates") or [{}])[0].get("content") or {}).get("parts") or []
        text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
        if not text.strip():
            raise CloudError("empty answer (blocked or out of tokens)")
        return text

    def groq(self, prompt, temp):
        body = {"model": self.model, "temperature": temp, "max_tokens": 2048,
                "messages": [{"role": "system", "content": SYSTEM}, {"role": "user", "content": prompt}]}
        if "gpt-oss" in self.model:
            body["reasoning_effort"] = "low"
        d = http("POST", f"{GROQ}/chat/completions", {"Authorization": f"Bearer {self.key}"}, json=body)
        text = ((d.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
        if not text.strip():
            raise CloudError("empty answer")
        return text

    def claude(self, prompt, temp):
        # Plan quota only: ANTHROPIC_API_KEY is removed so the CLI can never bill an API key. No tools, no MCP, no session saved,
        # run from an empty folder so no project CLAUDE.md is pulled in. (temp is not adjustable in the CLI.)
        env = {k: v for k, v in os.environ.items() if k not in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")}
        argv = [self.exe, "-p", "--output-format", "text", "--tools", "", "--strict-mcp-config", "--no-session-persistence",
                "--system-prompt", SYSTEM] + ([] if self.model == "default" else ["--model", self.model])
        with tempfile.TemporaryDirectory() as tmp:
            try:
                p = subprocess.run(argv, input=prompt, capture_output=True, text=True, cwd=tmp, env=env, timeout=180)
            except subprocess.TimeoutExpired:
                raise CloudError("claude timed out")
        if p.returncode != 0 or not p.stdout.strip():
            raise CloudError(f"claude exit {p.returncode}: {(p.stderr or p.stdout).strip()[:160]}")
        return p.stdout


def ask(llm, prompt, check, tries=3, temp=0.5):
    """One narrow call, validated; the rejection reason is fed back on retry."""
    fb, last = "", ""
    for _ in range(tries):
        last = llm(prompt + fb, temp).strip().split("\n")[0].strip().strip('*"').strip()
        last = re.sub(r"^(spoken\s+)?(narration|sentence|line|answer|hook|question|statement)\s*:\s*", "", last, flags=re.I).strip().strip('"')
        err = check(last)
        if not err:
            return last, True
        fb = f"\n\nYour last answer was rejected: {err}. Answer again, fixing that."
    return last, False


def words_between(lo, hi, question=None):
    def chk(t):
        n = len(t.split())
        if not lo <= n <= hi:
            return f"it had {n} words, need {lo}-{hi}"
        if question is True and not t.endswith("?"):
            return "it must be a question"
        if question is False and t.endswith("?"):
            return "it must be a statement, not a question"
        return None
    return chk


def visual(model, line):
    def chk(t):
        if "|" not in t:
            return "format must be: nouns | image description"
        q = t.split("|")[0].strip().lower()
        if not 1 <= len(q.split()) <= 3 or set(q.split()) & ABSTRACT:
            return "the search terms must be 1-3 concrete nouns"
        return None
    t, ok = ask(model, f"Narration line: {line}\nGive a stock-footage search of 1-3 CONCRETE nouns, then a | symbol, then one literal sentence "
                       f"describing a photo to illustrate it. Format exactly: nouns | description. No other text.", chk)
    q, _, p = t.partition("|")
    q = " ".join(dict.fromkeys(re.sub(r"[^a-z ]", " ", q.lower()).split()))  # drop _ , punctuation and repeats
    return " ".join(q.split()[:3]), p.strip(), ok


def mark_ai(segs):
    """Strict Pixabay check per scene; scenes with zero exact-match footage get "ai": true (AI illustration instead)."""
    try:
        import time, stock_footage as sf
        if not sf.load_keys().get("pixabay"):
            print("(no Pixabay key: skipping footage check)"); return []
    except Exception as e:
        print(f"(footage check skipped: {e})"); return []
    marked = []
    for i, sg in enumerate(segs, 1):
        try:
            n = len(sf.pixabay_candidates(sg["query"], strict=True)) if sg.get("query") else 0
        except Exception:
            n = 0
        time.sleep(0.8)
        if n == 0:
            sg["ai"] = True; marked.append(i)
        else:
            sg.pop("ai", None)
    return marked


STATE = Path.home() / "faceless_content" / "desk_state.json"
STOP = {"the", "a", "an", "and", "of", "in", "on", "to", "is", "it", "its", "that", "this", "what", "you", "your", "do", "would",
        "be", "for", "with", "at", "by", "from", "or", "but", "are", "was", "can", "one", "think", "how", "why"}


def approved_examples(exclude_slug=None, n=4):
    """Style examples from APPROVED shorts only: spec in specs/ and, in /studio, Posted or (Ready + fact-check signed), not Dropped.
    Returns [{"slug", "hook", "middle", "close"}], newest first. The model gets their STYLE, never their facts."""
    try:
        st = json.loads(STATE.read_text())
    except Exception:
        return []
    ok = {k.rsplit(":", 1)[-1] for k, v in st.items() if k.startswith("short:") and not v.get("dropped")
          and (v.get("posted") or (v.get("ready") and (v.get("fact_check") or {}).get("signed")))}
    out = []
    for slug in ok - {exclude_slug}:
        f = HERE / "specs" / f"{slug}.json"
        try:
            segs = [s.get("text", "").strip() for s in json.loads(f.read_text()).get("segments", []) if s.get("text")]
        except Exception:
            continue
        if len(segs) >= 3:
            out.append((f.stat().st_mtime, {"slug": slug, "hook": segs[0], "middle": segs[len(segs) // 2], "close": segs[-1]}))
    return [e for _, e in sorted(out, key=lambda x: -x[0])[:n]]


def style_block(examples, part, what):
    if not examples:
        return ""
    lines = "\n".join(f"- {e[part]}" for e in examples)
    return (f"\nOur channel's approved {what}, from OTHER topics (copy the rhythm and tone only; never their subjects, facts or wording):\n{lines}\n")


def not_copied(examples, check):
    """Wraps a validator: also rejects a line that borrows too much wording from an example."""
    ex = [set(re.findall(r"[a-z]+", " ".join(e.values()).lower())) - STOP for e in examples]
    def chk(t):
        e = check(t)
        if e:
            return e
        tw = set(re.findall(r"[a-z]+", t.lower())) - STOP
        for w in ex:
            if len(tw & w) >= 3 and len(tw & w) / max(1, len(tw)) > 0.4:
                return "it copies wording from a style example; write a new line about THIS topic"
        return None
    return chk


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("topic", nargs="?")
    ap.add_argument("--mark", metavar="DRAFT.json", help="only (re)run the footage check on an existing draft and mark zero-footage scenes as AI")
    ap.add_argument("--facts", help="file with one verified fact per line")
    ap.add_argument("--llm", choices=["free", "local", "gemini", "groq", "claude", "uncensored"], default="free",
                    help="who phrases the facts (see top of file); any cloud failure falls back to the normal local model")
    ap.add_argument("--no-style", action="store_true", help="do not show approved scripts as style examples")
    ap.add_argument("--profile", metavar="PROFILE.json", help="optional ready niche profile JSON (>=3 refs) for pacing/length hints (default OFF)")
    ap.add_argument("--model", help="model name for the chosen backend (default: local=scriptwriter, uncensored=scriptwriter-uncensored, cloud=auto-picked)")
    a = ap.parse_args()
    if a.mark:
        f = Path(a.mark); spec = json.loads(f.read_text())
        marked = mark_ai(spec["segments"]); f.write_text(json.dumps(spec, indent=1, ensure_ascii=False))
        print(f"{f.name}: scenes marked as AI (no exact-match footage): {marked or 'none'}"); return
    if not a.topic:
        ap.error("topic required (or use --mark DRAFT.json)")
    m, topic = LLM(a.llm, a.model), a.topic
    facts_given = bool(a.facts)
    if facts_given:
        facts = [l.strip() for l in Path(a.facts).read_text().splitlines() if l.strip()]
    else:
        print("⚠️ no --facts: the model will brainstorm facts from memory (unreliable)")
        raw, _ = ask(m, f"List 6 facts about '{topic}' you are completely certain are true, as one line separated by ' ## '. Hedge anything uncertain.",
                     lambda t: None if t.count("##") >= 4 else "need 6 facts separated by ' ## '")
        facts = [f.strip() for f in raw.split("##") if f.strip()]
    flist = "; ".join(facts)
    slug = re.sub(r"[^a-z0-9]+", "_", topic.lower()).strip("_")[:40]
    ex = [] if a.no_style else approved_examples(exclude_slug=slug)
    print(f"style examples (approved shorts): {[e['slug'] for e in ex] or 'none yet'}")
    hook_lo, hook_hi = 9, 16
    line_lo, line_hi = 10, 20
    profile_hints = None
    if getattr(a, "profile", None):
        import breakdown_profile as bp
        pdoc = json.loads(Path(a.profile).read_text(encoding="utf-8"))
        profile_hints = bp.profile_to_script_hints(pdoc)
        if profile_hints:
            if "hook_words" in profile_hints:
                hook_lo, hook_hi = profile_hints["hook_words"]
            if "line_words" in profile_hints:
                line_lo, line_hi = profile_hints["line_words"]
            print(f"profile hints ({profile_hints.get('niche')}, {profile_hints.get('reference_count')} refs): hook {hook_lo}-{hook_hi}w, line {line_lo}-{line_hi}w")
        else:
            print(f"⚠️ profile ignored ({pdoc.get('reason') or 'not ready / <3 references'})")
    segs, flags = [], []
    def not_dup(t):
        e = words_between(hook_lo, hook_hi, False)(t)
        if e:
            return e
        tw = set(re.findall(r"[a-z]+", t.lower()))
        for f in facts:
            fw = set(re.findall(r"[a-z]+", f.lower()))
            if len(tw & fw) / max(1, len(tw | fw)) > 0.45:
                return "it repeats one of the facts; make it a teaser that raises curiosity without restating a fact"
        return None
    hook, ok = ask(m, f"Topic: {topic}. Facts: {flist}\nWrite ONE curiosity-raising opening teaser for a 40-second video, {hook_lo}-{hook_hi} words, plain spoken English. "
                      f"It must NOT restate any single fact; hint at the surprise only. Use no facts beyond those given. Statement, not a question."
                      + style_block(ex, "hook", "opening lines"), not_copied(ex, not_dup))
    flags.append(ok); segs.append(("hook", hook))
    for f in facts:
        t, ok = ask(m, f"Rewrite this fact as ONE sentence of spoken narration, {line_lo}-{line_hi} words, plain English, same meaning. Add no new facts.\nFact: {f}"
                    + style_block(ex, "middle", "narration lines"), not_copied(ex, words_between(line_lo, line_hi, False)))
        flags.append(ok); segs.append(("fact", t))
    close, ok = ask(m, f"Topic: {topic}. Write ONE memorable closing takeaway statement (8-14 words) in plain spoken English. "
                       f"No question mark, no quiz question, no relative dates like 'tomorrow' or 'tonight'."
                      + style_block(ex, "close", "closing lines"), not_copied(ex, words_between(8, 14, False)))
    flags.append(ok); segs.append(("close", close))
    out_segs = []
    for kind, text in segs:
        q, p, ok = visual(m, text)
        flags.append(ok)
        out_segs.append({"label": (q.upper() or kind.upper())[:22], "query": q, "text": text, "prompt": p})
    marked = mark_ai(out_segs)
    print(f"scenes marked as AI (no exact-match footage): {marked or 'none'}")
    spec = {"slug": slug, "title": topic, "voice": "adam", "needs_fact_check": True, "local_only": True,
            "drafted_by": m.started if m.started == m.label() else f"{m.started} → {m.label()} (fallback)", "llm_notes": m.notes,
            "style_examples": [e["slug"] for e in ex],
            "facts_supplied": facts_given, "all_checks_passed": all(flags), "claims": facts, "segments": out_segs}
    d = HERE / "drafts"; d.mkdir(exist_ok=True)
    (d / f"{slug}.json").write_text(json.dumps(spec, indent=1, ensure_ascii=False))
    print(f"wrote drafts/{slug}.json  ({sum(len(s['text'].split()) for s in out_segs)} words, checks passed: {all(flags)})")
    for i, s in enumerate(out_segs, 1):
        print(f"{i}. [{s['query']}] {s['text']}")


if __name__ == "__main__":
    main()
