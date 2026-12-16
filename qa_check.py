#!/usr/bin/env python3
"""
Automatic pre-publish checks for one render folder. Free (local ffmpeg only), read-only except qa.json.

  python3 qa_check.py ~/faceless_content/viral_recreation/<slug>_<ts>     # writes <folder>/qa.json
Exit 0 = no FAIL (WARNs allowed), 1 = at least one FAIL, 2 = folder unusable.
Each check: {"id", "label", "status": pass|warn|fail, "detail"}. These are checks a person can verify, not a "viral score".
Thresholds live in standards.json (versioned, reviewed every ~90 days); qa.json records "standards_version".
"""
import datetime, json, re, shutil, subprocess, sys, time, unicodedata
from pathlib import Path

FF = shutil.which("ffmpeg") or str(Path.home() / "bin" / "ffmpeg")
HERE = Path(__file__).resolve().parent
STANDARDS_PATH = HERE / "standards.json"
SPEC_DIRS = [HERE / "specs", HERE / "drafts", Path.home() / "drafts"]  # spec lookup + originality corpus

# Built-in fallback, identical to standards.json version 2026-12-05. Used when the file is missing/invalid,
# and merged under a valid file so a missing key never crashes QA.
DEFAULT_STANDARDS = {
    "version": "builtin-2026-12-06",
    "review_every_days": 90,
    "next_review": "2027-03-06",
    "rules": {
        "format": {"width": 1080, "height": 1920, "fps": 30, "fps_tolerance": 0.5, "severity": "fail"},
        "length": {"max_s": 180.0, "sweet_spot_s": 60.0, "severity": "fail"},
        "loudness": {"target_lufs": -14.0, "tolerance_lu": 1.0, "true_peak_max_dbfs": -1.0, "severity": "fail"},
        "audio_rate": {"hz": 48000, "severity": "warn"},
        "hook": {"first_cut_max_s": 3.0, "hero_first_cut_max_s": 5.0, "severity": "warn"},
        "ai_declared": {"severity": "warn"},
        "bitrate": {"recommended_kbps": 8000, "floor_kbps": 2500, "severity": "fail"},
        "safe_zone": {"bottom_band_frac": 0.25, "right_band_frac": 0.12, "warn_margin_frac": 0.02,
                      "char_width_em": 0.52, "severity": "fail"},
        "caption_file": {"filename": "captions.srt", "severity": "warn"},
        "originality": {"ngram": 3, "warn_at": 0.35, "fail_at": 0.6, "severity": "fail"},
        "claim_sources": {"exempt_first": True, "exempt_last": True, "severity": "warn"},
        "source_resolution": {"min_short_side_px": 1080, "severity": "warn"},
        "standards": {"severity": "warn"},
    },
}


def load_standards(path=None):
    """Returns (standards, problem). problem is None when the file loaded; otherwise a short reason and the
    built-in defaults are returned. A valid file is merged over the defaults rule by rule."""
    path = Path(path or STANDARDS_PATH)
    std = json.loads(json.dumps(DEFAULT_STANDARDS))
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(doc, dict) or not isinstance(doc.get("rules"), dict) or not doc.get("version"):
            raise ValueError("no 'version' or 'rules' object")
        bad = []
        for rid, rule in doc["rules"].items():
            if not isinstance(rule, dict):
                raise ValueError(f"rule {rid!r} is not an object")
            merged = dict(std["rules"].get(rid, {}), **rule)
            for k, dv in DEFAULT_STANDARDS["rules"].get(rid, {}).items():  # numeric/bool keys must keep their type
                if isinstance(dv, bool):
                    ok = isinstance(merged[k], bool)
                elif isinstance(dv, (int, float)):
                    v = merged[k]
                    if isinstance(v, str):
                        try:
                            v = merged[k] = float(v)
                        except ValueError:
                            pass
                    ok = isinstance(v, (int, float)) and not isinstance(v, bool) and v == v  # numbers kept as given (29.97 stays)
                else:
                    ok = True
                if not ok:
                    bad.append(f"{rid}.{k}")
                    merged[k] = dv
            std["rules"][rid] = merged
        for k in ("version", "review_every_days", "next_review"):
            if k in doc:
                std[k] = doc[k]
        if bad:
            return std, f"{path.name} has bad values ({', '.join(bad)}): built-in defaults used for those"
        return std, None
    except FileNotFoundError:
        return std, f"{path.name} missing: using built-in defaults"
    except (OSError, ValueError, TypeError) as e:
        return std, f"{path.name} invalid ({e}): using built-in defaults"


