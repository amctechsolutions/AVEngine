#!/usr/bin/env python3
"""
EXPLAINER-3D-15 Phase 0 — 5-second (150-frame) headless Chrome WebGL render benchmark.

Zero external dependencies (Python stdlib + installed Google Chrome + ffmpeg).
Zero network access at render time. Virtual frame clock (`window.renderFrame(i)`).
Writes `explainer_3d/bench_result.json` and scratch MP4s for owner playback.
"""
import base64
import hashlib
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
CHROME = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
FFMPEG = shutil.which("ffmpeg") or str(Path.home() / "bin" / "ffmpeg")
FRAMES = 150
FPS = 30


class SimpleCDP:
    """Minimal stdlib RFC 6455 WebSocket client for Chrome DevTools Protocol."""

    def __init__(self, ws_url: str, timeout: float = 60.0):
        u = urllib.parse.urlparse(ws_url)
        host = u.hostname or "127.0.0.1"
        port = u.port or 80
        path = u.path + (f"?{u.query}" if u.query else "")
        self.sock = socket.create_connection((host, port), timeout=timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self.sock.sendall(req.encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise RuntimeError("WebSocket handshake failed")
            buf += chunk
        self._buf = buf.split(b"\r\n\r\n", 1)[1]
        self._mid = 0

    def _recv_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise RuntimeError("WebSocket closed")
            self._buf += chunk
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def _send_text(self, text: str) -> None:
        data = text.encode("utf-8")
        mask = os.urandom(4)
        header = bytearray([0x81])
        n = len(data)
        if n < 126:
            header.append(0x80 | n)
        elif n < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", n))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", n))
        header.extend(mask)
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(data))
        self.sock.sendall(bytes(header) + masked)

    def _recv_frame(self) -> tuple:
        b1, b2 = self._recv_exact(2)
        opcode = b1 & 0x0F
        n = b2 & 0x7F
        if n == 126:
            n = struct.unpack("!H", self._recv_exact(2))[0]
        elif n == 127:
            n = struct.unpack("!Q", self._recv_exact(8))[0]
        payload = self._recv_exact(n)
        return opcode, payload

    def call(self, method: str, params: dict = None) -> dict:
        self._mid += 1
        cid = self._mid
        self._send_text(json.dumps({"id": cid, "method": method, "params": params or {}}))
        while True:
            op, payload = self._recv_frame()
            if op == 0x9:  # ping -> pong
                continue
            if op == 0x8:
                raise RuntimeError("WebSocket closed by Chrome")
            if op != 0x1:
                continue
            msg = json.loads(payload.decode("utf-8"))
            if msg.get("id") == cid:
                if "error" in msg:
                    raise RuntimeError(f"CDP {method} error: {msg['error']}")
                return msg.get("result") or {}

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


def peak_rss_mb(root_pid: int) -> float:
    """Sum RSS (MB) of Chrome root process and its child processes."""
    try:
        out = subprocess.check_output(["ps", "-eo", "pid,ppid,rss"], text=True)
    except Exception:
        return 0.0
    procs = []
    for ln in out.splitlines()[1:]:
        parts = ln.split()
        if len(parts) == 3:
            try:
                procs.append((int(parts[0]), int(parts[1]), int(parts[2])))
            except ValueError:
                pass
    pids = {root_pid}
    changed = True
    while changed:
        changed = False
        for pid, ppid, _ in procs:
            if ppid in pids and pid not in pids:
                pids.add(pid)
                changed = True
    kb = sum(rss for pid, _, rss in procs if pid in pids)
    return round(kb / 1024.0, 1)


