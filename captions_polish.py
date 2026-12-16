#!/usr/bin/env python3
"""
Captions Polisher — tight hook & caption cards for vertical Shorts.

Takes word-level timestamps (from any ASR) and emits clean .srt + .ass
caption files built for Shorts retention:

  - Max 3-5 words per card (default max 5), balanced within a sentence
    so a 6-word sentence becomes 3+3, never 5+1.
  - Never joins two sentences on one card: a card always ends at
    terminal punctuation (. ! ? …), however short it is.
  - Also breaks on a long pause between words (--max-gap, default 0.8 s).
  - Hook check: flags explicitly if the first word starts after the
    hook limit (default 2.5 s — dead air before the hook) or the first
    sentence runs longer than the limit.
  - Text is preserved verbatim: punctuation and units (µs, %, $) pass
    through untouched, UTF-8 in and out, no case folding (µ never
    becomes Μ).

Usage:
  python3 captions_polish.py polish words.json --out-prefix captions \
      [--max-words 5] [--hook-limit 2.5] [--max-gap 0.8] \
      [--report report.json]

Input JSON: a list (or {"words": [...]}) of
  {"word": "Hello", "start": 0.12, "end": 0.40}
("text" is accepted as an alias for "word".) Words must be in time order.

The .ass file targets 1080x1920 with captions anchored in the lower
safe band (above the Shorts bottom UI), bold with outline.

A JSON report is printed to stdout (logs go to stderr), including the
hook flags and any warnings. Exit code is non-zero only on bad input —
a hook warning is a flag for the editor, not a failure.
"""
import argparse, json, re, sys, time
from pathlib import Path

TERMINAL = (".", "!", "?", "…")
# Closing quotes/brackets after terminal punctuation still end a sentence.
_TRAILING = "\"'”’)]}"


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", file=sys.stderr, flush=True)


def parse_words(data):
    words = data.get("words", []) if isinstance(data, dict) else data
    if not isinstance(words, list) or not words:
        raise ValueError("input must be a non-empty list of words or {\"words\": [...]}")
    out = []
    for i, w in enumerate(words):
        text = w.get("word", w.get("text"))
        if text is None or "start" not in w or "end" not in w:
            raise ValueError(f"word {i} needs word/text, start, end: {w!r}")
        start, end = float(w["start"]), float(w["end"])
        if end < start:
            raise ValueError(f"word {i} ends before it starts: {w!r}")
        out.append({"word": str(text), "start": start, "end": end})
    if any(out[i]["start"] < out[i - 1]["start"] for i in range(1, len(out))):
        raise ValueError("words are not in time order")
    return out


def ends_sentence(word_text):
    return word_text.rstrip(_TRAILING).endswith(TERMINAL)


def split_sentences(words, max_gap=0.8):
    """Group words into sentences; a long pause also forces a break."""
    sentences, cur = [], []
    for i, w in enumerate(words):
        cur.append(w)
        gap_break = (i + 1 < len(words)
                     and words[i + 1]["start"] - w["end"] > max_gap)
        if ends_sentence(w["word"]) or gap_break:
            sentences.append(cur)
            cur = []
    if cur:
        sentences.append(cur)
    return sentences


