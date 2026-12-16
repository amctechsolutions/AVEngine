#!/usr/bin/env python3
"""
BREAKDOWN-POLISH-16 (Parts 6-8): Measured Reference Profile, Gap Report & Optional Script Hints.

$0, local only, rules/statistics only (no LLM calls, no virality claims).
- Every field whose analyzer step was skipped is strictly None (never guessed).
- Refuses to compute niche averages from fewer than 3 references (B7).
- Gap report compares only measured fields present on both target and reference (B8).
- Always prints honest craft-only limits (B10).
"""
from __future__ import annotations

import json
import os
import re
import statistics
from pathlib import Path
from typing import Any

MIN_REFS_FOR_AVERAGE = 3
HONEST_LIMITS = (
    "Craft metrics only (pacing, hook timing, line length, loudness). "
    "Advice for the owner and script_gen — never an auto-rewrite and never a promise of views or virality."
)


def _step_done(bd: dict[str, Any], name: str) -> bool:
    steps = bd.get("steps") or {}
    val = str(steps.get(name, "done") or "").strip().lower()
    return val in ("done", "detected")


def _classify_hook(text: str) -> str:
    t = (text or "").strip()
    if not t:
        return "none"
    if "?" in t:
        return "question"
    tl = t.lower()
    if any(w in tl for w in ("imagine ", "throw ", "picture ", "suppose ", "like a ")):
        return "analogy"
    return "statement"


def _split_sentences(text: str) -> list[str]:
    parts = [p.strip() for p in re.split(r"(?<=[.!?])\s+", (text or "").strip()) if p.strip()]
    return parts


def extract_reel_profile(bd: dict[str, Any]) -> dict[str, Any]:
    """Extract only measured craft fields from one breakdown.json; skipped steps -> None."""
    duration = float(bd.get("duration") or 0.0)
    transcript_ok = _step_done(bd, "transcript")
    shots_ok = _step_done(bd, "shots") and not bool(bd.get("cuts_low_confidence"))
    ocr_ok = _step_done(bd, "ocr")
    loudness_ok = _step_done(bd, "loudness")

    segs = bd.get("transcript") or [] if transcript_ok else []
    audio = bd.get("audio") or {}
    shots = bd.get("shots") or []
    structure = bd.get("structure") or [] if transcript_ok else []

    # Hook metrics (transcript only)
    hook_type = None
    hook_words = None
    hook_start_s = None
    wpm = None
    line_word_counts = None
    median_line_words = None
    max_line_words = None
    beat_count = None
    payoff_pct = None

    if transcript_ok and segs:
        full_text = " ".join(str(s.get("text") or "").strip() for s in segs if str(s.get("text") or "").strip())
        sentences = _split_sentences(full_text)
        first_line = sentences[0] if sentences else str(segs[0].get("text") or "").strip()
        hook_type = _classify_hook(first_line)
        hook_words = len(first_line.split()) if first_line else 0
        hook_start_s = round(float(segs[0].get("start") or 0.0), 2)
        if audio.get("wpm") is not None:
            wpm = round(float(audio["wpm"]), 1)
        counts = [len(ln.split()) for ln in (sentences or [str(s.get("text") or "") for s in segs]) if ln.strip()]
        if counts:
            line_word_counts = counts
            median_line_words = round(float(statistics.median(counts)), 1)
            max_line_words = max(counts)
        if structure:
            beat_count = len(structure)
            # Payoff lands at first reveal/payoff/climax beat, else final non-CTA beat
            payoff_beat = next(
                (b for b in structure if str(b.get("beat") or "").lower() in ("payoff", "reveal", "twist", "climax")),
                structure[-1],
            )
            if duration > 0 and payoff_beat.get("start") is not None:
                payoff_pct = round(100.0 * float(payoff_beat["start"]) / duration, 1)

    # Cut rate (only if shots were detected with high confidence)
    cuts_per_min = None
    avg_shot_s = None
    if shots_ok and shots and duration > 0:
        cuts_per_min = round(len(shots) * 60.0 / duration, 2)
        avg_shot_s = round(duration / len(shots), 2)

    # On-screen text count (only if OCR ran)
    onscreen_text_frames = None
    if ocr_ok:
        onscreen_text_frames = int((bd.get("captions") or {}).get("onscreen_text_frames") or 0)

    # Loudness (only if loudness step ran)
    lufs = None
    raw_lufs = audio.get("integrated_lufs") if audio.get("integrated_lufs") is not None else audio.get("lufs")
    if loudness_ok and raw_lufs is not None:
        lufs = round(float(raw_lufs), 2)

    return {
        "slug": bd.get("slug") or "unknown",
        "duration_s": round(duration, 2),
        "steps": dict(bd.get("steps") or {}),
        "cuts_low_confidence": bool(bd.get("cuts_low_confidence")),
        "hook_type": hook_type,
        "hook_words": hook_words,
        "hook_start_s": hook_start_s,
        "wpm": wpm,
        "line_word_counts": line_word_counts,
        "median_line_words": median_line_words,
        "max_line_words": max_line_words,
        "beat_count": beat_count,
        "payoff_pct": payoff_pct,
        "cuts_per_min": cuts_per_min,
        "avg_shot_s": avg_shot_s,
        "onscreen_text_frames": onscreen_text_frames,
        "lufs": lufs,
    }