def probe(video):
    err = subprocess.run([FF, "-hide_banner", "-i", str(video)], capture_output=True, text=True).stderr
    m = re.search(r"Duration: (\d+):(\d+):([\d.]+)", err)
    dur = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3)) if m else None
    v = re.search(r"Video: .*?, (\d{2,5})x(\d{2,5})[ ,].*?([\d.]+) fps", err)
    a = re.search(r"Audio: .*?(\d+) Hz", err)
    vl = re.search(r"Stream #[^\n]*Video: (\w+)(?: \(([^)/]*)\))?([^\n]*)", err)  # e.g. "Video: h264 (High) (avc1 / ...)"
    vk = re.search(r"(\d+) kb/s", vl.group(3)) if vl else None
    tk = re.search(r"Duration:[^\n]*bitrate: (\d+) kb/s", err)
    return {"duration": dur, "w": int(v.group(1)) if v else None, "h": int(v.group(2)) if v else None,
            "fps": float(v.group(3)) if v else None, "audio_hz": int(a.group(1)) if a else None,
            "vcodec": vl.group(1) if vl else None, "vprofile": (vl.group(2) or "").strip() or None if vl else None,
            "video_kbps": int(vk.group(1)) if vk else None, "total_kbps": int(tk.group(1)) if tk else None}


def loudness(video):
    err = subprocess.run([FF, "-hide_banner", "-nostats", "-i", str(video), "-af", "ebur128=peak=true", "-f", "null", "-"],
                         capture_output=True, text=True).stderr
    summ = err[err.rfind("Summary:"):]
    i = re.search(r"I:\s+(-?[\d.]+) LUFS", summ)
    p = re.search(r"Peak:\s+(-?[\d.]+) dBFS", summ)
    return (float(i.group(1)) if i else None), (float(p.group(1)) if p else None)


def spec_for(meta, folder):
    slug = (meta or {}).get("spec") or folder.name.rpartition("_")[0]
    base = slug
    for suf in ("_" + (meta or {}).get("lang", "en"),):
        if suf != "_en" and base.endswith(suf):
            base = base[: -len(suf)]
    for d in SPEC_DIRS:
        p = Path(d) / f"{base}.json"
        if p.exists():
            return p, json.loads(p.read_text())
    return None, None


# ---------------------------------------------------------------- captions safe zone (ASS geometry, approximate)

def _ass_sections(text):
    """{section_name_lower: [lines]} for an ASS file."""
    out, cur = {}, None
    for ln in text.splitlines():
        ln = ln.strip("\ufeff").rstrip()
        m = re.match(r"^\[(.+)\]$", ln.strip())
        if m:
            cur = m.group(1).strip().lower()
            out[cur] = []
        elif cur is not None and ln and not ln.startswith(";"):
            out[cur].append(ln)
    return out


def _ass_table(lines, kind, maxsplit=None):
    """Rows of `kind:` lines (Style / Dialogue) as dicts keyed by the section's Format: field names."""
    fmt = next(([f.strip().lower() for f in ln.split(":", 1)[1].split(",")] for ln in lines if ln.lower().startswith("format:")), None)
    rows = []
    if not fmt:
        return rows
    for ln in lines:
        if ln.split(":", 1)[0].strip().lower() != kind:
            continue
        vals = ln.split(":", 1)[1].split(",", len(fmt) - 1)
        rows.append({k: v.strip() if k != "text" else v for k, v in zip(fmt, vals)})
    return rows


def _num(x, default=0.0):
    try:
        return float(x)
    except (TypeError, ValueError):
        return default