def run_pass(width: int, height: int, out_mp4: Path, upscale_to: tuple = None) -> dict:
    if not CHROME.is_file():
        sys.exit(f"❌ Chrome not found at {CHROME}")
    if not Path(FFMPEG).is_file():
        sys.exit(f"❌ ffmpeg not found at {FFMPEG}")

    scene_url = (HERE / "bench_scene.html").as_uri()
    user_dir = Path(tempfile.mkdtemp(prefix="explainer3d_chrome_"))
    port = 0
    # Find a free loopback port
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]

    chrome_cmd = [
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
    proc = subprocess.Popen(chrome_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    cdp = None
    ff_proc = None
    try:
        # Wait for DevTools target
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
            raise RuntimeError("Chrome DevTools target did not come up")

        cdp = SimpleCDP(ws_url)
        cdp.call("Page.enable")
        cdp.call("Emulation.setDeviceMetricsOverride", {
            "width": width, "height": height, "deviceScaleFactor": 1, "mobile": False,
        })
        # Wait for window.renderFrame to exist
        for _ in range(50):
            r = cdp.call("Runtime.evaluate", {"expression": "typeof window.renderFrame", "returnByValue": True})
            if (r.get("result") or {}).get("value") == "function":
                break
            time.sleep(0.1)

        info_res = cdp.call("Runtime.evaluate", {"expression": "window.getWebGLInfo()", "returnByValue": True})
        webgl_info = (info_res.get("result") or {}).get("value") or {}

        # Warm up 1 frame
        cdp.call("Runtime.evaluate", {"expression": "window.renderFrame(0)", "returnByValue": True})

        out_mp4.parent.mkdir(parents=True, exist_ok=True)
        vf = f"scale={upscale_to[0]}:{upscale_to[1]}:flags=lanczos" if upscale_to else "null"
        ff_cmd = [
            FFMPEG, "-y", "-hide_banner", "-loglevel", "error",
            "-f", "image2pipe", "-vcodec", "png", "-r", str(FPS), "-i", "-",
            "-vf", vf,
            "-c:v", "libx264", "-preset", "medium", "-crf", "18", "-pix_fmt", "yuv420p",
            "-movflags", "+faststart",
            str(out_mp4),
        ]
        ff_proc = subprocess.Popen(ff_cmd, stdin=subprocess.PIPE)

        frame_times = []
        max_rss = 0.0
        t0 = time.perf_counter()
        for i in range(FRAMES):
            tf = time.perf_counter()
            cdp.call("Runtime.evaluate", {"expression": f"window.renderFrame({i})", "returnByValue": True})
            shot = cdp.call("Page.captureScreenshot", {"format": "png", "fromSurface": True})
            png_bytes = base64.b64decode(shot["data"])
            ff_proc.stdin.write(png_bytes)
            frame_times.append(time.perf_counter() - tf)
            if i % 30 == 0 or i == FRAMES - 1:
                max_rss = max(max_rss, peak_rss_mb(proc.pid))

        ff_proc.stdin.close()
        ff_rc = ff_proc.wait(timeout=60)
        if ff_rc != 0:
            raise RuntimeError(f"ffmpeg exited {ff_rc}")
        wall_s = time.perf_counter() - t0
        spf = wall_s / FRAMES
        first30 = sum(frame_times[:30]) / 30.0
        last30 = sum(frame_times[-30:]) / 30.0
        rend_str = str(webgl_info.get("renderer") or "")
        is_software = any(k in rend_str.lower() for k in ("swiftshader", "llvmpipe", "software", "basic render"))

        return {
            "resolution": f"{width}x{height}",
            "upscaled_to": f"{upscale_to[0]}x{upscale_to[1]}" if upscale_to else None,
            "frames": FRAMES,
            "fps": FPS,
            "wall_seconds": round(wall_s, 2),
            "seconds_per_frame": round(spf, 4),
            "projected_30s_minutes": round((spf * 900) / 60.0, 2),
            "projected_45s_minutes": round((spf * 1350) / 60.0, 2),
            "first_30_frames_spf": round(first30, 4),
            "last_30_frames_spf": round(last30, 4),
            "thermal_ratio_last_vs_first": round(last30 / max(first30, 1e-6), 2),
            "peak_rss_mb": max_rss,
            "webgl_info": webgl_info,
            "software_rendering": is_software,
            "mp4": str(out_mp4),
            "mp4_bytes": out_mp4.stat().st_size if out_mp4.is_file() else 0,
        }
    finally:
        if ff_proc and ff_proc.poll() is None:
            try:
                ff_proc.stdin.close()
            except Exception:
                pass
            ff_proc.terminate()
        if cdp:
            cdp.close()
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        shutil.rmtree(user_dir, ignore_errors=True)


def main():
    scratch = Path(os.environ.get("EXPLAINER_BENCH_OUT", tempfile.gettempdir())) / "explainer_3d_bench"
    scratch.mkdir(parents=True, exist_ok=True)
    print(f"⏱️  Phase 0 benchmark: 150 frames (5s @ 30fps) at 1080x1920, then 720x1280...", flush=True)
    r1080 = run_pass(1080, 1920, scratch / "bench_1080p.mp4")
    print(f"   1080x1920: {r1080['wall_seconds']}s total | {r1080['seconds_per_frame']} s/frame | "
          f"30s={r1080['projected_30s_minutes']}m | 45s={r1080['projected_45s_minutes']}m | "
          f"GL={r1080['webgl_info'].get('renderer')} | peak={r1080['peak_rss_mb']} MB", flush=True)

    r720 = run_pass(720, 1280, scratch / "bench_720p_upscaled.mp4", upscale_to=(1080, 1920))
    print(f"   720x1280→1080: {r720['wall_seconds']}s total | {r720['seconds_per_frame']} s/frame | "
          f"30s={r720['projected_30s_minutes']}m | 45s={r720['projected_45s_minutes']}m | "
          f"peak={r720['peak_rss_mb']} MB", flush=True)

    spf = r1080["seconds_per_frame"]
    if r1080["software_rendering"] or spf > 3.0:
        verdict = "NO-GO for 3D (software rendering or > 3.0 s/frame)"
    elif spf > 1.0:
        verdict = "CAUTION (1.0 - 3.0 s/frame)"
    else:
        verdict = "GO (<= 1.0 s/frame on GPU)"

    doc = {
        "created": int(time.time()),
        "machine": "2017 MacBook Pro (MacBookPro14,1)",
        "verdict_per_table": verdict,
        "pass_1080p": r1080,
        "pass_720p_upscaled": r720,
    }
    out_json = HERE / "bench_result.json"
    out_json.write_text(json.dumps(doc, indent=2))
    print(f"\n📊 Verdict (per table): {verdict}\n✅ Wrote {out_json}", flush=True)


if __name__ == "__main__":
    main()
