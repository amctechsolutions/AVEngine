#!/usr/bin/env python3
"""
Trend radar: turn free public signals into a short list of SAFE topic cards for the owner to pick from.
Never writes scripts, never spends, never posts. Python 3.9 standard library only.

Signals (no keys, no account, generic User-Agent, nothing personal sent):
  - Wikipedia: yesterday's most-viewed English articles (Wikimedia pageviews API)
  - Google News: Science (and optional Technology) headlines (public RSS), each mapped to its Wikipedia article
A topic becomes a card only if its Wikipedia summary matches the channel niche (trend_config.json) and passes the
safety filter: no living/dead people, deaths, crime, politics, war, disasters with victims, medical advice.

  python3 trend_radar.py                    # writes ~/faceless_content/trends/cards.json (+ dated copy)
  python3 trend_radar.py --limit 8 --no-footage
Card fields: id, topic, description, extract (fact source text), wiki_url, signals[], score, footage{}, flags[], seen_before
"""
import argparse, datetime, json, re, sys, time, urllib.parse, urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT_DIR = Path.home() / "faceless_content" / "trends"
UA = {"User-Agent": "AVEngine-trend-radar/1.0"}
CONFIG = HERE / "trend_config.json"
DEFAULT_CONFIG = {
    "niche_words": ["space", "planet", "star", "galaxy", "black hole", "nebula", "comet", "asteroid", "moon", "telescope",
                    "ocean", "sea", "deep-sea", "glacier", "volcano", "earthquake fault", "cave", "desert", "rainforest",
                    "animal", "species", "bird", "fish", "insect", "mammal", "reptile", "plant", "fungus", "bacteria",
                    "physics", "chemistry", "mineral", "crystal", "fossil", "dinosaur", "geology", "climate", "weather phenomenon",
                    "archaeology", "archaeological", "ancient", "natural phenomenon", "aurora", "eclipse", "meteor"],
    "block_words": ["born ", "died", "death", "killed", "murder", "shooting", "attack", "war", "election", "president",
                    "minister", "politician", "party", "actor", "actress", "singer", "rapper", "footballer", "player",
                    "businessman", "billionaire", "celebrity", "film", "television series", "album", "song", "video game",
                    "company", "stock", "cryptocurrency", "lawsuit", "trial", "victim", "casualties", "terrorism", "terrorist", "disease outbreak",
                    "treatment", "cure", "vaccine", "drug", "suicide", "abuse"],
    "news_sections": ["SCIENCE"],
    "max_cards": 6,
}
SKIP_PREFIX = ("Main_Page", "Special:", "Wikipedia:", "Portal:", "File:", "Help:", "Talk:", "Category:", "Template:", "Deaths_in", "List_of")
STOP = set("a an the of on in at to for from by with and or but is are was were be been could may might can will would its it this that these "
           "how why what new study scientists researchers says finds found appears have has had their there into over under after".split())


def key_phrases(headline):
    """Proper-noun runs first ('Europa Clipper', 'Geminids', 'Tianwen-2'), then the longest content words."""
    words = re.findall(r"[A-Za-z][\w\-]*(?:'s)?", re.sub(r"[\u2018\u2019'\"]", "'", headline).replace("'s ", "'s ").strip("' "))
    words = [w[:-2] if w.endswith("'s") else w for w in words]
    runs, cur = [], []
    for i, w in enumerate(words):
        if w[0].isupper() and w.lower() not in STOP and i > 0:  # word 0 is capitalised only because it starts the sentence
            cur.append(w)
        else:
            if cur: runs.append(" ".join(cur)); cur = []
    if cur: runs.append(" ".join(cur))
    runs = [r for r in runs if r.upper() not in ("NASA", "ESA", "SPACEX")] + [r for r in runs if r.upper() in ("NASA", "ESA", "SPACEX")]
    content = sorted({w.lower() for w in words if w.lower() not in STOP and len(w) > 4}, key=len, reverse=True)
    # pair each name with one context word so 'Gaia' + telescope finds the spacecraft, not the goddess
    paired = []
    for r in runs:
        ctx = next((w for w in content if w not in r.lower()), "")
        paired.append((r + " " + ctx).strip())
    return paired + ([" ".join(content[:3])] if content else [])


def related(summary, headline, phrase):
    """The article must share at least one content word with the headline beyond the search phrase itself."""
    hw = {w for w in re.findall(r"[a-z]{4,}", headline.lower()) if w not in STOP} - set(re.findall(r"[a-z]{4,}", phrase.lower()))
    text = (summary["description"] + " " + summary["extract"]).lower()
    return any(re.search(r"\b" + re.escape(w[:-1] if w.endswith("s") else w), text) for w in hw)


