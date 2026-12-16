#!/usr/bin/env python3
"""
Convert a render folder's burned-in captions (captions.ass) into a separate caption track (captions.srt) for upload.

  python3 captions_export.py ~/faceless_content/viral_recreation/<slug>_<ts>      # writes <folder>/captions.srt

Strips ASS override tags ({\\k..}, {\\c..}, {\\fs..} ...) and merges karaoke/highlight duplicates (the same phrase
repeated once per spoken word) so each phrase appears once, from its first start to its last end. Stdlib only.
Writes only captions.srt. Exit 0 = written, 1 = captions.ass unusable, 2 = not a render folder / no captions.ass.
"""
import re, sys
from pathlib import Path


def ass_time(t):
    """'H:MM:SS.cc' -> seconds (float)."""
    h, m, s = t.strip().split(":")
    return int(h) * 3600 + int(m) * 60 + float(s)


def srt_time(sec):
    ms = int(round(max(sec, 0.0) * 1000))
    return f"{ms // 3600000:02d}:{ms // 60000 % 60:02d}:{ms // 1000 % 60:02d},{ms % 1000:03d}"


def plain(text):
    t = re.sub(r"\{[^}]*\}", "", text)
    t = t.replace("\\N", "\n").replace("\\n", "\n").replace("\\h", " ")
    return "\n".join(" ".join(ln.split()) for ln in t.split("\n")).strip()


def events(ass_text):
    """[(start, end, text)] of Dialogue lines in file order, using the [Events] Format: line for field positions."""
    fmt, out, in_events = None, [], False
    for ln in ass_text.splitlines():
        s = ln.strip().lstrip("﻿")
        if s.startswith("["):
            in_events = s.lower() == "[events]"
            continue
        if not in_events or ":" not in s:
            continue
        kind, rest = s.split(":", 1)
        kind = kind.strip().lower()
        if kind == "format":
            fmt = [f.strip().lower() for f in rest.split(",")]
        elif kind == "dialogue" and fmt:
            vals = rest.split(",", len(fmt) - 1)
            row = dict(zip(fmt, (v.strip() if i < len(fmt) - 1 else v for i, v in enumerate(vals))))
            try:
                out.append((ass_time(row["start"]), ass_time(row["end"]), plain(row.get("text", ""))))
            except (KeyError, ValueError):
                continue
    return out


def merge(evs, gap=0.25):
    """Merge consecutive events with identical text whose times touch/overlap (karaoke/highlight duplicates)."""
    cues = []
    for st, en, tx in sorted(evs, key=lambda e: (e[0], e[1])):
        if not tx:
            continue
        if cues and cues[-1][2] == tx and st <= cues[-1][1] + gap:
            cues[-1][1] = max(cues[-1][1], en)
        else:
            cues.append([st, en, tx])
    for i in range(len(cues) - 1):  # never overlap the next cue
        cues[i][1] = min(cues[i][1], cues[i + 1][0]) if cues[i + 1][0] > cues[i][0] else cues[i][1]
    return cues


def to_srt(cues):
    return "".join(f"{i}\n{srt_time(st)} --> {srt_time(en)}\n{tx}\n\n" for i, (st, en, tx) in enumerate(cues, 1))


def export(folder):
    """Returns (exit_code, message)."""
    folder = Path(folder).expanduser().resolve()
    if not folder.is_dir():
        return 2, f"not a render folder: {folder}"
    ass = folder / "captions.ass"
    if not ass.exists():
        # Classic-caption renders write word_timestamps.json (from viral_custom.py) instead of captions.ass
        for cand in ("word_timestamps.json", "timestamps.json"):
            ts_file = folder / cand
            if ts_file.is_file():
                try:
                    import json as _json
                    import captions_polish as _cp
                    words = _cp.parse_words(_json.loads(ts_file.read_text(encoding="utf-8")))
                    cards = _cp.build_cards(words)
                    if cards:
                        out = folder / "captions.srt"
                        tmp = folder / "captions.srt.tmp"
                        tmp.write_text(_cp.render_srt(cards), encoding="utf-8")
                        tmp.replace(out)
                        return 0, f"{len(cards)} polished cues (from {cand}) -> {out}"
                except Exception as e:
                    return 1, f"cannot polish {ts_file}: {e}"
        return 2, f"not a render folder with captions.ass: {folder}"
    try:
        cues = merge(events(ass.read_text(encoding="utf-8", errors="replace")))
    except OSError as e:
        return 1, f"cannot read {ass}: {e}"
    if not cues:
        return 1, f"no Dialogue lines in {ass}"
    out = folder / "captions.srt"
    tmp = folder / "captions.srt.tmp"
    tmp.write_text(to_srt(cues), encoding="utf-8")
    tmp.replace(out)
    return 0, f"{len(cues)} cues -> {out}"


def main():
    if len(sys.argv) != 2:
        print(__doc__)
        return 2
    code, msg = export(sys.argv[1])
    print(("✅ " if code == 0 else "❌ ") + msg)
    return code


if __name__ == "__main__":
    sys.exit(main())
