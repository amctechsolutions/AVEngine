#!/usr/bin/env python3
"""
Owner picks a topic (or --daily runs unattended) → free, automatic chain to a reviewable LOCAL preview.
Never spends, never publishes.

  python3 auto_pipeline.py --card <card_id>          # a card from trend_radar.py (~/faceless_content/trends/cards.json)
  python3 auto_pipeline.py --topic "Geminids"        # any topic; facts come from primary sources (NASA/ESA/IMO/etc.)
  python3 auto_pipeline.py --daily --max-drafts 2    # unattended daily mode: trend_radar -> at most 2 drafts/day, --no-spend

Steps (each logged; status in ~/faceless_content/auto_runs/<run_id>/run.json):
  1 facts   : primary sources per niche (NASA/ESA/IMO for space, etc.); Wikipedia is lead-only and never in `sources`
  2 draft   : script_gen.py <topic> --facts <file> --llm free   (free Gemini/Groq key if present, else local Ollama;
              never Claude, never a paid model; draft stays local_only + needs_fact_check)
  3 render  : viral_custom.py --voice-backend edge --no-spend --allow-unchecked --ai-placeholder
              --captions classic --music auto  (local_only/ only)
  4 qa      : qa_check.py <render folder>  + macOS draft-ready notification
One run at a time (lock). Exit 0 = preview ready (QA may still list fails such as "needs fact check" — expected for drafts).
"""
import argparse, json, os, re, subprocess, sys, time
from pathlib import Path

HERE = Path(__file__).resolve().parent
FC = Path.home() / "faceless_content"
RUNS = FC / "auto_runs"
LOCK = RUNS / ".lock"
PY = sys.executable
TIMEOUTS = {"radar": 300, "draft": 900, "render": 1800, "qa": 300}
MAX_DAILY_DRAFTS = 2
FAILED_CARDS = RUNS / "daily_failed.json"   # card id -> time of last failed daily attempt
FAILED_COOLDOWN_S = 7 * 86400               # a card that failed is not retried by --daily for 7 days


def write_json(p, doc):
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(doc, indent=1, ensure_ascii=False))
    os.chmod(tmp, 0o600)
    tmp.replace(p)


def slugify(t):
    return re.sub(r"[^a-z0-9]+", "_", t.lower()).strip("_")[:40]  # must match script_gen.py


def facts_from(extract, n=5):
    text = re.sub(r"\s*\([^)]*\)", "", extract)  # drop parentheticals (pronunciations, dates)
    sents = re.split(r"(?<=[.!?])\s+(?=[A-Z])", text)
    good = [s.strip() for s in sents if 40 <= len(s.strip()) <= 260 and not re.search(r"\b(may refer to|is a list)\b", s)]
    return good[:n]


def load_card(card_id):
    doc = json.loads((FC / "trends" / "cards.json").read_text())
    for c in doc["cards"]:
        if c["id"] == card_id:
            return c
    sys.exit(f"❌ no card '{card_id}' in today's cards.json")


def topic_card(topic):
    """Build a topic lead card. Wikipedia is used ONLY as a topic lead (never as a listed source)."""
    try:
        import trend_radar as tr
        tr.wiki_summaries([topic])
        s = tr.SUMMARIES.get(topic)
        if not s:
            t = tr.wiki_search(topic)
            if t:
                tr.wiki_summaries([t])
                s = tr.SUMMARIES.get(t)
    except Exception:
        s = None
    if s:
        return {
            "id": slugify(s["title"]),
            "topic": s["title"],
            "description": s.get("description", ""),
            "extract": s.get("extract", ""),
            "wiki_url": s.get("url"),
            "signals": [],
            "flags": ["owner topic"],
        }
    return {
        "id": slugify(topic),
        "topic": topic,
        "description": "",
        "extract": "",
        "wiki_url": None,
        "signals": [],
        "flags": ["owner topic"],
    }


def build_draft_argv(topic, facts_file):
    """Build the script_gen.py command. Always uses --llm free (never paid cloud)."""
    return [PY, "-u", str(HERE / "script_gen.py"), topic, "--facts", str(facts_file), "--llm", "free"]


