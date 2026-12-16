#!/usr/bin/env python3
"""
Primary-source fact fetcher for auto_pipeline.py (STUDIO-AUTO-07).

Policy:
  - Free, public primary sources only. Implemented today: NASA Science meteor pages, the IMO meteor calendar
    page, the NASA Images API and ESA search (space); other niches use the NASA Images API only. Never spends money.
  - Wikipedia is kept ONLY as a topic lead (`wiki_lead`), NEVER placed in `spec["sources"]`.
  - `news.google.com` RSS redirect URLs are never placed in `spec["sources"]`.
  - Every extracted fact carries its supporting primary source URL (`claims`), and `attach_claim_sources()`
    maps each fact segment in a draft spec to its supporting source URL.
"""
import datetime
import html
import re
import urllib.parse

import requests

UA = "AVEngine-AutoPipeline/1.0"
TIMEOUT = 15

BLOCKED_HOSTS = (
    "wikipedia.org",
    "news.google.com",
)

METEOR_SHOWERS = {
    "geminids": "geminids",
    "geminid": "geminids",
    "perseids": "perseids",
    "perseid": "perseids",
    "quadrantids": "quadrantids",
    "quadrantid": "quadrantids",
    "leonids": "leonids",
    "leonid": "leonids",
    "orionids": "orionids",
    "orionid": "orionids",
    "lyrids": "lyrids",
    "lyrid": "lyrids",
    "eta aquariids": "eta-aquariids",
    "draconids": "draconids",
    "taurids": "taurids",
    "ursids": "ursids",
}

SPACE_KEYWORDS = (
    "meteor", "asteroid", "comet", "galaxy", "black hole", "planet", "nebula", "supernova",
    "telescope", "nasa", "esa", "eclipse", "moon", "mars", "jupiter", "saturn", "venus",
    "mercury", "uranus", "neptune", "pluto", "exoplanet", "solar", "sun", "orbit", "space",
    "star", "pulsar", "quasar", "cosmic", "astronomy", "phaethon", "perseus", "roman space telescope",
)
ENGINEERING_KEYWORDS = (
    "airplane", "aircraft", "bridge", "skyscraper", "damper", "turbine", "jet engine",
    "gps", "cable", "submarine", "voltage", "power line", "dam", "tower", "touchscreen",
    "rocket", "engineering", "structural", "reactor", "tunnel", "suspension", "fuselage",
)
EARTH_KEYWORDS = (
    "volcano", "glacier", "earthquake", "tsunami", "ocean", "trench", "geyser", "aurora",
    "hurricane", "typhoon", "Antarctica", "blood falls", "lava", "sulfur", "reef", "tectonic",
    "iceberg", "lightning", "tornado", "climate", "atmosphere", "cave", "canyon",
)


def is_blocked_source_url(url):
    """Return True if `url` is Wikipedia, a Google News redirect, or not http(s)."""
    if not url or not isinstance(url, str):
        return True
    try:
        parsed = urllib.parse.urlparse(url.strip())
    except ValueError:
        return True
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return True
    host = parsed.netloc.lower().split(":")[0]
    return any(host == b or host.endswith("." + b) for b in BLOCKED_HOSTS)


def sanitize_sources(sources):
    """Filter out Wikipedia and news.google.com redirects; deduplicate by URL."""
    out, seen = [], set()
    for s in sources or []:
        if not isinstance(s, dict):
            continue
        url = (s.get("url") or "").strip()
        if is_blocked_source_url(url) or url in seen:
            continue
        seen.add(url)
        out.append({"title": (s.get("title") or url).strip(), "url": url})
    return out


def _has_word(blob, kw):
    """Whole-word / whole-phrase match (so 'sun' does not match 'Sunday', 'mars' not 'Marshall')."""
    return re.search(rf"\b{re.escape(kw.lower())}s?\b", blob) is not None


def detect_niche(topic, description="", extract=""):
    blob = f"{topic} {description} {extract}".lower()
    if any(_has_word(blob, k) for k in METEOR_SHOWERS) or any(_has_word(blob, k) for k in SPACE_KEYWORDS):
        return "space"
    if any(_has_word(blob, k) for k in ENGINEERING_KEYWORDS):
        return "engineering"
    if any(_has_word(blob, k) for k in EARTH_KEYWORDS):
        return "earth"
    return "general"