SUMMARIES = {}


def get(url, timeout=15, tries=4):
    """GET with backoff on 429/5xx (Wikipedia rate-limits bursts; a silent miss would drop a topic)."""
    import urllib.error
    for i in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503, 504) and i < tries - 1:
                time.sleep(2 ** i * 1.5)
                continue
            raise
        except urllib.error.URLError:
            if i < tries - 1:
                time.sleep(2 ** i)
                continue
            raise


def get_json(url):
    return json.loads(get(url).decode("utf-8"))


def load_config():
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG.exists():
        cfg.update(json.loads(CONFIG.read_text()))
    return cfg


def wiki_summary(title):
    t = urllib.parse.quote(title.replace(" ", "_"), safe="")
    try:
        s = get_json(f"https://en.wikipedia.org/api/rest_v1/page/summary/{t}")
    except Exception:
        return None
    if s.get("type") != "standard":  # disambiguation / missing
        return None
    return {"title": s.get("title", title), "description": s.get("description", ""), "extract": s.get("extract", ""),
            "url": (s.get("content_urls") or {}).get("desktop", {}).get("page", "")}


def wiki_summaries(titles):
    """Batch: up to 20 titles per request (intro extract + short description + url); fills SUMMARIES, skips disambiguations."""
    todo = [t for t in dict.fromkeys(titles) if t not in SUMMARIES]
    for i in range(0, len(todo), 20):
        chunk = todo[i:i + 20]
        q = urllib.parse.urlencode({"action": "query", "prop": "extracts|description|info|pageprops", "exintro": 1, "explaintext": 1,
                                    "exlimit": 20, "inprop": "url", "ppprop": "disambiguation", "redirects": 1, "format": "json",
                                    "titles": "|".join(chunk)})
        try:
            data = get_json(f"https://en.wikipedia.org/w/api.php?{q}")["query"]
        except Exception:
            continue
        back = {}
        for m in data.get("normalized", []) + data.get("redirects", []):
            back[m["to"]] = back.get(m["from"], m["from"])
        for pg in data.get("pages", {}).values():
            orig = back.get(pg.get("title"), pg.get("title"))
            if "missing" in pg or "disambiguation" in (pg.get("pageprops") or {}):
                SUMMARIES[orig] = None
                continue
            sm = {"title": pg["title"], "description": pg.get("description", ""), "extract": (pg.get("extract") or "")[:1500],
                  "url": pg.get("fullurl", "")}
            SUMMARIES[orig] = SUMMARIES[pg["title"]] = sm
        for t in chunk:
            SUMMARIES.setdefault(t, None)
        time.sleep(0.3)


def wiki_search(text):
    q = urllib.parse.urlencode({"action": "query", "list": "search", "srsearch": text, "srlimit": 1, "format": "json"})
    try:
        hits = get_json(f"https://en.wikipedia.org/w/api.php?{q}")["query"]["search"]
        return hits[0]["title"] if hits else None
    except Exception:
        return None


def classify(summary, cfg):
    """Return (ok, reasons). ok = in niche and not blocked."""
    blob = (summary["description"] + " " + summary["extract"][:600]).lower()
    hit = lambda w: re.search(r"\b" + re.escape(w.strip()) + r"(s|es)?\b", blob)  # whole words: "sea" never matches "research", "star" never "started"
    blocked = [w.strip() for w in cfg["block_words"] if hit(w)]
    # people: Wikipedia descriptions of people almost always carry a year range or a nationality + occupation
    if re.search(r"\(\s*(born|b\.)\s", blob) or re.search(r"\(\d{3,4}\s*[–-]\s*\d{3,4}\)", blob):
        blocked.append("person")
    niche = [w for w in cfg["niche_words"] if hit(w)]
    return (bool(niche) and not blocked), (["niche: " + ", ".join(niche[:3])] if niche else ["off-niche"]) + \
        (["blocked: " + ", ".join(sorted(set(blocked))[:3])] if blocked else [])


def wikipedia_top(day, n=200):
    d = day.strftime("%Y/%m/%d")
    data = get_json(f"https://wikimedia.org/api/rest_v1/metrics/pageviews/top/en.wikipedia/all-access/{d}")
    arts = data["items"][0]["articles"]
    return [(a["article"], a["views"]) for a in arts if not a["article"].startswith(SKIP_PREFIX)][:n]


def news_headlines(section):
    url = f"https://news.google.com/rss/headlines/section/topic/{section}?hl=en-US&gl=US&ceid=US:en"
    root = ET.fromstring(get(url))
    out = []
    for it in root.iter("item"):
        title = (it.findtext("title") or "").rsplit(" - ", 1)[0].strip()  # drop " - Publisher"
        out.append({"title": title, "url": it.findtext("link") or "", "published": it.findtext("pubDate") or ""})
    return out