def build_render_argv(draft_path, captions="classic", music="auto", allow_unverified_music=False):
    """Build the viral_custom.py command for auto drafts.
    Hard-coded no-spend safety: ALWAYS --voice-backend edge --no-spend --allow-unchecked --ai-placeholder.
    NEVER passes --confirm-spend or paid voice/AI backends."""
    argv = [
        PY, "-u", str(HERE / "viral_custom.py"),
        "--spec", str(draft_path),
        "--voice-backend", "edge",
        "--no-spend",
        "--allow-unchecked",
        "--ai-placeholder",
        "--captions", captions,
        "--music", music,
    ]
    if allow_unverified_music:
        argv.append("--allow-unverified-music")
    return argv


def notify_draft_ready(title, subtitle, body):
    """Send one macOS notification when a draft + qa.json is written. Fail-soft."""
    if os.environ.get("AVENGINE_NO_NOTIFY") == "1":
        return False
    esc = lambda s: str(s or "").replace("\\", "\\\\").replace('"', '\\"')
    script = f'display notification "{esc(body)}" with title "{esc(title)}" subtitle "{esc(subtitle)}"'
    try:
        r = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=10)
        return r.returncode == 0
    except Exception:
        return False


def step(run, name, argv, log_dir):
    rec = {"name": name, "argv": argv, "started": int(time.time()), "status": "running"}
    run["steps"].append(rec)
    write_json(run["_path"], {k: v for k, v in run.items() if k != "_path"})
    log = log_dir / f"{len(run['steps'])}_{name}.log"
    with open(log, "wb") as fp:
        try:
            p = subprocess.run(argv, cwd=str(HERE), stdout=fp, stderr=subprocess.STDOUT, timeout=TIMEOUTS[name])
            rec["exit_code"] = p.returncode
            rec["status"] = "ok" if p.returncode == 0 else "failed"
        except subprocess.TimeoutExpired:
            rec["status"], rec["exit_code"] = "timeout", None
    rec["ended"], rec["log"] = int(time.time()), str(log)
    write_json(run["_path"], {k: v for k, v in run.items() if k != "_path"})
    return rec, log.read_text(errors="replace")


