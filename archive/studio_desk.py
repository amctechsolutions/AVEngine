#!/usr/bin/env python3
"""Studio Desk: one local page for every kind of video (Shorts, course lessons, ads, legacy renders).

  python3 ~/AVEngine/studio_desk.py            # then open http://127.0.0.1:8795

Design
- Every video is one common record: kind, format, destination, stage, files, flags.
- A kind is one scanner function in KINDS that finds that kind's existing files. Add a kind = add a scanner;
  the page never changes.
- Read-only over existing files. The only file it writes is ~/faceless_content/desk_state.json
  (review ticks, publish text, notes, destination, footage-check results). It never touches specs,
  course/BOARD.md (owned by the course agents) or faceless_studio.db.
- Free actions only: the footage check (topic_check.py, run on click, never in bulk). No renders, no paid calls,
  no uploads: you post by hand.
- Loopback only, Host-checked, Origin-checked POSTs, media served only from allow-listed folders.
"""
import json, os, re, subprocess, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs

PORT = int(os.environ.get("STUDIO_DESK_PORT", "8795"))
HOME = Path.home()
AV = Path(__file__).resolve().parent
FC = HOME / "faceless_content"
STATE_FILE = FC / "desk_state.json"
MEDIA_ROOTS = [FC.resolve(), (AV / "course").resolve()]
MEDIA_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".mp4": "video/mp4", ".mp3": "audio/mpeg"}
SAFE_SLUG = re.compile(r"^[a-z0-9_\-]{1,60}$")
ALLOWED_HOSTS = {f"127.0.0.1:{PORT}", f"localhost:{PORT}"}
ALLOWED_ORIGINS = {f"http://{h}" for h in ALLOWED_HOSTS}
LOCK = threading.Lock()

# ---------------------------------------------------------------- state (the only thing this tool writes)

def load_state():
    try:
        return json.loads(STATE_FILE.read_text())
    except (OSError, ValueError):
        return {}


def save_state(st):
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, indent=1, ensure_ascii=False))
    os.chmod(tmp, 0o600)
    tmp.replace(STATE_FILE)


def read_json(p):
    try:
        return json.loads(Path(p).read_text())
    except (OSError, ValueError):
        return None


def media(p):
    return "/media?p=" + str(p) if p and Path(p).exists() else None


# ---------------------------------------------------------------- renders (folders named <slug>_<timestamp>)

def renders_for(slug):
    out = []
    for parent in (FC / "viral_recreation", FC / "local_only"):
        if not parent.is_dir():
            continue
        for d in parent.iterdir():
            base, _, ts = d.name.rpartition("_")
            if not d.is_dir() or base != slug or not ts.isdigit():  # exact slug, never a prefix match
                continue
            mp4 = next(iter(sorted(d.glob(f"{slug}*.mp4"))), None)
            meta = read_json(d / "render.json")  # written by renders since 12-05; older ones fall back to the licence log
            out.append({"folder": str(d), "ts": int(ts), "local_only": parent.name == "local_only",
                        "video": media(mp4), "contact_sheet": media(d / "contact_sheet.png"),
                        "dry_run": bool(meta["dry_run"]) if meta else not (d / "licenses.json").exists(),
                        "finish": {k: meta.get(k) for k in ("transitions", "captions", "audio", "music", "no_spend")} if meta else None})
    return sorted(out, key=lambda r: -r["ts"])


# ---------------------------------------------------------------- kinds: one scanner each

STAGES = {
    "short": ["Script", "Footage checked", "Rendered", "Reviewed", "Ready to post", "Posted"],
    "course": ["Research", "Lab", "Script", "QA", "Owner", "Record", "Published"],
    "ad": ["Script", "Rendered", "Reviewed", "Ready to post", "Posted"],
    "legacy": ["Rendered", "Reviewed", "Ready to post", "Posted"],
}