def _chunk_sizes(n, max_words):
    """Balanced chunk sizes for n words, each <= max_words (6,5 -> [3,3])."""
    if n <= max_words:
        return [n]
    chunks = -(-n // max_words)               # ceil
    base, extra = divmod(n, chunks)
    return [base + 1] * extra + [base] * (chunks - extra)


def build_cards(words, max_words=5, max_gap=0.8):
    """Words -> caption cards. A card never spans two sentences."""
    if max_words < 1:
        raise ValueError("max_words must be >= 1")
    cards = []
    for s_idx, sentence in enumerate(split_sentences(words, max_gap)):
        pos = 0
        for size in _chunk_sizes(len(sentence), max_words):
            chunk = sentence[pos:pos + size]
            pos += size
            cards.append({
                "text": " ".join(w["word"] for w in chunk),
                "start": chunk[0]["start"],
                "end": chunk[-1]["end"],
                "words": len(chunk),
                "sentence": s_idx,
            })
    # Minimum display time, without overlapping the next card.
    for i, card in enumerate(cards):
        card["end"] = max(card["end"], card["start"] + 0.3)
        if i + 1 < len(cards):
            card["end"] = min(card["end"], cards[i + 1]["start"])
            card["end"] = max(card["end"], card["start"] + 0.1)
    return cards


def check_hook(words, sentences, hook_limit=2.5):
    """Flag a late hook (dead air) or an over-long first sentence."""
    first_start = words[0]["start"]
    first_end = sentences[0][-1]["end"] if sentences else words[0]["end"]
    warnings = []
    hook_late = first_start > hook_limit
    hook_too_long = (first_end - first_start) > hook_limit
    if hook_late:
        warnings.append(
            f"HOOK LATE: first word starts at {first_start:.2f}s "
            f"(> {hook_limit}s limit) — trim the dead air or move the hook up")
    if hook_too_long:
        warnings.append(
            f"HOOK TOO LONG: first sentence runs {first_end - first_start:.2f}s "
            f"(> {hook_limit}s limit) — tighten the opening line")
    return {
        "hook_limit_s": hook_limit,
        "first_word_start_s": round(first_start, 3),
        "first_sentence_end_s": round(first_end, 3),
        "first_sentence_duration_s": round(first_end - first_start, 3),
        "hook_late": hook_late,
        "hook_too_long": hook_too_long,
        "warnings": warnings,
    }


def _srt_time(t):
    ms = int(round(t * 1000))
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def _ass_time(t):
    cs = int(round(t * 100))
    h, cs = divmod(cs, 360000)
    m, cs = divmod(cs, 6000)
    s, cs = divmod(cs, 100)
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def render_srt(cards):
    blocks = [f"{i}\n{_srt_time(c['start'])} --> {_srt_time(c['end'])}\n{c['text']}"
              for i, c in enumerate(cards, 1)]
    return "\n\n".join(blocks) + "\n"


def _ass_wrap(text, max_chars=28):
    """Two lines max, break near the middle at a space."""
    if len(text) <= max_chars or " " not in text:
        return text
    words, lines, cur = text.split(" "), [], ""
    for w in words:
        if cur and len(cur) + 1 + len(w) > max_chars and not lines:
            lines.append(cur)
            cur = w
        else:
            cur = f"{cur} {w}".strip()
    lines.append(cur)
    return "\\N".join(lines[:2]) if len(lines) > 1 else text


def render_ass(cards):
    header = """[Script Info]
Title: Shorts captions
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
WrapStyle: 2
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,Arial,64,&H00FFFFFF,&H0000FFFF,&H00000000,&H64000000,-1,0,0,0,100,100,0,0,1,4,2,2,60,60,420,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    lines = []
    for c in cards:
        text = _ass_wrap(c["text"]).replace("{", "(").replace("}", ")")
        lines.append(f"Dialogue: 0,{_ass_time(c['start'])},{_ass_time(c['end'])},"
                     f"Default,,0,0,0,,{text}")
    return header + "\n".join(lines) + "\n"


def polish(words, out_prefix, max_words=5, hook_limit=2.5, max_gap=0.8):
    sentences = split_sentences(words, max_gap)
    cards = build_cards(words, max_words, max_gap)
    hook = check_hook(words, sentences, hook_limit)
    for w in hook["warnings"]:
        log(f"WARNING: {w}")
    srt_path = Path(f"{out_prefix}.srt")
    ass_path = Path(f"{out_prefix}.ass")
    srt_path.parent.mkdir(parents=True, exist_ok=True)
    srt_path.write_text(render_srt(cards), encoding="utf-8")
    ass_path.write_text(render_ass(cards), encoding="utf-8")
    return {
        "srt": str(srt_path),
        "ass": str(ass_path),
        "words": len(words),
        "sentences": len(sentences),
        "cards": len(cards),
        "max_words_per_card": max(c["words"] for c in cards),
        "card_word_limit": max_words,
        "sentences_joined_on_a_card": False,
        "hook": hook,
        "ok": True,
    }


def main(argv=None):
    ap = argparse.ArgumentParser(description="Tight hook & caption polisher for vertical Shorts")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("polish", help="word timestamps JSON -> .srt + .ass")
    p.add_argument("words_json")
    p.add_argument("--out-prefix", required=True,
                   help="output path prefix; .srt/.ass are appended")
    p.add_argument("--max-words", type=int, default=5,
                   help="max words per card (spec 3-5)")
    p.add_argument("--hook-limit", type=float, default=2.5)
    p.add_argument("--max-gap", type=float, default=0.8,
                   help="pause (s) that forces a card break")
    p.add_argument("--report", help="also write the JSON report here")
    args = ap.parse_args(argv)
    try:
        data = json.loads(Path(args.words_json).read_text(encoding="utf-8"))
        words = parse_words(data)
        report = polish(words, args.out_prefix, max_words=args.max_words,
                        hook_limit=args.hook_limit, max_gap=args.max_gap)
        if args.report:
            Path(args.report).write_text(json.dumps(report, indent=2),
                                         encoding="utf-8")
    except (ValueError, FileNotFoundError, json.JSONDecodeError) as e:
        print(json.dumps({"ok": False, "error": str(e)}, indent=2))
        return 1
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