def run_one(card, n_facts=5, captions="classic", music="auto", allow_unverified_music=False):
    import primary_sources as ps
    import qa_check as qc
    import finishing as fin

    run_id = f"{int(time.time())}_{card['id']}"
    rdir = RUNS / run_id
    rdir.mkdir(parents=True, exist_ok=True)
    run = {
        "id": run_id,
        "card": {k: card.get(k) for k in ("id", "topic", "description", "wiki_url", "signals")},
        "started": int(time.time()),
        "status": "running",
        "steps": [],
        "draft": None,
        "render": None,
        "qa": None,
        "captions": captions,
        "music": music,
        "spend": "none (edge voice, --no-spend, free/local model)",
        "_path": rdir / "run.json",
    }

    # Pre-check music library so we fail clearly and fast if empty or unverified
    if music == "auto":
        try:
            chosen_track = fin.pick_music(allow_unverified=allow_unverified_music)
            # Pass the exact picked track so rotation advances once per run
            music_arg = chosen_track["file"]
            run["music_selected"] = chosen_track["file"]
        except (LookupError, ValueError, FileNotFoundError) as e:
            run["status"] = "failed"
            run["error"] = f"music pre-check failed: {e}"
            run["global_failure"] = True  # not the card's fault: --daily stops and does not mark the card
            write_json(run["_path"], {k: v for k, v in run.items() if k != "_path"})
            print("❌", run["error"])
            return 1
    else:
        music_arg = music

    # Step 1: Primary fact sources (Wikipedia is lead-only, never in spec["sources"])
    n_target = max(3, min(6, n_facts))
    primary = ps.fetch_primary_facts(
        card["topic"],
        description=card.get("description", ""),
        extract=card.get("extract", ""),
        max_facts=n_target,
    )
    claims = primary["claims"]
    sources = primary["sources"]
    # Add any non-blocked signal URLs (strips news.google.com redirects and Wikipedia)
    extra_sig = ps.sanitize_sources([{"title": s.get("headline"), "url": s.get("url")} for s in card.get("signals", []) if s.get("headline")])
    sources = ps.sanitize_sources(sources + extra_sig)

    facts = [c["fact"] for c in claims]
    if len(facts) < 3:
        run["status"] = "failed"
        run["error"] = (
            f"fewer than 3 usable facts from primary sources for '{card['topic']}' "
            f"(niche={primary['niche']}, got {len(facts)}; errors={primary['errors']}); add facts by hand"
        )
        write_json(run["_path"], {k: v for k, v in run.items() if k != "_path"})
        print("❌", run["error"])
        return 1

    ff = rdir / "facts.txt"
    ff.write_text("\n".join(facts) + "\n")
    os.chmod(ff, 0o600)
    run["steps"].append({
        "name": "facts",
        "status": "ok",
        "niche": primary["niche"],
        "count": len(facts),
        "sources": [s["url"] for s in sources],
    })
    print(f"1/4 facts ({primary['niche']}): {len(facts)} sentences from {len(sources)} primary source(s)")

    # Step 2: Draft via script_gen.py (--llm free)
    rec, out = step(run, "draft", build_draft_argv(card["topic"], ff), rdir)
    draft = HERE / "drafts" / f"{slugify(card['topic'])}.json"
    if rec["status"] != "ok" or not draft.exists():
        run["status"] = "failed"
        run["error"] = "draft failed (see the draft log; is Ollama running for the local fallback?)"
        write_json(run["_path"], {k: v for k, v in run.items() if k != "_path"})
        print("❌", run["error"], "→", rec["log"])
        return 1

    spec = json.loads(draft.read_text())
    spec["sources"] = sources
    if card.get("wiki_url"):
        spec["wiki_lead"] = card["wiki_url"]  # lead only; never in spec["sources"]
    spec["trend_card"], spec["auto_run"] = card["id"], run_id
    spec["facts_source"] = f"Primary sources ({primary['niche']}) — VERIFY every claim before clearing needs_fact_check"
    spec["local_only"] = True
    spec["needs_fact_check"] = True
    ps.attach_claim_sources(spec, claims)
    sanity_status, sanity_detail = qc.script_sanity_check(spec)
    run["script_sanity"] = {"status": sanity_status, "detail": sanity_detail}
    draft.write_text(json.dumps(spec, indent=1, ensure_ascii=False))
    run["draft"], run["llm"] = str(draft), spec.get("drafted_by")
    print(f"2/4 draft: {draft} (sanity: {sanity_status} — {sanity_detail})")

    # Step 3: Render locally with --no-spend, classic captions, and music
    local_dir = FC / "local_only"
    local_dir.mkdir(parents=True, exist_ok=True)
    before = set(local_dir.glob(f"{spec['slug']}_*"))
    render_argv = build_render_argv(
        draft,
        captions=captions,
        music=music_arg,
        allow_unverified_music=allow_unverified_music,
    )
    rec, out = step(run, "render", render_argv, rdir)
    new = sorted(set(local_dir.glob(f"{spec['slug']}_*")) - before)
    if rec["status"] != "ok" or not new:
        run["status"] = "failed"
        run["error"] = "render failed" + (" (NoSpend: a paid call was refused)" if "NoSpend" in out else "")
        write_json(run["_path"], {k: v for k, v in run.items() if k != "_path"})
        print("❌", run["error"], "→", rec["log"])
        return 1
    run["render"] = str(new[-1])
    print(f"3/4 render: {new[-1]}")

    # Step 4: QA + macOS draft-ready notification
    rec, out = step(run, "qa", [PY, "-u", str(HERE / "qa_check.py"), str(new[-1])], rdir)
    qa_file = new[-1] / "qa.json"
    run["qa"] = json.loads(qa_file.read_text()) if qa_file.exists() else None
    if run["qa"]:
        run["qa"] = {k: run["qa"][k] for k in ("passed", "total", "fails", "warns")}
    run["status"] = "preview_ready"
    run["ended"] = int(time.time())
    run["next"] = "Owner: watch the preview, verify facts against sources, then promote the draft to specs/ and pay for voice/AI images only if it is worth it."
    write_json(run["_path"], {k: v for k, v in run.items() if k != "_path"})

    qa_sum = f"{run['qa']['passed']}/{run['qa']['total']} passed ({run['qa']['fails']} fails)" if run["qa"] else "qa pending"
    run["notified"] = notify_draft_ready(
        "AVEngine Draft Ready",
        spec.get("title") or card["topic"],
        f"{qa_sum} — review in Studio Desk (local_only)",
    )
    write_json(run["_path"], {k: v for k, v in run.items() if k != "_path"})
    print(f"4/4 qa: {run['qa']}  → {rdir / 'run.json'}")
    return 0