def scan_shorts():
    items = []
    sources = [("spec", p) for p in sorted((AV / "specs").glob("*.json"))] + \
              [("draft", p) for p in sorted((HOME / "drafts").glob("*.json"))]
    for origin, p in sources:
        s = read_json(p) or {}
        if s.get("format") == "course":
            continue  # course specs belong to the course kind
        slug = s.get("slug") or p.stem
        segs = s.get("segments") or []
        flags = []
        if s.get("local_only") or origin == "draft":
            flags.append("LOCAL ONLY")
        if s.get("needs_fact_check"):
            flags.append("NEEDS FACT CHECK")
        items.append({
            "id": f"short:{origin}:{slug}", "kind": "short", "slug": slug, "origin": origin,
            "title": s.get("title") or slug, "format": s.get("aspect_ratio", "9:16"),
            "default_destination": "Continuum",
            "spec_path": str(p), "flags": flags,
            "ai_scenes": [i + 1 for i, g in enumerate(segs) if g.get("ai")],
            "script": [{"label": g.get("label", ""), "text": g.get("text", ""), "ai": bool(g.get("ai"))} for g in segs],
            "sources": s.get("sources") or [], "hedge_notes": s.get("hedge_notes") or [],
            "renders": renders_for(slug), "can_check_footage": True,
        })
    return items


def board_rows():
    rows = {}
    board = AV / "course" / "BOARD.md"
    try:
        lines = board.read_text().splitlines()
    except OSError:
        return rows
    for ln in lines:
        cells = [c.strip() for c in ln.strip().strip("|").split("|")]
        if len(cells) >= 7 and cells[0].isdigit():
            rows[int(cells[0])] = cells
    return rows


def scan_course():
    items, rows = [], board_rows()
    specs = [("course", p) for p in sorted((AV / "course" / "specs").glob("*.json"))] + \
            [("spec", p) for p in sorted((AV / "specs").glob("*.json"))]
    for origin, p in specs:
        s = read_json(p) or {}
        if origin == "spec" and s.get("format") != "course":
            continue
        slug = s.get("slug") or p.stem
        m = re.match(r"(\d+)", slug)
        row = rows.get(int(m.group(1))) if (m and origin == "course") else None
        board = {}
        if row:  # columns: # | Lesson | Research | Lab | Script | QA | Owner | Notes
            for name, cell in zip(["Research", "Lab", "Script", "QA", "Owner"], row[2:7]):
                board[name] = cell
        items.append({
            "id": f"course:{origin}:{slug}", "kind": "course", "slug": slug, "origin": origin,
            "title": s.get("title") or slug, "format": s.get("aspect_ratio", "16:9"),
            "default_destination": "Course", "spec_path": str(p),
            "flags": [] if row else ["NOT ON BOARD"], "board": board,
            "script": [{"label": g.get("label", g.get("segment_type", "")), "text": g.get("text", g.get("narration", "")),
                        "ai": bool(g.get("ai"))} for g in (s.get("segments") or [])],
            "sources": s.get("sources") or [], "hedge_notes": s.get("hedge_notes") or [],
            "renders": [], "can_check_footage": False,
            "note": "Course status comes from course/BOARD.md (read-only here). Team view: http://127.0.0.1:8790",
        })
    return items


def scan_ads():
    items = []
    for p in sorted((FC / "ads").glob("*.json")) if (FC / "ads").is_dir() else []:
        s = read_json(p) or {}
        items.append({"id": f"ad:file:{p.stem}", "kind": "ad", "slug": p.stem, "origin": "file",
                      "title": s.get("title") or p.stem, "format": s.get("aspect_ratio", "9:16"),
                      "default_destination": "Ads", "spec_path": str(p), "flags": [],
                      "script": [{"label": g.get("emotion", ""), "text": g.get("line", g.get("text", "")), "ai": True}
                                 for g in (s.get("segments") or [])],
                      "sources": [], "hedge_notes": [], "renders": [], "can_check_footage": False})
    return items


def scan_legacy():
    items = []
    d = FC / "approved_for_upload"
    for p in sorted(d.glob("*.json")) if d.is_dir() else []:
        s = read_json(p) or {}
        mp4 = p.with_suffix(".mp4")
        kit = d / f"{p.stem}_publishing_kit.txt"
        flags = ["OLDER FLOW"]
        try:
            if "FirstSignal" in kit.read_text():
                flags.append("FIRSTSIGNAL BRANDING")
        except OSError:
            pass
        items.append({"id": f"legacy:approved:{p.stem}", "kind": "legacy", "slug": p.stem, "origin": "approved",
                      "title": s.get("title") or p.stem, "format": s.get("aspect_ratio", "?"),
                      "default_destination": "", "spec_path": str(p), "flags": flags,
                      "script": [{"label": "", "text": s.get("script", ""), "ai": False}] if s.get("script") else [],
                      "sources": [], "hedge_notes": [], "can_check_footage": False,
                      "renders": [{"folder": str(d), "ts": int(p.stat().st_mtime), "local_only": False,
                                   "video": media(mp4), "contact_sheet": None, "dry_run": False}]})
    return items