def caption_boxes(ass_text):
    """Approximate on-screen box of each distinct caption layout: list of dicts with bottom/right edges in PlayRes
    units, plus (play_x, play_y). Width is estimated from character count (no font rasterising)."""
    sec = _ass_sections(ass_text)
    info = {}
    for ln in sec.get("script info", []):
        if ":" in ln:
            k, v = ln.split(":", 1)
            info[k.strip().lower()] = v.strip()
    px, py = _num(info.get("playresx"), 0), _num(info.get("playresy"), 0)
    if not py:  # libass defaults
        py = px * 3 / 4 if px else 288.0
    if not px:
        px = py * 4 / 3
    wrap_style = int(_num(info.get("wrapstyle"), 0))
    styles = {r.get("name", ""): r for r in _ass_table(sec.get("v4+ styles", sec.get("v4 styles", [])), "style")}
    seen, boxes = set(), []
    for ev in _ass_table(sec.get("events", []), "dialogue"):
        st = styles.get(ev.get("style", ""), styles.get("Default") or next(iter(styles.values()), {}))
        text = ev.get("text", "")
        tags = "".join(re.findall(r"\{([^}]*)\}", text))
        an = re.findall(r"\\an(\d)", tags)
        a_legacy = re.findall(r"\\a(\d+)(?!\d)", tags)
        align = int(an[-1]) if an else int(_num(st.get("alignment"), 2))
        if not an and a_legacy:  # legacy \a: 1-3 bottom, +4 top, +8 middle
            v = int(a_legacy[-1]); align = (v & 3 or 2) + (6 if v & 4 else 3 if v & 8 else 0)
        pos = re.findall(r"\\(?:pos|move)\(\s*(-?[\d.]+)\s*,\s*(-?[\d.]+)", tags)
        lead_raw = re.match(r"^(?:\{[^}]*\})*", text).group(0)
        lead = "".join(re.findall(r"\{([^}]*)\}", lead_raw))  # tags before any text
        later = "".join(re.findall(r"\{([^}]*)\}", text[len(lead_raw):]))
        # size/scale from the leading tags only. A \fscx that is reset later in the line is a per-word highlight
        # (finishing.py's active word at 108%), not a line scale, so it is ignored.
        fs = _num((re.findall(r"\\fs(\d+(?:\.\d+)?)", lead) or [st.get("fontsize")])[-1], 50)
        sx = _num((([] if "\\fscx" in later else re.findall(r"\\fscx(\d+(?:\.\d+)?)", lead)) or [st.get("scalex")])[-1], 100) / 100
        sy = _num((([] if "\\fscy" in later else re.findall(r"\\fscy(\d+(?:\.\d+)?)", lead)) or [st.get("scaley")])[-1], 100) / 100
        ml = _num(ev.get("marginl")) or _num(st.get("marginl"))
        mr = _num(ev.get("marginr")) or _num(st.get("marginr"))
        mv = _num(ev.get("marginv")) or _num(st.get("marginv"))
        pad = _num(st.get("outline")) + _num(st.get("shadow"))
        plain = re.sub(r"\{[^}]*\}", "", text).replace("\\h", " ")
        rows = [r for r in re.split(r"\\[Nn]", plain)] or [""]
        chars = max(sum(1 for ch in r if unicodedata.category(ch) != "Mn") for r in rows)  # non-spacing marks take no width
        key = (align, tuple(pos[-1]) if pos else None, round(fs), ml, mr, mv, chars, len(rows))
        if key in seen or not plain.strip():
            continue
        seen.add(key)
        boxes.append({"align": align, "pos": pos[-1] if pos else None, "fs": fs, "sx": sx, "sy": sy, "ml": ml, "mr": mr,
                      "mv": mv, "pad": pad, "chars": chars, "rows": len(rows),
                      "nowrap": wrap_style == 2 or "\\q2" in tags, "text": plain.replace("\\N", " / ")[:40]})
    return boxes, px, py


