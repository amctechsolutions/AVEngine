#!/usr/bin/env python3
"""
Upload an APPROVED render to YouTube as PRIVATE. The owner makes it public in YouTube Studio: that click is the final approval.
Python 3.9 standard library only. Nothing here can publish publicly: privacyStatus is fixed to "private".

One-time setup (owner):
  1. Google Cloud console → new project → enable "YouTube Data API v3" → OAuth consent screen (External, Testing, add yourself as test user)
     → Credentials → OAuth client ID → "Desktop app" → download JSON to ~/.config/avengine/youtube_client.json
  2. python3 youtube_publish.py auth          # opens the browser once; stores a refresh token (mode 600)
Use:
  python3 youtube_publish.py check  <slug>    # runs every gate, prints what would be sent; uploads nothing
  python3 youtube_publish.py upload <slug>    # gates again, then uploads PRIVATE and writes upload.json in the render folder
Gates (all must pass): Studio item Ready + owner fact-check signed + not posted/dropped · title and description written ·
newest real render (not local-only, not dry-run, no placeholders) is newer than the spec · QA has no FAIL · not uploaded before.
Note (Google): uploads from an unaudited API project may be locked private; that matches this tool, which only uploads private.
"""
import base64, hashlib, http.server, json, os, secrets, sys, threading, time, urllib.parse, urllib.request, webbrowser
from pathlib import Path

HERE = Path(__file__).resolve().parent
FC = Path.home() / "faceless_content"
CFG = Path.home() / ".config" / "avengine"
CLIENT, TOKEN = CFG / "youtube_client.json", CFG / "youtube_token.json"
STATE = FC / "desk_state.json"
SCOPE = "https://www.googleapis.com/auth/youtube.upload"
PRIVACY = "private"  # fixed on purpose
CATEGORY = "28"      # Science & Technology


# ---------------------------------------------------------------- gates
def newest_render(slug):
    base = FC / "viral_recreation"
    dirs = [d for d in base.glob(f"{slug}_*") if d.is_dir() and d.name.rpartition("_")[0] == slug and d.name.rpartition("_")[2].isdigit()]
    for d in sorted(dirs, key=lambda d: -int(d.name.rpartition("_")[2])):
        meta = json.loads((d / "render.json").read_text()) if (d / "render.json").exists() else {}
        vid = d / f"{slug}.mp4"
        if vid.exists() and not meta.get("dry_run") and not meta.get("placeholders"):
            return d, meta, vid
    return None, None, None


def gates(slug):
    """Returns (ok, problems, payload). Re-runs QA; reads Studio state; never writes anything except qa.json."""
    problems = []
    spec_p = HERE / "specs" / f"{slug}.json"
    spec = json.loads(spec_p.read_text()) if spec_p.exists() else None
    if not spec:
        return False, [f"no published spec specs/{slug}.json (drafts cannot be uploaded)"], None
    if spec.get("needs_fact_check") or spec.get("local_only"):
        problems.append("spec still needs_fact_check or local_only")
    if str(spec.get("drafted_by") or "").strip().lower().startswith("uncensored"):
        # owner 12-12: "Uncensored is only for local, it won't go to channel". Fixed in code, no override.
        problems.append("written by the uncensored model: local only, never uploaded")
    st = json.loads(STATE.read_text()) if STATE.exists() else {}
    items = {k: v for k, v in st.items() if k.startswith("short:") and k.rsplit(":", 1)[-1] == slug}
    item = next(iter(items.values()), None)
    if not item:
        problems.append("no Studio record for this short (mark it Ready in /studio first)")
        item = {}
    if not item.get("ready"):
        problems.append("not marked Ready in /studio")
    if not (item.get("fact_check") or {}).get("signed"):
        problems.append("owner fact-check not signed")
    if item.get("posted") or item.get("dropped"):
        problems.append("already marked Posted or Dropped")
    pub = item.get("publish") or {}
    title, desc = (pub.get("title") or "").strip(), (pub.get("description") or "").strip()
    if not title or not desc:
        problems.append("publish title/description not written")
    if len(title) > 100:
        problems.append(f"title is {len(title)} chars (YouTube max 100)")
    folder, meta, vid = newest_render(slug)
    if not folder:
        problems.append("no real render (non-dry-run, no placeholders) in viral_recreation/")
    else:
        if spec_p.stat().st_mtime > vid.stat().st_mtime:
            problems.append("render is older than the spec: re-render first")
        if (folder / "upload.json").exists():
            problems.append(f"already uploaded: {json.loads((folder / 'upload.json').read_text()).get('url')}")
        import qa_check
        qa = qa_check.run(folder)
        if not qa or qa["fails"]:
            problems.append("QA has failures: " + ", ".join(c["label"] for c in (qa or {}).get("checks", []) if c["status"] == "fail"))
    ai = [i + 1 for i, s in enumerate(spec.get("segments", [])) if s.get("ai")]
    payload = {"snippet": {"title": title, "description": desc, "categoryId": CATEGORY,
                           "tags": [t for t in (spec.get("tags") or [])][:15], "defaultLanguage": "en", "defaultAudioLanguage": "en"},
               "status": {"privacyStatus": PRIVACY, "selfDeclaredMadeForKids": False, "containsSyntheticMedia": bool(ai)},
               "_video": str(vid) if vid else None, "_folder": str(folder) if folder else None, "_ai_scenes": ai}
    return not problems, problems, payload