def _strip_html(raw_html):
    text = re.sub(r"(?is)<(script|style|nav|header|footer|aside|noscript|figcaption)[^>]*>.*?</\1>", " ", raw_html or "")
    text = re.sub(r"(?i)</(p|div|li|h[1-6]|br|tr)>", ". ", text)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text)
    text = re.sub(r"\s+", " ", text).strip()
    text = re.sub(r"([.!?])\s*\.", r"\1", text)
    return text


def extract_sentences(text, topic="", max_n=6):
    """Extract clean, self-contained factual sentences from primary-source text."""
    if not text:
        return []
    cleaned = re.sub(r"\s*\([^)]{0,40}\)", "", text)
    raw_sents = re.split(r"(?<=[.!?])\s+(?=[A-Z0-9])", cleaned)
    topic_words = {w for w in re.findall(r"[a-z0-9]+", (topic or "").lower()) if len(w) >= 4}
    scored = []
    seen = set()
    for s in raw_sents:
        s = re.sub(r"\.{2,}$", ".", s.strip())
        if not (45 <= len(s) <= 260):
            continue
        if re.search(r"\b(cookie|privacy policy|subscribe|sign up|skip to|javascript|click here|share this|copyright|all rights reserved|menu|search|composite image taken|credit:)\b", s, re.I):
            continue
        if s.endswith("?") or s.count("|") >= 2:
            continue
        key = re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()
        if key in seen:
            continue
        seen.add(key)
        words = set(re.findall(r"[a-z0-9]+", s.lower()))
        overlap = len(words & topic_words)
        has_num = 1 if re.search(r"\b\d+\b", s) else 0
        scored.append((overlap * 2 + has_num, s))
    scored.sort(key=lambda x: x[0], reverse=True)
    return [s for _, s in scored[:max_n]]


def _http_get(url, timeout=TIMEOUT):
    r = requests.get(url, headers={"User-Agent": UA}, timeout=timeout, allow_redirects=True)
    r.raise_for_status()
    return r


def _fetch_nasa_meteor(shower_slug, topic, max_facts=5):
    url = f"https://science.nasa.gov/solar-system/meteors-meteorites/{shower_slug}/"
    r = _http_get(url)
    title = f"NASA Science: {topic}"
    sents = extract_sentences(_strip_html(r.text), topic=topic, max_n=max_facts)
    return [{"fact": s, "source_title": title, "source_url": url} for s in sents], [{"title": title, "url": url}]


def _fetch_imo_meteor(shower_slug, topic, max_facts=3):
    year = datetime.date.today().year
    title = f"International Meteor Organization {year} Meteor Shower Calendar"
    # Facts are credited to the IMO page they were read from. No fact from IMO → IMO is not listed as a source.
    for html_url in ("https://www.imo.net/resources/calendar/", "https://www.imo.net/resources/"):
        try:
            r = _http_get(html_url)
            text = _strip_html(r.text)
            m = re.search(re.escape(shower_slug.replace("-", " ")), text, re.I)
            if m:
                window = text[max(0, m.start() - 100):m.end() + 1400]
                sents = extract_sentences(window, topic=topic, max_n=max_facts)
                if sents:
                    claims = [{"fact": s, "source_title": title, "source_url": html_url} for s in sents]
                    return claims, [{"title": title, "url": html_url}]
        except Exception:
            continue
    return [], []


def _fetch_nasa_images_api(topic, max_facts=5):
    q = urllib.parse.quote(topic)
    api_url = f"https://images-api.nasa.gov/search?q={q}&media_type=image"
    r = _http_get(api_url)
    items = (r.json().get("collection") or {}).get("items") or []
    claims, sources = [], []
    seen_urls = set()
    for it in items[:8]:
        data = (it.get("data") or [{}])[0]
        desc = (data.get("description") or "").strip()
        nasa_id = (data.get("nasa_id") or "").strip()
        title = (data.get("title") or topic).strip()
        if not desc or not nasa_id:
            continue
        page_url = f"https://images.nasa.gov/details/{urllib.parse.quote(nasa_id)}"
        sents = extract_sentences(desc, topic=topic, max_n=2)
        for s in sents:
            if len(claims) < max_facts:
                claims.append({"fact": s, "source_title": f"NASA: {title}", "source_url": page_url})
        if sents and page_url not in seen_urls:
            seen_urls.add(page_url)
            sources.append({"title": f"NASA: {title}", "url": page_url})
        if len(claims) >= max_facts:
            break
    return claims, sources