_NUMERIC_PROFILE_FIELDS = (
    "hook_words",
    "hook_start_s",
    "wpm",
    "median_line_words",
    "max_line_words",
    "beat_count",
    "payoff_pct",
    "cuts_per_min",
    "avg_shot_s",
    "onscreen_text_frames",
    "lufs",
)


def build_niche_profile(
    breakdowns: list[dict[str, Any]],
    niche: str,
    *,
    min_refs: int = MIN_REFS_FOR_AVERAGE,
    out_path: Path | None = None,
) -> dict[str, Any]:
    """Build a measured niche profile. Refuses averages if fewer than min_refs (3) references (B7)."""
    reels = [extract_reel_profile(bd) for bd in breakdowns]
    count = len(reels)
    ready = count >= min_refs
    averages: dict[str, Any] | None = None
    reason = ""

    if not ready:
        reason = f"Refusing averages: need at least {min_refs} references for niche '{niche}' (have {count})."
    else:
        averages = {}
        for field in _NUMERIC_PROFILE_FIELDS:
            vals = [r[field] for r in reels if r.get(field) is not None]
            averages[field] = round(float(statistics.median(vals)), 2) if len(vals) >= min_refs else None

    profile: dict[str, Any] = {
        "schema": "niche_profile/1",
        "niche": niche,
        "reference_count": count,
        "min_refs": min_refs,
        "ready": ready,
        "reason": reason,
        "sources": [r["slug"] for r in reels],
        "averages": averages,
        "reels": reels,
        "limits": HONEST_LIMITS,
    }
    if out_path is not None:
        out_path = Path(out_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = out_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(profile, indent=2, ensure_ascii=False), encoding="utf-8")
        os.chmod(tmp, 0o600)
        tmp.replace(out_path)
    return profile