KINDS = {"short": scan_shorts, "course": scan_course, "ad": scan_ads, "legacy": scan_legacy}

# ---------------------------------------------------------------- stage logic + ready gate

def ready_blockers(it, st):
    b = []
    if "LOCAL ONLY" in it["flags"] or "NEEDS FACT CHECK" in it["flags"]:
        b.append("Local-only or unchecked draft: it cannot be published")
    if any(f in it["flags"] for f in ("FIRSTSIGNAL BRANDING",)):
        b.append("Carries old FirstSignal branding")
    real = [r for r in it.get("renders", []) if r["video"] and not r["dry_run"] and not r["local_only"]]
    if it["kind"] != "course" and not real:
        b.append("No real (non-dry-run, publishable) render yet")
    if not st.get("reviewed"):
        b.append("Contact sheet / video not marked reviewed")
    if it.get("ai_scenes") and not st.get("ai_label_ok"):
        b.append(f"AI scenes {it['ai_scenes']}: confirm the AI label is in the description")
    pub = st.get("publish", {})
    if not (pub.get("title") or "").strip() or not (pub.get("description") or "").strip():
        b.append("Publish title and description not written")
    return b


def stage_of(it, st):
    names = STAGES[it["kind"]]
    if it["kind"] == "course":
        def lead(cell):  # judge only the cell's leading status word ("STALE: ... prior PASS" is NOT done)
            m = re.match(r"\s*([A-Z][A-Z\-]*)", cell.upper())
            return m.group(1) if m else ""
        done = [n for n in names if lead(it["board"].get(n, "")) in ("DONE", "PASS", "REV", "REVISED", "PUBLISHED")]
        cur = next((n for n in names if n not in done), names[-1])
        return {"names": names, "done": done, "current": cur}
    done = []
    if it["kind"] in ("short", "ad") and it["script"]:
        done.append("Script")
    if st.get("footage_check", {}).get("ok"):
        done.append("Footage checked")
    if any(r["video"] and not r["dry_run"] for r in it.get("renders", [])):
        done.append("Rendered")
    if st.get("reviewed"):
        done.append("Reviewed")
    if st.get("ready"):
        done.append("Ready to post")
    if st.get("posted"):
        done.append("Posted")
    done = [n for n in names if n in done]
    cur = next((n for n in names if n not in done), "Posted")
    return {"names": names, "done": done, "current": "Dropped" if st.get("dropped") else cur}


def all_items():
    st_all = load_state()
    items = []
    for kind, fn in KINDS.items():
        try:
            items += fn()
        except Exception as e:  # one broken kind must not take down the page
            items.append({"id": f"{kind}:error", "kind": kind, "slug": "error", "origin": "", "title": f"{kind} scanner failed: {e}",
                          "format": "", "default_destination": "", "flags": ["ERROR"], "script": [], "renders": [],
                          "sources": [], "hedge_notes": [], "can_check_footage": False, "spec_path": ""})
    for it in items:
        st = st_all.get(it["id"], {})
        it["state"] = st
        it["destination"] = st.get("destination", it["default_destination"])
        it["stage"] = stage_of(it, st) if it["slug"] != "error" else {"names": [], "done": [], "current": "Error"}
        it["blockers"] = ready_blockers(it, st) if it["slug"] != "error" else []
    return items


# ---------------------------------------------------------------- actions

FLAGS = {"reviewed", "ai_label_ok", "ready", "posted", "dropped"}
TEXTS = {"title", "description", "notes", "destination"}


def run_footage_check(item_id, spec_path):
    try:
        r = subprocess.run([sys.executable, str(AV / "topic_check.py"), spec_path], cwd=str(AV),
                           capture_output=True, text=True, timeout=240)
        out = (r.stdout + r.stderr)[-3000:]
        ok = r.returncode == 0 and "zero-footage scenes: none" in out
    except subprocess.TimeoutExpired:
        out, ok = "timed out after 240 s", False
    with LOCK:
        st = load_state()
        st.setdefault(item_id, {})["footage_check"] = {"time": int(time.time()), "ok": ok, "output": out, "running": False}
        save_state(st)