def safe_zone_check(ass_path, rule):
    """(status, detail). Bottom band = title/channel area; right band = action buttons. All approximate."""
    try:
        boxes, px, py = caption_boxes(Path(ass_path).read_text(encoding="utf-8", errors="replace"))
    except OSError as e:
        return "warn", f"cannot read {Path(ass_path).name}: {e}"
    if not boxes:
        return "warn", "cannot check: no Dialogue lines parsed"
    cw = float(rule.get("char_width_em", 0.52))
    bb, rb, wm = (float(rule.get(k, d)) for k, d in (("bottom_band_frac", 0.25), ("right_band_frac", 0.12), ("warn_margin_frac", 0.02)))
    worst_b, worst_r, worst_rp = None, None, None  # worst_rp = worst right edge among explicitly positioned lines
    for b in boxes:
        w, h = b["chars"] * b["fs"] * cw * b["sx"], b["rows"] * b["fs"] * b["sy"]
        col, row = (b["align"] - 1) % 3, (b["align"] - 1) // 3  # col 0 left/1 centre/2 right; row 0 bottom/1 middle/2 top
        if b["pos"]:
            x, y = float(b["pos"][0]), float(b["pos"][1])
            bottom = y if row == 0 else y + h / 2 if row == 1 else y + h
            right = x + w if col == 0 else x + w / 2 if col == 1 else x
        else:
            region = px - b["ml"] - b["mr"]
            if not b["nowrap"]:
                w = min(w, region)
            bottom = py - b["mv"] if row == 0 else py / 2 + h / 2 if row == 1 else b["mv"] + h
            right = b["ml"] + w if col == 0 else b["ml"] + region / 2 + w / 2 if col == 1 else px - b["mr"]
        bottom, right = bottom + b["pad"], right + b["pad"]
        if worst_b is None or bottom > worst_b[0]:
            worst_b = (bottom, b)
        if worst_r is None or right > worst_r[0]:
            worst_r = (right, b)
        if b["pos"] and (worst_rp is None or right > worst_rp[0]):
            worst_rp = (right, b)
    clear_b, clear_r = (py - worst_b[0]) / py, (px - worst_r[0]) / px
    clear_rp = (px - worst_rp[0]) / px if worst_rp else 1.0
    lvl = lambda clear, band: 2 if clear < band else 1 if clear < band + wm else 0
    # Bottom edge is exact geometry; a \pos line's right edge is anchored, so both may fail. A margin-laid-out line's
    # right edge depends on the estimated text width (about +-15%), so on its own it can only warn.
    sev = max(lvl(clear_b, bb), lvl(clear_rp, rb), min(lvl(clear_r, rb), 1))
    status = ("pass", "warn", "fail")[sev]
    detail = (f"lowest caption edge {clear_b:.0%} above bottom (UI band {bb:.0%}); widest est. right edge "
              f"{clear_r:.0%} from right (button band {rb:.0%}); {len(boxes)} layouts, approx.")
    if status != "pass":
        if lvl(clear_b, bb):
            culprit, why = worst_b[1], "bottom"
        elif lvl(clear_rp, rb):
            culprit, why = worst_rp[1], "right, positioned"
        else:
            culprit, why = worst_r[1], "right, width estimated - check the contact sheet"
        detail += f"; {why}: e.g. '{culprit['text']}'"
    return status, detail


# ---------------------------------------------------------------- script originality + per-claim sources

def _ngrams(text, n):
    toks = re.findall(r"\w+", (text or "").lower())
    return {tuple(toks[i:i + n]) for i in range(len(toks) - n + 1)}


def spec_text(spec):
    return " ".join(str(sg.get("text") or "") for sg in (spec or {}).get("segments", []) if isinstance(sg, dict))


def originality_check(spec, spec_path, rule):
    """Closest other spec by word n-gram Jaccard. Excludes the same slug and its _<lang> variants."""
    n = int(rule.get("ngram", 3))
    mine = _ngrams(spec_text(spec), n)
    base = Path(spec_path).stem if spec_path else (spec or {}).get("slug", "")
    variant = re.compile(r"^" + re.escape(base) + r"(_[a-z]{2,3})?$")
    best, best_slug, seen = -1.0, None, set()
    for d in SPEC_DIRS:
        for p in sorted(Path(d).glob("*.json")) if Path(d).is_dir() else []:
            if variant.match(p.stem) or p.resolve() in seen or (spec_path and p.resolve() == Path(spec_path).resolve()):
                continue
            seen.add(p.resolve())
            try:
                other = _ngrams(spec_text(json.loads(p.read_text(encoding="utf-8"))), n)
            except (OSError, ValueError, AttributeError):
                continue
            if not mine or not other:
                continue
            j = len(mine & other) / len(mine | other)
            if j > best:
                best, best_slug = j, p.stem
    if not mine:
        return "warn", "spec has no segment text to compare"
    if best_slug is None:
        return "pass", "no other specs to compare"
    status = "fail" if best >= float(rule.get("fail_at", 0.6)) else "warn" if best >= float(rule.get("warn_at", 0.35)) else "pass"
    return status, f"closest: {best_slug} ({n}-gram Jaccard {best:.2f}; warn ≥{rule.get('warn_at')}, fail ≥{rule.get('fail_at')})"


