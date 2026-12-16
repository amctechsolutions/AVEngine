#!/usr/bin/env python3
"""Draft an AI-avatar ad script locally with the `adwriter` Ollama model.

Output JSON (segments with spoken line + visual direction) is the input for
TTS on the Mac and the talking-head / image-to-video render on RunPod.

  python3 ad_script.py --product "HydraCup bottle" \
      --facts "keeps drinks cold 24h; 750 ml; leak-proof lid" \
      --audience "gym-goers" --cta "link in bio" --seconds 15 \
      --presenter "AI avatar woman in a gym holding the bottle" -o ad.json
"""
import argparse, json, sys, urllib.request
from pathlib import Path

OLLAMA = "http://127.0.0.1:11434/api/generate"


def draft(args) -> dict:
    prompt = (
        f"Write a {args.seconds}-second {args.aspect} {args.style} ad.\n"
        f"Product: {args.product}\nFacts (use only these): {args.facts}\n"
        f"Audience: {args.audience}\nCTA: {args.cta}\nPresenter: {args.presenter}"
    )
    body = json.dumps({"model": args.model, "prompt": prompt, "format": "json", "stream": False}).encode()
    req = urllib.request.Request(OLLAMA, body, {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=900) as r:
        script = json.loads(json.loads(r.read())["response"])
    spoken = sum(len(s.get("line", "").split()) for s in script.get("segments", []))
    script["_check"] = {"spoken_words": spoken, "est_seconds_at_2.5wps": round(spoken / 2.5, 1),
                        "target_seconds": args.seconds}
    return script


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--product", required=True)
    ap.add_argument("--facts", required=True, help="semicolon-separated, the ONLY claims allowed")
    ap.add_argument("--audience", default="general")
    ap.add_argument("--cta", default="link in bio")
    ap.add_argument("--presenter", default="AI avatar presenter holding the product")
    ap.add_argument("--style", default="UGC-style", help="UGC-style | product demo | talking-head explainer | personalized message")
    ap.add_argument("--seconds", type=int, default=30, choices=[15, 30, 60])
    ap.add_argument("--aspect", default="9:16")
    ap.add_argument("--model", default="adwriter")
    ap.add_argument("-o", "--output")
    args = ap.parse_args()
    script = draft(args)
    out = json.dumps(script, indent=2, ensure_ascii=False)
    if args.output:
        Path(args.output).parent.mkdir(parents=True, exist_ok=True)
        Path(args.output).write_text(out)
        print(f"saved {args.output}", file=sys.stderr)
    print(out)


if __name__ == "__main__":
    main()