def do_action(body):
    item_id, op = body.get("id", ""), body.get("op", "")
    items = {i["id"]: i for i in all_items()}
    it = items.get(item_id)
    if not it:
        return 404, {"error": "unknown item"}
    with LOCK:
        st = load_state()
        cur = st.setdefault(item_id, {})
        if op == "flag" and body.get("flag") in FLAGS:
            val = bool(body.get("value"))
            if body["flag"] in ("ready", "posted") and val and it["blockers"]:
                return 409, {"error": "Not ready", "blockers": it["blockers"]}
            cur[body["flag"]] = val
        elif op == "text" and body.get("field") in TEXTS:
            val = str(body.get("value", ""))[:5000]
            if body["field"] in ("title", "description"):
                cur.setdefault("publish", {})[body["field"]] = val
            else:
                cur[body["field"]] = val
        elif op == "footage_check" and it.get("can_check_footage"):
            if cur.get("footage_check", {}).get("running"):
                return 409, {"error": "already running"}
            if not SAFE_SLUG.match(it["slug"]):
                return 400, {"error": "bad slug"}
            cur["footage_check"] = {"running": True, "time": int(time.time())}
            threading.Thread(target=run_footage_check, args=(item_id, it["spec_path"]), daemon=True).start()
        else:
            return 400, {"error": "bad op"}
        save_state(st)
    return 200, {"ok": True}


# ---------------------------------------------------------------- HTTP