def build_gap_report(
    target_bd: dict[str, Any],
    niche_profile: dict[str, Any],
    *,
    allow_single_ref: bool = True,
) -> dict[str, Any]:
    """Compare one of our renders against a niche profile using ONLY measured fields (B8, B10)."""
    target = extract_reel_profile(target_bd)
    ready = bool(niche_profile.get("ready")) and isinstance(niche_profile.get("averages"), dict)

    if ready:
        baseline = niche_profile["averages"]
        baseline_label = f"niche median ({niche_profile.get('reference_count', 0)} refs)"
    elif allow_single_ref and niche_profile.get("reels"):
        baseline = niche_profile["reels"][0]
        baseline_label = f"single reference '{baseline.get('slug')}' (not a niche average; <{niche_profile.get('min_refs', MIN_REFS_FOR_AVERAGE)} refs)"
    else:
        return {
            "schema": "gap_report/1",
            "target_slug": target["slug"],
            "niche": niche_profile.get("niche"),
            "baseline_label": "none",
            "ready_niche_average": False,
            "compared_fields": [],
            "skipped_fields": list(_NUMERIC_PROFILE_FIELDS),
            "edits": [],
            "limits": HONEST_LIMITS,
            "note": niche_profile.get("reason") or "No reference data available.",
        }

    compared: list[str] = []
    skipped: list[str] = []
    edits: list[dict[str, Any]] = []

    def _both(field: str) -> tuple[float, float] | None:
        tv = target.get(field)
        rv = baseline.get(field)
        if tv is None or rv is None:
            skipped.append(field)
            return None
        compared.append(field)
        return float(tv), float(rv)

    pair = _both("hook_start_s")
    if pair and pair[0] > pair[1] + 0.5:
        edits.append({
            "field": "hook_start_s",
            "target": pair[0],
            "reference": pair[1],
            "message": f"Hook speech starts at {pair[0]:.1f}s vs {baseline_label} {pair[1]:.1f}s — tighten opening silence.",
        })

    pair = _both("hook_words")
    if pair and abs(pair[0] - pair[1]) >= 4:
        direction = "shorter" if pair[0] > pair[1] else "more specific"
        edits.append({
            "field": "hook_words",
            "target": int(pair[0]),
            "reference": round(pair[1], 1),
            "message": f"Opening hook is {int(pair[0])} words vs {baseline_label} {pair[1]:.1f} words — consider making it {direction}.",
        })

    pair = _both("median_line_words")
    if pair:
        # Also flag any individual line much longer than reference median
        line_counts = target.get("line_word_counts") or []
        for idx, wc in enumerate(line_counts, 1):
            if wc >= pair[1] + 8:
                edits.append({
                    "field": "median_line_words",
                    "line": idx,
                    "target": wc,
                    "reference": round(pair[1], 1),
                    "message": f"Line {idx} is {wc} words vs {baseline_label} median {pair[1]:.1f} — split or tighten.",
                })

    pair = _both("wpm")
    if pair and abs(pair[0] - pair[1]) >= 20:
        hint = "pick up pacing slightly" if pair[0] < pair[1] else "add breathing room"
        edits.append({
            "field": "wpm",
            "target": round(pair[0], 1),
            "reference": round(pair[1], 1),
            "message": f"Narration pace is {pair[0]:.0f} WPM vs {baseline_label} {pair[1]:.0f} WPM — {hint}.",
        })

    pair = _both("payoff_pct")
    if pair and abs(pair[0] - pair[1]) >= 15:
        edits.append({
            "field": "payoff_pct",
            "target": round(pair[0], 1),
            "reference": round(pair[1], 1),
            "message": f"Payoff lands at {pair[0]:.0f}% of runtime vs {baseline_label} {pair[1]:.0f}%.",
        })

    pair = _both("cuts_per_min")
    if pair and abs(pair[0] - pair[1]) >= 4:
        edits.append({
            "field": "cuts_per_min",
            "target": round(pair[0], 1),
            "reference": round(pair[1], 1),
            "message": f"Cut rate is {pair[0]:.1f}/min vs {baseline_label} {pair[1]:.1f}/min.",
        })

    pair = _both("onscreen_text_frames")
    if pair and abs(pair[0] - pair[1]) >= 2:
        edits.append({
            "field": "onscreen_text_frames",
            "target": int(pair[0]),
            "reference": round(pair[1], 1),
            "message": f"On-screen text appears on {int(pair[0])} frames vs {baseline_label} {pair[1]:.1f}.",
        })

    pair = _both("lufs")
    if pair and abs(pair[0] - pair[1]) >= 1.5:
        edits.append({
            "field": "lufs",
            "target": round(pair[0], 2),
            "reference": round(pair[1], 2),
            "message": f"Loudness is {pair[0]:.1f} LUFS vs {baseline_label} {pair[1]:.1f} LUFS.",
        })

    return {
        "schema": "gap_report/1",
        "target_slug": target["slug"],
        "niche": niche_profile.get("niche"),
        "baseline_label": baseline_label,
        "ready_niche_average": ready,
        "target_measured": {k: target[k] for k in compared},
        "reference_measured": {k: baseline[k] for k in compared},
        "compared_fields": compared,
        "skipped_fields": skipped,
        "edits": edits,
        "limits": HONEST_LIMITS,
    }


def profile_to_script_hints(profile: dict[str, Any] | None) -> dict[str, Any] | None:
    """Convert a ready (>=3 refs) niche profile into bounded style hints for script_gen (opt-in)."""
    if not isinstance(profile, dict) or not profile.get("ready"):
        return None
    avg = profile.get("averages")
    if not isinstance(avg, dict):
        return None
    hints: dict[str, Any] = {
        "niche": profile.get("niche"),
        "reference_count": profile.get("reference_count"),
    }
    if avg.get("hook_words") is not None:
        hw = int(round(float(avg["hook_words"])))
        lo = max(7, min(12, hw - 3))
        hi = max(lo + 4, min(18, hw + 3))
        hints["hook_words"] = (lo, hi)
    if avg.get("median_line_words") is not None:
        lw = int(round(float(avg["median_line_words"])))
        lo = max(8, min(14, lw - 4))
        hi = max(lo + 6, min(22, lw + 4))
        hints["line_words"] = (lo, hi)
    if avg.get("payoff_pct") is not None:
        hints["payoff_pct"] = round(float(avg["payoff_pct"]), 1)
    return hints if len(hints) > 2 else None