# ---------------------------------------------------------------- OAuth (installed app, loopback + PKCE)
def client():
    if not CLIENT.exists():
        sys.exit(f"❌ missing {CLIENT}: see setup at the top of this file")
    c = json.loads(CLIENT.read_text())
    return c.get("installed") or c.get("web")


def post_form(url, data):
    req = urllib.request.Request(url, data=urllib.parse.urlencode(data).encode(), headers={"Content-Type": "application/x-www-form-urlencoded"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())


def save_token(tok):
    CFG.mkdir(parents=True, exist_ok=True)
    os.chmod(CFG, 0o700)
    tmp = TOKEN.with_suffix(".tmp")
    tmp.write_text(json.dumps(tok)); os.chmod(tmp, 0o600); tmp.replace(TOKEN)


def auth():
    c = client()
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    state = secrets.token_urlsafe(16)
    got = {}

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            if q.get("state", [""])[0] == state:
                got.update({k: v[0] for k, v in q.items()})
            self.send_response(200); self.end_headers()
            self.wfile.write(b"Done. You can close this tab and return to the terminal.")

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    redirect = f"http://127.0.0.1:{srv.server_port}/"
    url = c["auth_uri"] + "?" + urllib.parse.urlencode({
        "client_id": c["client_id"], "redirect_uri": redirect, "response_type": "code", "scope": SCOPE,
        "access_type": "offline", "prompt": "consent", "state": state, "code_challenge": challenge, "code_challenge_method": "S256"})
    print("Opening the Google consent page. Sign in and allow 'Manage your YouTube videos' (upload).")
    webbrowser.open(url)
    t = threading.Thread(target=srv.handle_request); t.start(); t.join(300)
    srv.server_close()
    if "code" not in got:
        sys.exit("❌ no authorization received (closed, denied or timed out)")
    tok = post_form(c["token_uri"], {"code": got["code"], "client_id": c["client_id"], "client_secret": c.get("client_secret", ""),
                                     "redirect_uri": redirect, "grant_type": "authorization_code", "code_verifier": verifier})
    tok["obtained"] = int(time.time())
    save_token(tok)
    print(f"✅ authorized; token stored in {TOKEN} (mode 600)")


def access_token():
    if not TOKEN.exists():
        sys.exit("❌ not authorized: run  python3 youtube_publish.py auth")
    tok = json.loads(TOKEN.read_text())
    if time.time() < tok.get("obtained", 0) + tok.get("expires_in", 0) - 120:
        return tok["access_token"]
    c = client()
    new = post_form(c["token_uri"], {"client_id": c["client_id"], "client_secret": c.get("client_secret", ""),
                                     "refresh_token": tok["refresh_token"], "grant_type": "refresh_token"})
    tok.update(new); tok["obtained"] = int(time.time())
    save_token(tok)
    return tok["access_token"]


# ---------------------------------------------------------------- upload (resumable)
def upload(payload):
    video = Path(payload["_video"])
    body = {k: v for k, v in payload.items() if not k.startswith("_")}
    assert body["status"]["privacyStatus"] == "private"
    size = video.stat().st_size
    at = access_token()
    init = urllib.request.Request(
        "https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&part=snippet,status",
        data=json.dumps(body).encode(), method="POST",
        headers={"Authorization": f"Bearer {at}", "Content-Type": "application/json; charset=UTF-8",
                 "X-Upload-Content-Type": "video/mp4", "X-Upload-Content-Length": str(size)})
    with urllib.request.urlopen(init, timeout=60) as r:
        loc = r.headers["Location"]
    with open(video, "rb") as f:
        put = urllib.request.Request(loc, data=f, method="PUT", headers={"Content-Type": "video/mp4", "Content-Length": str(size)})
        with urllib.request.urlopen(put, timeout=1800) as r:
            res = json.loads(r.read())
    return res


def main():
    if len(sys.argv) < 2 or sys.argv[1] not in ("auth", "check", "upload") or (sys.argv[1] != "auth" and len(sys.argv) != 3):
        sys.exit(__doc__)
    cmd = sys.argv[1]
    if cmd == "auth":
        return auth()
    slug = sys.argv[2]
    ok, problems, payload = gates(slug)
    show = {k: v for k, v in (payload or {}).items() if not k.startswith("_")}
    print(json.dumps(show, indent=1, ensure_ascii=False))
    if payload:
        print(f"video: {payload['_video']}\nAI scenes: {payload['_ai_scenes'] or 'none'} → containsSyntheticMedia={bool(payload['_ai_scenes'])}")
    if not ok:
        print("❌ not uploadable:\n  - " + "\n  - ".join(problems))
        return 1
    if cmd == "check":
        print("✅ all gates pass. 'upload' would send this as PRIVATE.")
        return 0
    res = upload(payload)
    rec = {"video_id": res.get("id"), "url": f"https://youtu.be/{res.get('id')}", "privacy": res.get("status", {}).get("privacyStatus"),
           "uploaded": int(time.time()), "title": show["snippet"]["title"],
           "next": "Owner: open YouTube Studio, check the altered/synthetic setting, then set visibility to Public yourself."}
    p = Path(payload["_folder"]) / "upload.json"
    p.write_text(json.dumps(rec, indent=1)); os.chmod(p, 0o600)
    print(f"✅ uploaded PRIVATE: {rec['url']}  (make it public in YouTube Studio when you are ready)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