class H(BaseHTTPRequestHandler):
    def _host_ok(self):
        return self.headers.get("Host", "") in ALLOWED_HOSTS

    def _send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else (json.dumps(body) if ctype == "application/json" else body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; media-src 'self'; img-src 'self'")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if not self._host_ok():
            return self._send(403, {"error": "bad host"})
        u = urlparse(self.path)
        if u.path == "/":
            return self._send(200, PAGE, "text/html; charset=utf-8")
        if u.path == "/api/items":
            return self._send(200, {"items": all_items(), "kinds": list(KINDS), "stages": STAGES})
        if u.path == "/media":
            return self._media(parse_qs(u.query).get("p", [""])[0])
        return self._send(404, {"error": "not found"})

    def _media(self, p):
        try:
            rp = Path(p).resolve(strict=True)
        except (OSError, RuntimeError):
            return self._send(404, {"error": "not found"})
        if not any(rp == r or r in rp.parents for r in MEDIA_ROOTS) or rp.suffix.lower() not in MEDIA_TYPES:
            return self._send(403, {"error": "forbidden"})
        size = rp.stat().st_size
        start, end = 0, size - 1
        m = re.match(r"bytes=(\d*)-(\d*)", self.headers.get("Range", ""))
        if m and (m.group(1) or m.group(2)):
            if m.group(1):
                start = int(m.group(1))
                end = int(m.group(2)) if m.group(2) else size - 1
            else:
                start = max(0, size - int(m.group(2)))
            end = min(end, size - 1)
            if start > end:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.end_headers()
                return
        self.send_response(206 if m and (m.group(1) or m.group(2)) else 200)
        self.send_header("Content-Type", MEDIA_TYPES[rp.suffix.lower()])
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        if m and (m.group(1) or m.group(2)):
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        with open(rp, "rb") as f:
            f.seek(start)
            left = end - start + 1
            while left > 0:
                chunk = f.read(min(1 << 16, left))
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    return
                left -= len(chunk)

    def do_POST(self):
        if not self._host_ok() or self.headers.get("Origin", "") not in ALLOWED_ORIGINS:
            return self._send(403, {"error": "forbidden"})
        if urlparse(self.path).path != "/api/action" or "application/json" not in self.headers.get("Content-Type", ""):
            return self._send(400, {"error": "bad request"})
        try:
            n = min(int(self.headers.get("Content-Length", "0")), 20000)
            body = json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            return self._send(400, {"error": "bad json"})
        code, out = do_action(body)
        return self._send(code, out)

    def log_message(self, *a):
        pass


PAGE = r"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><title>Studio Desk</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
:root{--bg:#f6f5f2;--card:#fff;--ink:#1d1d1f;--mute:#6e6e73;--line:#e3e1dc;--accent:#2f5bd3;--ok:#1f8a4c;--warn:#b25b00;--bad:#b3261e}
@media (prefers-color-scheme:dark){:root{--bg:#161618;--card:#1f1f22;--ink:#ececf0;--mute:#9a9aa2;--line:#2e2e33;--accent:#7c9bff;--ok:#4cc38a;--warn:#f0a450;--bad:#ff7b72}}
*{box-sizing:border-box}body{margin:0;font:15px/1.45 -apple-system,system-ui,sans-serif;background:var(--bg);color:var(--ink)}
header{padding:18px 24px 8px;display:flex;gap:16px;align-items:baseline;flex-wrap:wrap}h1{font-size:20px;margin:0}
.sub{color:var(--mute);font-size:13px}.tabs{display:flex;gap:6px;padding:0 24px 12px;flex-wrap:wrap}
.tabs button{border:1px solid var(--line);background:var(--card);color:var(--ink);padding:5px 12px;border-radius:999px;cursor:pointer}
.tabs button.on{background:var(--accent);color:#fff;border-color:var(--accent)}
main{display:grid;grid-template-columns:minmax(300px,420px) 1fr;gap:16px;padding:0 24px 24px}
@media (max-width:900px){main{grid-template-columns:1fr}}
.list{display:flex;flex-direction:column;gap:8px}.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:10px 12px;cursor:pointer}
.card.sel{outline:2px solid var(--accent)}.card .t{font-weight:600}.meta{color:var(--mute);font-size:12px;margin-top:2px}
.badge{display:inline-block;font-size:11px;font-weight:600;padding:1px 6px;border-radius:4px;margin:4px 4px 0 0;border:1px solid currentColor}
.b-warn{color:var(--warn)}.b-bad{color:var(--bad)}.b-ok{color:var(--ok)}.b-mute{color:var(--mute)}
.stages{display:flex;gap:3px;margin-top:6px}.stages span{flex:1;height:5px;border-radius:3px;background:var(--line)}
.stages span.d{background:var(--ok)}.stages span.c{background:var(--accent)}
.detail{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:16px 18px;min-height:300px}
.detail h2{margin:0 0 4px;font-size:18px}.row{display:flex;gap:16px;flex-wrap:wrap;align-items:flex-start}
.steps{display:flex;flex-wrap:wrap;gap:6px;margin:10px 0}.steps span{font-size:12px;padding:3px 8px;border-radius:999px;border:1px solid var(--line);color:var(--mute)}
.steps span.d{color:var(--ok);border-color:var(--ok)}.steps span.c{color:#fff;background:var(--accent);border-color:var(--accent)}
section{margin-top:16px}section h3{font-size:13px;text-transform:uppercase;letter-spacing:.04em;color:var(--mute);margin:0 0 6px}
ol.script{margin:0;padding-left:20px}ol.script li{margin:3px 0}.lab{font-size:11px;color:var(--mute);font-weight:600;margin-right:6px}
video{max-height:420px;max-width:100%;border-radius:8px;background:#000}img.sheet{max-width:100%;border-radius:6px;border:1px solid var(--line)}
input[type=text],textarea,select{width:100%;font:inherit;padding:6px 8px;border:1px solid var(--line);border-radius:6px;background:var(--bg);color:var(--ink)}
textarea{min-height:90px}.btn{font:inherit;padding:5px 12px;border-radius:6px;border:1px solid var(--line);background:var(--bg);color:var(--ink);cursor:pointer}
.btn.p{background:var(--accent);color:#fff;border-color:var(--accent)}.btn:disabled{opacity:.5;cursor:default}
pre{white-space:pre-wrap;font-size:12px;background:var(--bg);border:1px solid var(--line);padding:8px;border-radius:6px;max-height:260px;overflow:auto}
ul.block{margin:4px 0;padding-left:18px;color:var(--warn)}label.ck{display:block;margin:4px 0}.empty{color:var(--mute);padding:40px;text-align:center}
.fieldrow{display:flex;gap:6px;align-items:center;margin:4px 0}.fieldrow>*:first-child{flex:1}
</style></head><body>
<header><h1>Studio Desk</h1><span class="sub" id="sum"></span><span class="sub">Local only · nothing is uploaded or paid from here</span></header>
<div class="tabs" id="tabs"></div>
<main><div class="list" id="list"></div><div class="detail" id="detail"><div class="empty">Pick a video on the left.</div></div></main>
<script>
const KIND_NAME={short:"Shorts",course:"Course",ad:"Ads",legacy:"Older videos"};
let DATA=[],FILTER="all",SEL=null;
const el=(t,a={},...kids)=>{const e=document.createElement(t);for(const[k,v]of Object.entries(a)){if(k==="class")e.className=v;else if(k.startsWith("on"))e.addEventListener(k.slice(2),v);else if(v!==undefined&&v!==null)e.setAttribute(k,v)}for(const c of kids.flat()){if(c==null)continue;e.append(c.nodeType?c:document.createTextNode(String(c)))}return e};
const flagClass=f=>/LOCAL|FACT|ERROR|BRANDING/.test(f)?"b-bad":/OLDER|NOT ON/.test(f)?"b-warn":"b-mute";
async function load(){const r=await fetch("/api/items");const j=await r.json();DATA=j.items;render()}
async function act(body){const r=await fetch("/api/action",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(body)});const j=await r.json();if(!r.ok)alertBox(j);await load()}
function alertBox(j){const d=document.getElementById("msg");if(d){d.textContent=(j.error||"error")+(j.blockers?": "+j.blockers.join("; "):"")}}
function render(){
 const counts={};DATA.forEach(i=>counts[i.kind]=(counts[i.kind]||0)+1);
 const posted=DATA.filter(i=>i.state.posted).length,ready=DATA.filter(i=>i.state.ready&&!i.state.posted).length;
 document.getElementById("sum").textContent=`${DATA.length} videos · ${ready} ready to post · ${posted} posted`;
 const tabs=document.getElementById("tabs");tabs.replaceChildren(...["all","short","course","ad","legacy"].map(k=>el("button",{class:FILTER===k?"on":"",onclick:()=>{FILTER=k;render()}},(k==="all"?"All":KIND_NAME[k])+" ("+(k==="all"?DATA.length:(counts[k]||0))+")")));
 const list=document.getElementById("list");const items=DATA.filter(i=>FILTER==="all"||i.kind===FILTER);
 list.replaceChildren(...(items.length?items.map(card):[el("div",{class:"empty"},"Nothing of this kind yet.")]));
 const cur=DATA.find(i=>i.id===SEL);if(cur)detail(cur)}
function bar(st){return el("div",{class:"stages"},st.names.map(n=>el("span",{class:st.done.includes(n)?"d":(st.current===n?"c":""),title:n})))}
function card(i){return el("div",{class:"card"+(i.id===SEL?" sel":""),onclick:()=>{SEL=i.id;render()}},
 el("div",{class:"t"},i.title),el("div",{class:"meta"},`${KIND_NAME[i.kind]} · ${i.format} · ${i.destination||"no destination"} · now: ${i.stage.current}`),
 el("div",{},i.flags.map(f=>el("span",{class:"badge "+flagClass(f)},f)),i.state.dropped?el("span",{class:"badge b-mute"},"DROPPED"):null),bar(i.stage))}
function copyBtn(get){return el("button",{class:"btn",onclick:()=>navigator.clipboard.writeText(get())},"Copy")}
function detail(i){
 const s=i.state,pub=s.publish||{},d=document.getElementById("detail");
 const fc=s.footage_check||{};
 const real=i.renders.filter(r=>r.video);
 d.replaceChildren(
  el("h2",{},i.title),el("div",{class:"meta"},`${KIND_NAME[i.kind]} · ${i.origin} · ${i.slug} · ${i.format}`),
  el("div",{},i.flags.map(f=>el("span",{class:"badge "+flagClass(f)},f))),
  el("div",{class:"steps"},i.stage.names.map(n=>el("span",{class:i.stage.done.includes(n)?"d":(i.stage.current===n?"c":"")},n))),
  i.note?el("div",{class:"meta"},i.note):null,
  i.board&&Object.keys(i.board).length?el("section",{},el("h3",{},"Course board"),el("ul",{},Object.entries(i.board).map(([k,v])=>el("li",{},el("b",{},k+": "),v||"—")))):null,
  el("section",{},el("h3",{},"Renders"),real.length?real.slice(0,3).map(r=>el("div",{class:"row",style:"margin-bottom:12px"},
     el("div",{},el("video",{src:r.video,controls:"",preload:"metadata"}),el("div",{class:"meta"},new Date(r.ts*1000).toLocaleString()+(r.dry_run?" · DRY RUN (placeholders)":"")+(r.local_only?" · local only":"")+(r.finish?` · ${r.finish.transitions}, ${r.finish.captions} captions, ${r.finish.audio} audio${r.finish.music?", music "+r.finish.music:""}`:" · classic finish"))),
     r.contact_sheet?el("div",{style:"flex:1;min-width:260px"},el("div",{class:"meta"},"Contact sheet: one frame per scene"),el("img",{class:"sheet",src:r.contact_sheet})):null))
   :el("div",{class:"meta"},"No render yet.")),
  i.script.length?el("section",{},el("h3",{},"Script"),el("ol",{class:"script"},i.script.map(g=>el("li",{},g.label?el("span",{class:"lab"},g.label):null,g.text,g.ai?el("span",{class:"badge b-warn"},"AI"):null)))):null,
  i.sources.length||i.hedge_notes.length?el("section",{},el("h3",{},"Sources & wording rules"),el("ul",{},i.sources.map(x=>el("li",{},x)),i.hedge_notes.map(x=>el("li",{},"Rule: "+x)))):null,
  i.can_check_footage?el("section",{},el("h3",{},"Footage check (free)"),
    el("button",{class:"btn",disabled:fc.running?"":null,onclick:()=>act({id:i.id,op:"footage_check"})},fc.running?"Checking…":"Check footage"),
    fc.time&&!fc.running?el("span",{class:"meta",style:"margin-left:8px"},(fc.ok?"✓ every scene has footage · ":"⚠ some scenes weak · ")+new Date(fc.time*1000).toLocaleString()):null,
    fc.output?el("pre",{},fc.output):null):null,
  el("section",{},el("h3",{},"Publish text"),
    el("div",{class:"fieldrow"},el("input",{type:"text",id:"pt",placeholder:"Title",value:pub.title||""}),copyBtn(()=>document.getElementById("pt").value)),
    el("div",{class:"fieldrow"},el("textarea",{id:"pd",placeholder:"Description (include the AI-disclosure line if any scene is AI)"},pub.description||""),copyBtn(()=>document.getElementById("pd").value)),
    el("div",{class:"fieldrow"},el("input",{type:"text",id:"dest",placeholder:"Destination (channel or playlist)",value:i.destination||""}),el("span")),
    el("textarea",{id:"nt",placeholder:"Notes",style:"min-height:50px"},s.notes||""),
    el("button",{class:"btn p",style:"margin-top:6px",onclick:async()=>{for(const[f,id]of[["title","pt"],["description","pd"],["destination","dest"],["notes","nt"]])await fetch("/api/action",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({id:i.id,op:"text",field:f,value:document.getElementById(id).value})});load()}},"Save")),
  i.kind!=="course"?el("section",{},el("h3",{},"Checklist"),
    ck(i,"reviewed","I watched the video and checked every scene on the contact sheet"),
    i.ai_scenes&&i.ai_scenes.length?ck(i,"ai_label_ok",`AI scenes ${i.ai_scenes.join(", ")}: the AI label is in the description`):null,
    i.blockers.length?el("div",{},el("div",{class:"meta"},"Before “Ready to post”:"),el("ul",{class:"block"},i.blockers.map(b=>el("li",{},b)))):el("div",{class:"meta b-ok"},"Nothing blocking."),
    ck(i,"ready","Ready to post",!!i.blockers.length&&!s.ready),ck(i,"posted","Posted (I published it myself)",!!i.blockers.length&&!s.posted),
    ck(i,"dropped","Dropped (not making this one)"),el("div",{id:"msg",class:"meta b-bad"})):null)}
function ck(i,flag,text,disabled){return el("label",{class:"ck"},el("input",{type:"checkbox",checked:i.state[flag]?"":null,disabled:disabled?"":null,onchange:e=>act({id:i.id,op:"flag",flag,value:e.target.checked})})," "+text)}
load();setInterval(()=>{if(!document.activeElement||!/INPUT|TEXTAREA/.test(document.activeElement.tagName))load()},8000);
</script></body></html>"""

if __name__ == "__main__":
    FC.mkdir(exist_ok=True)
    print(f"Studio Desk on http://127.0.0.1:{PORT}  (loopback only; Ctrl+C to stop)")
    ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()