def claim_sources_check(spec, rule):
    segs = [sg for sg in spec.get("segments", []) if isinstance(sg, dict)]
    n_src = len(spec.get("sources") or [])
    lo = 1 if rule.get("exempt_first", True) else 0
    hi = len(segs) - 1 if rule.get("exempt_last", True) else len(segs)
    fact = list(range(lo, max(lo, hi)))
    if not fact:
        return "pass", "no fact scenes"

    def ok(src):
        if isinstance(src, bool):
            return False
        if isinstance(src, int):
            return 0 <= src < n_src
        return isinstance(src, str) and bool(re.match(r"^https?://\S+$", src.strip()))

    missing = [i + 1 for i in fact if not ok(segs[i].get("source"))]
    if not missing:
        return "pass", f"all {len(fact)} fact scenes cite a source"
    return "warn", f"no per-scene source for scenes {missing} (of fact scenes {fact[0] + 1}-{fact[-1] + 1})"


_SUBJECT_TOKENS = {
    "geminid", "geminids", "perseid", "perseids", "perseus", "quadrantid", "quadrantids",
    "leonid", "leonids", "orionid", "orionids", "lyrid", "lyrids", "eta aquariid",
    "apollo", "artemis", "voyager", "cassini", "hubble", "jwst", "james webb",
    "comet halley", "phaethon", "taipei 101", "eiffel tower", "blood falls", "kawah ijen",
}
_TIME_BARE_RE = re.compile(
    r"\b([1-9]|1[0-2]):[0-5]\d\b(?!\s*(?:a\.?m\.?|p\.?m\.?|utc|gmt|z|est|edt|cst|cdt|mst|mdt|pst|pdt|et|ct|pt)\b)",
    re.I,
)
_TIME_MERIDIEM_RE = re.compile(r"\b(?:a\.?m\.?|p\.?m\.?|utc|gmt|est|edt|cst|cdt|mst|mdt|pst|pdt)\b", re.I)
_REL_DATE_RE = re.compile(r"\b(tomorrow|tonight|yesterday)\b", re.I)


def script_sanity_check(spec):
    """Catch common auto-draft mistakes: wrong subject in label/prompt, bare clock times without AM/PM,
    relative dates ('tomorrow'/'tonight'), and quiz-question endings."""
    if not isinstance(spec, dict):
        return "pass", "no spec"
    segs = [sg for sg in spec.get("segments", []) if isinstance(sg, dict)]
    if not segs:
        return "pass", "no segments"
    topic_blob = " ".join(str(spec.get(k) or "") for k in ("title", "slug", "topic")).lower().replace("_", " ")
    issues = []

    for i, sg in enumerate(segs, 1):
        lp = f"{sg.get('label', '')} {sg.get('prompt', '')}".lower()
        for tok in sorted(_SUBJECT_TOKENS):
            if re.search(rf"\b{re.escape(tok)}\b", lp) and tok not in topic_blob:
                # Allow parent-body mentions if the full script text also discusses them (e.g. Phaethon in Geminids)
                if tok in ("phaethon",) and tok in " ".join(str(x.get("text", "")).lower() for x in segs):
                    continue
                issues.append(f"scene {i} label/prompt mentions '{tok}' (off-topic for '{spec.get('title') or spec.get('slug')}')")
                break
        txt = str(sg.get("text") or "").strip()
        if _TIME_BARE_RE.search(txt) and not _TIME_MERIDIEM_RE.search(txt):
            issues.append(f"scene {i} clock time missing AM/PM")
        m_rel = _REL_DATE_RE.search(txt)
        if m_rel:
            issues.append(f"scene {i} uses relative date '{m_rel.group(1)}'")

    last_text = str(segs[-1].get("text") or "").strip()
    if last_text.endswith("?"):
        issues.append("final line is a question")

    if not issues:
        return "pass", "labels, times, dates, and ending ok"
    return "fail", "; ".join(issues)


