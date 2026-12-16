#!/usr/bin/env python3
"""
EXPLAINER-3D-15 scene renderer: renders a parameterized 3D/2D explainer scene dict
to a 1080x1920 @ 30fps MP4 via headless Chrome (Metal GPU) + ffmpeg.

Zero external dependencies, zero network at render time, deterministic virtual clock.
"""
import base64
import hashlib
import json
import shutil
import socket
import subprocess
import tempfile
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
BRAND_PATH = ROOT / "brand.json"
CHROME = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
FPS = 30
WIDTH = 1080
HEIGHT = 1920

from explainer_3d.bench import SimpleCDP  # noqa: E402


def load_brand() -> dict:
    try:
        return json.loads(BRAND_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"palette": {"primary": "#FACC15", "accent": "#38BDF8", "background": "#070B16"}}


def validate_scene_config(cfg: dict) -> dict:
    """Validate and normalize an `explainer` scene dict."""
    if not isinstance(cfg, dict):
        raise ValueError("explainer scene config must be a dict")
    out = dict(cfg)
    if "sphere" in out and out["sphere"] is not None:
        sp = out["sphere"]
        if not isinstance(sp, dict):
            raise ValueError("explainer.sphere must be a dict")
        if sp.get("mode", "earth") not in ("earth", "cutaway"):
            raise ValueError("explainer.sphere.mode must be 'earth' or 'cutaway'")
    if "grid" in out and out["grid"] is not None:
        gr = out["grid"]
        if not isinstance(gr, dict):
            raise ValueError("explainer.grid must be a dict")
    if "callouts" in out and out["callouts"] is not None:
        if not isinstance(out["callouts"], list):
            raise ValueError("explainer.callouts must be a list")
    return out


def _launch_chrome(width: int, height: int):
    if not CHROME.is_file():
        raise FileNotFoundError(f"Chrome not found at {CHROME}")
    user_dir = Path(tempfile.mkdtemp(prefix="explainer3d_run_"))
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    scene_url = (HERE / "index.html").as_uri()
    cmd = [
        str(CHROME),
        "--headless=new",
        f"--remote-debugging-port={port}",
        f"--user-data-dir={user_dir}",
        f"--window-size={width},{height}",
        "--hide-scrollbars",
        "--mute-audio",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-background-networking",
        "--disable-component-update",
        "--use-gl=angle",
        "--use-angle=metal",
        "--ignore-gpu-blocklist",
        "--enable-webgl",
        scene_url,
    ]
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    ws_url = None
    for _ in range(80):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/json", timeout=1) as resp:
                targets = json.loads(resp.read().decode())
            page = next((t for t in targets if t.get("type") == "page" and t.get("webSocketDebuggerUrl")), None)
            if page:
                ws_url = page["webSocketDebuggerUrl"]
                break
        except Exception:
            time.sleep(0.15)
    if not ws_url:
        proc.terminate()
        shutil.rmtree(user_dir, ignore_errors=True)
        raise RuntimeError("Chrome DevTools target did not come up")
    cdp = SimpleCDP(ws_url)
    cdp.call("Page.enable")
    cdp.call("Emulation.setDeviceMetricsOverride", {
        "width": width, "height": height, "deviceScaleFactor": 1, "mobile": False,
    })
    for _ in range(60):
        r = cdp.call("Runtime.evaluate", {"expression": "typeof window.setSceneConfig", "returnByValue": True})
        if (r.get("result") or {}).get("value") == "function":
            break
        time.sleep(0.1)
    return proc, cdp, user_dir


def _stop_chrome(proc, cdp, user_dir: Path):
    if cdp:
        cdp.close()
    if proc:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
    if user_dir:
        shutil.rmtree(user_dir, ignore_errors=True)


def render_sample_frames(scene_cfg: dict, frame_indices: list, width: int = WIDTH, height: int = HEIGHT) -> list:
    """Render specific frame indices and return a list of PNG byte buffers (used for determinism tests)."""
    cfg = validate_scene_config(scene_cfg)
    brand = load_brand()
    proc, cdp, user_dir = _launch_chrome(width, height)
    try:
        cdp.call("Runtime.evaluate", {
            "expression": f"window.setSceneConfig({json.dumps(cfg)}, {json.dumps(brand)})",
            "returnByValue": True,
        })
        out = []
        for idx in frame_indices:
            cdp.call("Runtime.evaluate", {"expression": f"window.renderFrame({int(idx)})", "returnByValue": True})
            shot = cdp.call("Page.captureScreenshot", {"format": "png", "fromSurface": True})
            out.append(base64.b64decode(shot["data"]))
        return out
    finally:
        _stop_chrome(proc, cdp, user_dir)


def render_scene(scene_cfg: dict, duration: float, out_mp4: Path, ff: str = None,
                 width: int = WIDTH, height: int = HEIGHT) -> Path:
    """Render an explainer scene config for `duration` seconds to `out_mp4` (1080x1920 @ 30fps)."""
    cfg = validate_scene_config(scene_cfg)
    brand = load_brand()
    ff_bin = ff or shutil.which("ffmpeg") or str(Path.home() / "bin" / "ffmpeg")
    n_frames = max(1, int(round(float(duration) * FPS)))
    out_mp4 = Path(out_mp4)
    out_mp4.parent.mkdir(parents=True, exist_ok=True)

    proc, cdp, user_dir = _launch_chrome(width, height)
    ff_proc = None
    try:
        cdp.call("Runtime.evaluate", {
            "expression": f"window.setSceneConfig({json.dumps(cfg)}, {json.dumps(brand)})",
            "returnByValue": True,
        })
        ff_cmd = [
            ff_bin, "-y", "-hide_banner", "-loglevel", "error",
            "-f", "image2pipe", "-vcodec", "png", "-r", str(FPS), "-i", "-",
            "-c:v", "libx264", "-preset", "medium", "-crf", "18", "-pix_fmt", "yuv420p",
            "-movflags", "+faststart",
            str(out_mp4),
        ]
        ff_proc = subprocess.Popen(ff_cmd, stdin=subprocess.PIPE)
        for i in range(n_frames):
            cdp.call("Runtime.evaluate", {"expression": f"window.renderFrame({i})", "returnByValue": True})
            shot = cdp.call("Page.captureScreenshot", {"format": "png", "fromSurface": True})
            ff_proc.stdin.write(base64.b64decode(shot["data"]))
        ff_proc.stdin.close()
        rc = ff_proc.wait(timeout=60)
        if rc != 0:
            raise RuntimeError(f"ffmpeg exited {rc}")
        return out_mp4
    finally:
        if ff_proc and ff_proc.poll() is None:
            try:
                ff_proc.stdin.close()
            except Exception:
                pass
            ff_proc.terminate()
        _stop_chrome(proc, cdp, user_dir)