def footage_count(query):
    try:
        import stock_footage as sf
        c = sf.pixabay_candidates(query, strict=True)
        return {"query": query, "pixabay_exact": len(c), "portrait": sum(x["portrait"] for x in c)}
    except Exception as e:
        return {"query": query, "error": str(e)[:120]}


def known_slugs():
    slugs = set()
    for d in (HERE / "specs", HERE / "drafts", Path.home() / "drafts"):
        if d.is_dir():
            slugs |= {p.stem for p in d.glob("*.json")}
    return slugs


def slugify(t):
    return re.sub(r"[^a-z0-9]+", "_", t.lower()).strip("_")[:40]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, help="max cards (default from trend_config.json)")
    ap.add_argument("--no-footage", action="store_true", help="skip the free Pixabay footage count")
    ap.add_argument("--out", default=str(OUT_DIR))
    a = ap.parse_args()
    cfg = load_config()
    limit = a.limit or cfg["max_cards"]
    cands, errors = {}, []

    def add(title, signal):
        key = title.replace("_", " ")
        c = cands.setdefault(key, {"signals": [], "score": 0.0})
        c["signals"].append(signal)

    try:
        for title, views in wikipedia_top(datetime.date.today() - datetime.timedelta(days=1)):
            add(title, {"source": "wikipedia_views", "views": views})
    except Exception as e:
        errors.append(f"wikipedia pageviews: {e}")
    for sec in cfg["news_sections"]:
        try:
            for h in news_headlines(sec)[:25]:
                for phrase in key_phrases(h["title"])[:4]:
                    t = wiki_search(phrase)
                    time.sleep(0.5)  # stay polite: bursts get rate-limited
                    if not t or t.startswith(("List of", "Timeline of")) or re.match(r"^\d{4} in ", t):
                        continue
                    sm = SUMMARIES.get(t) or wiki_summary(t)
                    SUMMARIES[t] = sm
                    if sm and classify(sm, cfg)[0] and related(sm, h["title"], phrase):  # in-niche AND about this headline
                        add(t, {"source": f"google_news_{sec.lower()}", "headline": h["title"], "url": h["url"],
                                "published": h["published"], "matched_on": phrase})
                        break
        except Exception as e:
            errors.append(f"google news {sec}: {e}")

    # score: news mentions weigh most (they say "why now"), views add a log bonus
    import math
    for c in cands.values():
        news = sum(1 for s in c["signals"] if s["source"].startswith("google_news"))
        views = max([s.get("views", 0) for s in c["signals"]] or [0])
        c["score"] = round(news * 6 + (math.log10(views) if views else 0), 2)  # one news mention outranks any view count (max ~6.5)

    ranked = sorted(cands.items(), key=lambda kv: -kv[1]["score"])[:160]  # bounded work per run (news-backed first)
    wiki_summaries([t for t, _ in ranked])
    seen = known_slugs()
    cards, rejected = [], 0
    for title, c in ranked:
        if len(cards) >= limit:
            break
        s = SUMMARIES.get(title)
        if not s:
            continue
        ok, why = classify(s, cfg)
        if not ok:
            rejected += 1
            continue
        slug = slugify(s["title"])
        card = {"id": slug, "topic": s["title"], "description": s["description"], "extract": s["extract"],
                "wiki_url": s["url"], "signals": c["signals"][:5], "score": c["score"], "flags": why,
                "seen_before": slug in seen, "footage": None}
        if not a.no_footage:
            card["footage"] = footage_count(s["title"].lower())
            time.sleep(0.8)  # Pixabay rate limit
        cards.append(card)

    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    doc = {"created": int(time.time()), "date": datetime.date.today().isoformat(), "cards": cards,
           "candidates": len(cands), "rejected_by_filter": rejected, "errors": errors,
           "note": "Signals only. Every card still needs the owner's pick, a fact check and review before anything is published."}
    for p in (out / "cards.json", out / f"cards_{doc['date']}.json"):
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(doc, indent=1, ensure_ascii=False))
        tmp.replace(p)
    print(f"{len(cards)} cards from {len(cands)} candidates ({rejected} filtered out){'; errors: ' + '; '.join(errors) if errors else ''}")
    for c in cards:
        f = c["footage"] or {}
        print(f"  {c['score']:5.2f}  {c['topic']}  — {c['description'][:60]}  [footage {f.get('pixabay_exact', '?')}]{' (seen)' if c['seen_before'] else ''}")
    print(f"→ {out / 'cards.json'}")
    return 0 if cards or not errors else 1


if __name__ == "__main__":
    sys.exit(main())