def slideshow_check(spec, meta=None):
    """Warn if every scene is a still photo with no graphic card or animated AI video clip."""
    if not isinstance(spec, dict):
        return "pass", "ok"
    segs = [sg for sg in spec.get("segments", []) if isinstance(sg, dict)]
    if not segs:
        return "pass", "no segments"
    all_still_photos = all(bool(sg.get("image")) and not isinstance(sg.get("graphic"), dict) for sg in segs)
    has_ai_video = bool((meta or {}).get("ai_clips"))
    if all_still_photos and not has_ai_video:
        return (
            "warn",
            "All scenes are still photos; it may look like a slideshow. Consider adding a graphic card or animating 1–2 photos.",
        )
    return "pass", "has motion or graphic variety"


_INTERMEDIATE_MP4_RE = re.compile(r"^(?:[cp]\d+|bg(?:_g\d+)?)\.mp4$")


def _pick_final_video(folder, meta):
    """Select the final rendered MP4 in `folder`, preferring <spec>.mp4 and ignoring c*/p*/bg* intermediates."""
    candidates = []
    if isinstance(meta, dict) and meta.get("spec"):
        sp = str(meta["spec"]).strip()
        if sp:
            candidates.extend([folder / f"{sp}.mp4", folder / f"{sp}_LOCAL_ONLY.mp4"])
    slug = folder.name.rpartition("_")[0]
    if slug:
        candidates.extend([folder / f"{slug}.mp4", folder / f"{slug}_LOCAL_ONLY.mp4"])
    for p in candidates:
        if p.is_file():
            return p
    vids = sorted(
        p for p in folder.glob("*.mp4")
        if p.name.endswith("_LOCAL_ONLY.mp4") or not _INTERMEDIATE_MP4_RE.match(p.name)
    )
    return vids[0] if vids else None