def run_daily(max_drafts=MAX_DAILY_DRAFTS, n_facts=5, captions="classic", allow_unverified_music=False):
    """Unattended daily runner: refresh trend_radar, then draft at most MAX_DAILY_DRAFTS (2) new cards.
    Always --no-spend, output only to local_only/."""
    cap = max(1, min(int(max_drafts), MAX_DAILY_DRAFTS))
    print(f"📅 daily auto-draft run (cap={cap}, --no-spend, captions={captions})")
    r = subprocess.run([PY, "-u", str(HERE / "trend_radar.py")], cwd=str(HERE), timeout=TIMEOUTS["radar"])
    if r.returncode != 0:
        print(f"⚠️ trend_radar exited {r.returncode}; trying existing cards.json if present")
    cards_file = FC / "trends" / "cards.json"
    if not cards_file.exists():
        print("❌ no cards.json found")
        return 1
    cards = json.loads(cards_file.read_text()).get("cards") or []
    existing = {p.stem for d in (HERE / "specs", HERE / "drafts") if d.exists() for p in d.glob("*.json")}
    try:
        failed = json.loads(FAILED_CARDS.read_text())
    except (OSError, ValueError):
        failed = {}
    now = int(time.time())
    recent_fail = {cid for cid, ts in failed.items() if isinstance(ts, (int, float)) and now - ts < FAILED_COOLDOWN_S}
    picked = [c for c in cards
              if slugify(c.get("topic", "")) not in existing and c.get("id") not in recent_fail][:cap]
    if not picked:
        print("ℹ️ no new undrafted cards in cards.json")
        return 0
    rc = 0
    for card in picked:
        code = run_one(card, n_facts=n_facts, captions=captions, music="auto", allow_unverified_music=allow_unverified_music)
        if code != 0:
            rc = code
            last = sorted(RUNS.glob(f"*_{card['id']}/run.json"))
            doc = json.loads(last[-1].read_text()) if last else {}
            if doc.get("global_failure"):
                print("❌ stopping the daily run: the problem is not specific to this card")
                break
            failed[card["id"]] = now
            write_json(FAILED_CARDS, failed)
    return rc


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--card", help="card id from ~/faceless_content/trends/cards.json")
    g.add_argument("--topic", help="topic name (fetches facts from primary sources)")
    g.add_argument("--daily", action="store_true", help="run trend_radar -> at most 2 drafts/day, always --no-spend")
    ap.add_argument("--max-drafts", type=int, default=MAX_DAILY_DRAFTS, help="max drafts for --daily (hard-capped at 2)")
    ap.add_argument("--facts", type=int, default=5, help="how many primary-source sentences to use (3-6)")
    ap.add_argument("--captions", choices=["classic", "highlight"], default="classic", help="caption style (default: classic)")
    ap.add_argument("--music", default="auto", help="music track name, 'auto' (default: rotate verified tracks), or 'none'")
    ap.add_argument("--allow-unverified-music", action="store_true", help="allow tracks in library.json with unverified licence notes")
    a = ap.parse_args(argv)
    RUNS.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(LOCK, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.write(fd, str(os.getpid()).encode()); os.close(fd)
    except FileExistsError:
        pid = LOCK.read_text().strip()
        try:
            os.kill(int(pid), 0)
            sys.exit(f"❌ another auto run is in progress (pid {pid})")
        except (ValueError, ProcessLookupError):
            LOCK.unlink(missing_ok=True)  # stale lock from a crashed run
            return main(argv)
    try:
        if a.daily:
            return run_daily(
                max_drafts=a.max_drafts,
                n_facts=a.facts,
                captions=a.captions,
                allow_unverified_music=a.allow_unverified_music,
            )
        card = load_card(a.card) if a.card else topic_card(a.topic)
        return run_one(
            card,
            n_facts=a.facts,
            captions=a.captions,
            music=a.music,
            allow_unverified_music=a.allow_unverified_music,
        )
    finally:
        LOCK.unlink(missing_ok=True)


if __name__ == "__main__":
    sys.exit(main())