def _fetch_esa_search(topic, max_facts=3):
    q = urllib.parse.quote(topic)
    url = f"https://www.esa.int/esearch?q={q}"
    r = _http_get(url)
    # Find first ESA article link
    links = re.findall(r'href="(/Science_Exploration/[^"#?]+)"', r.text)
    if not links:
        return [], []
    art_url = "https://www.esa.int" + links[0]
    ar = _http_get(art_url)
    sents = extract_sentences(_strip_html(ar.text), topic=topic, max_n=max_facts)
    title = f"ESA: {topic}"
    return [{"fact": s, "source_title": title, "source_url": art_url} for s in sents], [{"title": title, "url": art_url}]


def fetch_primary_facts(topic, niche=None, description="", extract="", max_facts=6):
    """Fetch facts from primary sources for `topic`.

    Returns:
      {
        "niche": "space" | "engineering" | "earth" | "general",
        "claims": [{"fact": str, "source_title": str, "source_url": str}, ...],
        "sources": [{"title": str, "url": str}, ...],
        "errors": [str, ...],
      }
    """
    niche = niche or detect_niche(topic, description, extract)
    claims, sources, errors = [], [], []
    low = topic.lower()

    if niche == "space":
        shower_slug = next((slug for key, slug in METEOR_SHOWERS.items() if key in low), None)
        if shower_slug:
            for fn in (_fetch_nasa_meteor, _fetch_imo_meteor):
                try:
                    c, s = fn(shower_slug, topic)
                    claims.extend(c)
                    sources.extend(s)
                except Exception as e:
                    errors.append(f"{fn.__name__}: {e}")
        if len(claims) < 3:
            try:
                c, s = _fetch_nasa_images_api(topic, max_facts=max_facts)
                claims.extend(c)
                sources.extend(s)
            except Exception as e:
                errors.append(f"nasa_images_api: {e}")
        if len(claims) < 3:
            try:
                c, s = _fetch_esa_search(topic, max_facts=3)
                claims.extend(c)
                sources.extend(s)
            except Exception as e:
                errors.append(f"esa_search: {e}")
    else:
        # NASA Images API also covers many Earth/engineering topics (Earth Observatory, aviation, acoustics, etc.)
        try:
            c, s = _fetch_nasa_images_api(topic, max_facts=max_facts)
            claims.extend(c)
            sources.extend(s)
        except Exception as e:
            errors.append(f"nasa_images_api: {e}")

    # Deduplicate claims and sanitize sources (strictly excluding Wikipedia & news.google.com)
    dedup_claims, seen_f = [], set()
    for c in claims:
        if is_blocked_source_url(c.get("source_url")):
            continue
        k = re.sub(r"[^a-z0-9]+", " ", c["fact"].lower()).strip()
        if k in seen_f:
            continue
        seen_f.add(k)
        dedup_claims.append(c)
        if len(dedup_claims) >= max_facts:
            break

    used = {c["source_url"] for c in dedup_claims}
    clean_sources = [s for s in sanitize_sources(sources) if s["url"] in used]
    return {
        "niche": niche,
        "claims": dedup_claims,
        "sources": clean_sources,
        "errors": errors,
    }


def attach_claim_sources(spec, claims):
    """Record `claims` on `spec` and set `source` URL on every fact segment (segments[1:-1])."""
    clean_claims = [c for c in (claims or []) if isinstance(c, dict) and not is_blocked_source_url(c.get("source_url"))]
    spec["claims"] = clean_claims
    sources = sanitize_sources(spec.get("sources") or [])
    if not sources and clean_claims:
        sources = sanitize_sources([{"title": c.get("source_title"), "url": c.get("source_url")} for c in clean_claims])
    spec["sources"] = sources
    if not sources:
        return spec

    segs = spec.get("segments") or []
    words_of = lambda t: {w for w in re.findall(r"[a-z0-9]+", (t or "").lower()) if len(w) >= 3}
    claim_sets = [(words_of(c.get("fact", "")), c["source_url"]) for c in clean_claims]

    for i, sg in enumerate(segs):
        if not isinstance(sg, dict):
            continue
        # Exempt closing CTA/ending (last segment) unless it already has a source
        if i == len(segs) - 1 and len(segs) > 1:
            continue
        if sg.get("source") and not is_blocked_source_url(str(sg.get("source"))):
            continue
        sw = words_of(sg.get("text", ""))
        # Only credit a source whose claim actually shares words with this line; otherwise leave it unset
        # so qa_check's claim_sources check flags the line instead of a made-up attribution.
        best_url, best_score = None, 0
        for cw, url in claim_sets:
            score = len(sw & cw)
            if score > best_score:
                best_score, best_url = score, url
        if best_url:
            sg["source"] = best_url
        else:
            sg.pop("source", None)
    return spec