def run(folder):
    folder = Path(folder).expanduser().resolve()
    if not folder.is_dir():
        return None
    meta = json.loads((folder / "render.json").read_text()) if (folder / "render.json").exists() else None
    video = _pick_final_video(folder, meta)
    if video is None:
        return None
    lic = json.loads((folder / "licenses.json").read_text()) if (folder / "licenses.json").exists() else []
    spec_path, spec = spec_for(meta, folder)
    std, std_problem = load_standards()
    R = std["rules"]
    sev_warn = lambda rid: R.get(rid, {}).get("severity") == "warn"
    pr = probe(video)
    checks = []

    def add(cid, label, ok, detail, warn=False):
        checks.append({"id": cid, "label": label, "status": "pass" if ok else ("warn" if warn else "fail"), "detail": detail})

    def add_status(cid, label, status, detail):
        checks.append({"id": cid, "label": label, "status": status, "detail": detail})

    add("render_meta", "Render metadata (render.json) present", meta is not None, "ok" if meta else "older render: re-render to get full checks")
    fm = R["format"]
    fw, fh, ffps = int(fm["width"]), int(fm["height"]), float(fm["fps"])
    add("format", f"Vertical {fw}x{fh}, {ffps:g} fps", (pr["w"], pr["h"]) == (fw, fh) and abs((pr["fps"] or 0) - ffps) < float(fm["fps_tolerance"]),
        f"{pr['w']}x{pr['h']} @ {pr['fps']} fps", warn=sev_warn("format"))
    shorts_max, shorts_sweet = float(R["length"]["max_s"]), float(R["length"]["sweet_spot_s"])
    d = pr["duration"] or 0
    add("length", f"Length within Shorts limit (≤{shorts_max:.0f}s; best ≤{shorts_sweet:.0f}s)", d <= shorts_sweet,
        f"{d:.1f}s", warn=shorts_sweet < d <= shorts_max or sev_warn("length"))
    lu = R["loudness"]
    lufs_target, lufs_tol, tp_max = float(lu["target_lufs"]), float(lu["tolerance_lu"]), float(lu["true_peak_max_dbfs"])
    li, tp = loudness(video)
    add("loudness", f"Loudness {lufs_target:.0f} LUFS ±{lufs_tol:.0f}, peak ≤ {tp_max} dBFS",
        li is not None and abs(li - lufs_target) <= lufs_tol and tp is not None and tp <= tp_max, f"{li} LUFS, peak {tp} dBFS",
        warn=sev_warn("loudness"))
    hz = int(R["audio_rate"]["hz"])
    add("audio_rate", f"Audio {hz / 1000:g} kHz", pr["audio_hz"] == hz, f"{pr['audio_hz']} Hz", warn=sev_warn("audio_rate"))
    if meta:
        ph = meta.get("placeholders") or []
        add("placeholders", "No placeholder scenes", not ph, f"placeholder scenes: {ph}" if ph else "none")
        add("not_dry_run", "Real render (not a dry run)", not meta.get("dry_run"), "dry run" if meta.get("dry_run") else "real")
        v = str(meta.get("voice") or "")
        add("voice", "Final voice (not the free Edge test voice)", not v.startswith("edge:"), v or "unknown", warn=not v)
        starts = meta.get("scene_starts") or []
        is_hero_open = bool(spec and spec.get("segments") and isinstance(spec["segments"][0], dict) and spec["segments"][0].get("hero"))
        hook_max = float(R["hook"].get("hero_first_cut_max_s", 5.0)) if is_hero_open else float(R["hook"]["first_cut_max_s"])
        if len(starts) > 1:
            hook_lbl = f"Hook: first scene ≤ {hook_max:g} s" + (" (hero shot)" if is_hero_open else "")
            add("hook", hook_lbl, starts[1] <= hook_max, f"first cut at {starts[1]:.2f}s", warn=sev_warn("hook"))
    has_ass = (folder / "captions.ass").exists()
    cap_pngs = sorted((folder / "captions").glob("*.png"))
    cap_detail = "captions.ass" if has_ass else (f"classic overlays ({len(cap_pngs)} PNGs)" if cap_pngs else "missing")
    add("captions", "Captions file present", has_ass or bool(cap_pngs), cap_detail)
    add("contact_sheet", "Contact sheet present", (folder / "contact_sheet.png").exists(), "contact_sheet.png")
    if spec:
        segs = spec.get("segments", [])
        ai = [i + 1 for i, sg in enumerate(segs) if sg.get("ai")]
        graphics_inhouse = {i + 1 for i, sg in enumerate(segs) if isinstance(sg.get("graphic"), dict)}
        licensed = {x.get("scene") for x in lic}
        ph = set((meta or {}).get("placeholders") or [])
        unlicensed = [i + 1 for i, sg in enumerate(segs)
                      if (i + 1) not in licensed and (i + 1) not in ai and (i + 1) not in ph and (i + 1) not in graphics_inhouse]
        add("licenses", "Every stock scene has a licence entry", not unlicensed,
            f"missing for scenes {unlicensed}" if unlicensed else f"{len(licensed & set(range(1, len(segs) + 1)))} stock/in-house scenes licensed; AI scenes {ai or 'none'}")
        add("ai_declared", "AI scenes listed (needs 'Altered or synthetic content' in YouTube)", True,
            f"AI scenes {ai} → disclose at upload" if ai else "no AI scenes")
        add("fact_check_flag", "Spec is fact-checked (needs_fact_check off)", not spec.get("needs_fact_check"),
            "spec still flagged needs_fact_check" if spec.get("needs_fact_check") else "flag cleared")
        add("publishable_folder", "Spec is not local-only", not spec.get("local_only") and folder.parent.name != "local_only",
            "local-only draft" if (spec.get("local_only") or folder.parent.name == "local_only") else "publishable")
        sources = spec.get("sources") or []
        add("sources", "Sources recorded in the spec", bool(sources), f"{len(sources)} source(s)" if sources else "none recorded", warn=True)
    else:
        add("spec", "Spec found", False, "no matching spec in specs/ or drafts/")

    # ---- checks added with standards.json (appended so existing ids keep their order)
    br = R["bitrate"]
    kbps = pr.get("video_kbps") or pr.get("total_kbps")
    which = "video stream" if pr.get("video_kbps") else "container"
    codec = f"{pr.get('vcodec') or '?'}" + (f" ({pr['vprofile']})" if pr.get("vprofile") else "")
    rec, floor = float(br["recommended_kbps"]), float(br["floor_kbps"])
    if kbps is None:
        add_status("bitrate", f"Video bitrate ≥ {rec / 1000:g} Mbps (1080p30 SDR upload)", "warn", f"bitrate not reported; codec {codec}")
    else:
        st = "fail" if kbps < floor else "warn" if kbps < rec else "pass"
        if st == "fail" and br.get("severity") == "warn":
            st = "warn"
        add_status("bitrate", f"Video bitrate ≥ {rec / 1000:g} Mbps (1080p30 SDR upload)", st,
                   f"{kbps / 1000:.2f} Mbps {which}; {codec}; floor {floor / 1000:g} Mbps")
    sz = R["safe_zone"]
    ass = folder / "captions.ass"
    if ass.exists():
        st, det = safe_zone_check(ass, sz)
        if st == "fail" and sz.get("severity") == "warn":
            st = "warn"
    else:
        st, det = "warn", "cannot check: no captions.ass"
    add_status("safe_zone", "Captions clear of the Shorts UI (bottom + right bands, approx.)", st, det)
    cf = R["caption_file"]
    fn = cf.get("filename", "captions.srt")
    srt = folder / fn
    has_srt = srt.exists() and srt.stat().st_size > 0
    add_status("caption_file", f"Separate caption track ({fn}) for upload", "pass" if has_srt else ("warn" if sev_warn("caption_file") else "fail"),
               fn if has_srt else f"missing: run captions_export.py {folder}")
    if spec:
        og = R["originality"]
        st, det = originality_check(spec, spec_path, og)
        if st == "fail" and og.get("severity") == "warn":
            st = "warn"
        add_status("originality", "Script is not a near-duplicate of another spec", st, det)
        st, det = claim_sources_check(spec, R["claim_sources"])
        add_status("claim_sources", "Each fact scene names its source", st, det)
        st, det = script_sanity_check(spec)
        add_status("script_sanity", "Script sanity (labels, AM/PM times, no relative dates, no quiz ending)", st, det)
        st, det = slideshow_check(spec, meta)
        if st == "warn":
            add_status("slideshow_risk", "Visual variety (not all still photos)", st, det)
    # source_resolution: skipped - no source clip width/height is recorded in render.json or licenses.json yet.
    review_note = None
    try:
        if datetime.date.fromisoformat(str(std.get("next_review"))) < datetime.date.today():
            review_note = f"standards review overdue (next_review {std['next_review']})"
    except ValueError:
        review_note = f"next_review not a date: {std.get('next_review')!r}"
    if std_problem or review_note:
        add_status("standards", "Standards file loaded and current", "warn", "; ".join(x for x in (std_problem, review_note) if x))
    fails = [c for c in checks if c["status"] == "fail"]
    doc = {"created": int(time.time()), "video": str(video), "spec": str(spec_path) if spec_path else None,
           "standards_version": std.get("version"),
           "passed": sum(c["status"] == "pass" for c in checks), "total": len(checks),
           "fails": len(fails), "warns": sum(c["status"] == "warn" for c in checks), "checks": checks}
    tmp = folder / "qa.json.tmp"
    tmp.write_text(json.dumps(doc, indent=1, ensure_ascii=False))
    tmp.replace(folder / "qa.json")
    return doc


def main():
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    doc = run(sys.argv[1])
    if doc is None:
        print("❌ not a render folder (no video)")
        return 2
    for c in doc["checks"]:
        print(f"  {'✅' if c['status'] == 'pass' else '⚠️ ' if c['status'] == 'warn' else '❌'} {c['label']}: {c['detail']}")
    print(f"QA {doc['passed']}/{doc['total']} passed (standards {doc.get('standards_version')}), {doc['fails']} fail, {doc['warns']} warn → {Path(sys.argv[1]).expanduser() / 'qa.json'}")
    return 1 if doc["fails"] else 0


if __name__ == "__main__":
    sys.exit(main())
