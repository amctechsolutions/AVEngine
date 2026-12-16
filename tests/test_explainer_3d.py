"""Tests for EXPLAINER-3D-15 (parameter validation, A5 determinism, GPS spec QA checks)."""
import hashlib
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from explainer_3d import render as e3d  # noqa: E402
import qa_check as qc  # noqa: E402


class TestExplainer3D(unittest.TestCase):
    def test_validate_scene_config_parameters(self):
        cfg = e3d.validate_scene_config({
            "type": "earth_orbit",
            "sphere": {"mode": "earth", "radius": 1.1, "orbit": True},
            "grid": {"divisions": 48, "depth": 1.5},
            "callouts": [{"label": "GPS", "x": 700, "y": 700, "targetX": 540, "targetY": 960}],
            "title": {"pill": "TEST", "headline": "HEAD", "subhead": "SUB"},
        })
        self.assertEqual(cfg["sphere"]["mode"], "earth")

        with self.assertRaises(ValueError):
            e3d.validate_scene_config("not-a-dict")
        with self.assertRaises(ValueError):
            e3d.validate_scene_config({"sphere": {"mode": "invalid"}})
        with self.assertRaises(ValueError):
            e3d.validate_scene_config({"callouts": "not-a-list"})

    def test_a5_deterministic_frames(self):
        """Acceptance A5: same spec -> identical frames (virtual time, seeded randomness)."""
        scene = {
            "type": "determinism_check",
            "seed": 777,
            "canvas": {"style": "starfield", "seed": 777},
            "sphere": {"mode": "cutaway", "radius": 1.1, "chevrons": True, "yOffset": -0.35},
            "grid": {"divisions": 32, "depth": 1.4, "yOffset": -1.4},
            "title": {"pill": "DETERMINISTIC", "headline": "NET +38 µs", "subhead": "VIRTUAL CLOCK"},
        }
        run1 = e3d.render_sample_frames(scene, [0, 15, 30], width=360, height=640)
        run2 = e3d.render_sample_frames(scene, [0, 15, 30], width=360, height=640)
        h1 = [hashlib.sha256(b).hexdigest() for b in run1]
        h2 = [hashlib.sha256(b).hexdigest() for b in run2]
        self.assertEqual(h1, h2)
        self.assertEqual(len(set(h1)), 3)  # frames 0, 15, 30 actually animate

    def test_gps_spec_sanity_and_sources(self):
        spec_path = ROOT / "drafts" / "gps_relativity_explainer.json"
        if not spec_path.is_file():
            self.skipTest("gps_relativity_explainer.json draft not present")
        spec = json.loads(spec_path.read_text(encoding="utf-8"))
        self.assertTrue(spec["local_only"])
        self.assertTrue(spec["needs_fact_check"])
        self.assertFalse(any(s.get("ai") for s in spec["segments"]))
        st, det = qc.script_sanity_check(spec)
        self.assertEqual(st, "pass", det)
        cst, cdet = qc.claim_sources_check(spec, {"exempt_first": True, "exempt_last": True})
        self.assertEqual(cst, "pass", cdet)

    def test_callout_preserves_microseconds_unit(self):
        """Regression: run the real callout.js formatCalloutLabel (must preserve 'µs', never 'ΜS'/'MS')."""
        import subprocess
        callout_path = ROOT / "explainer_3d" / "primitives" / "callout.js"
        node_code = (
            'const fs = require("fs"); const vm = require("vm");'
            'const ctx = { window: {} };'
            f'vm.runInNewContext(fs.readFileSync({json.dumps(str(callout_path))}, "utf8"), ctx);'
            'console.log(ctx.window.ExplainerPrimitives.formatCalloutLabel("falls behind ~7 µs"));'
        )
        r = subprocess.run(["node", "-e", node_code], capture_output=True, text=True, check=True)
        self.assertEqual(r.stdout.strip(), "FALLS BEHIND ~7 µs")

    def test_callout_pointer_equals_satellite_anchor_unclamped(self):
        """Review fix (2): callout pointer must land on the exact satellite anchor (no clamping mismatch)."""
        import subprocess
        callout_path = ROOT / "explainer_3d" / "primitives" / "callout.js"
        node_code = (
            'const fs = require("fs"); const vm = require("vm");'
            'const mkEl = (tag) => ({ tag, attrs: {}, children: [], setAttribute(k, v) { this.attrs[k] = v; }, appendChild(c) { this.children.push(c); }, removeChild(c) { this.children = []; }, get firstChild() { return this.children[0] || null; } });'
            'const ctx = { window: {}, document: { createElementNS: (_, tag) => mkEl(tag) } };'
            f'vm.runInNewContext(fs.readFileSync({json.dumps(str(callout_path))}, "utf8"), ctx);'
            'const svg = mkEl("svg");'
            'const sat = { x: 932, y: 814 };'
            'ctx.window.ExplainerPrimitives.renderCallouts(svg, [{ label: "GPS SATELLITE", anchor: "satellite", x: 640, y: 600, delay: 0 }], 1.0, {}, { satellite: sat });'
            'const g = svg.children[0];'
            'const line = g.children.find(c => c.tag === "line");'
            'const dot = g.children.find(c => c.tag === "circle");'
            'console.log(JSON.stringify({ x1: Number(line.attrs.x1), y1: Number(line.attrs.y1), cx: Number(dot.attrs.cx), cy: Number(dot.attrs.cy) }));'
        )
        r = subprocess.run(["node", "-e", node_code], capture_output=True, text=True, check=True)
        got = json.loads(r.stdout.strip())
        self.assertEqual(got, {"x1": 932, "y1": 814, "cx": 932, "cy": 814})

    def test_gps_orbit_stays_inside_safe_box_full_length(self):
        """Review fix (1): run real sphere.js over full length of each GPS orbit scene; satellite must stay in x 194-886, y 422-1306."""
        import subprocess
        spec_path = ROOT / "drafts" / "gps_relativity_explainer.json"
        if not spec_path.is_file():
            self.skipTest("gps_relativity_explainer.json draft not present")
        sphere_path = ROOT / "explainer_3d" / "primitives" / "sphere.js"
        spec = json.loads(spec_path.read_text(encoding="utf-8"))
        # Frame counts per scene at 30fps (S1: 125, S2: 258, S3: 210, S5: 187, S6: 180)
        scene_frames = {1: 125, 2: 258, 3: 210, 5: 187, 6: 180}
        scenes_payload = []
        for idx, seg in enumerate(spec.get("segments") or [], 1):
            ex = seg.get("explainer") or {}
            if (ex.get("sphere") or {}).get("orbit"):
                scenes_payload.append({
                    "scene": idx,
                    "frames": scene_frames.get(idx, 180),
                    "cameraZ": ex.get("cameraZ"),
                    "sphere": ex["sphere"],
                })
        self.assertTrue(scenes_payload)
        node_code = f"""
const fs = require("fs");
const vm = require("vm");
const ctx = {{ window: {{}}, Float32Array, Uint16Array, Math }};
vm.runInNewContext(fs.readFileSync({json.dumps(str(sphere_path))}, "utf8"), ctx);
const noop = () => {{}};
const gl = new Proxy({{}}, {{
  get: (_, prop) => {{
    if (prop === "createBuffer") return () => ({{}});
    if (prop === "getUniformLocation" || prop === "getAttribLocation") return () => 0;
    return noop;
  }}
}});
function mat4Perspective(fovy, aspect, near, far) {{
  const f = 1.0 / Math.tan(fovy / 2), nf = 1 / (near - far);
  return new Float32Array([f / aspect, 0, 0, 0, 0, f, 0, 0, 0, 0, (far + near) * nf, -1, 0, 0, 2 * far * near * nf, 0]);
}}
function mat4Mul(a, b) {{
  const o = new Float32Array(16);
  for (let i = 0; i < 4; i++)
    for (let j = 0; j < 4; j++)
      o[j * 4 + i] = a[i] * b[j * 4] + a[4 + i] * b[j * 4 + 1] + a[8 + i] * b[j * 4 + 2] + a[12 + i] * b[j * 4 + 3];
  return o;
}}
function mat4Translate(x, y, z) {{ return new Float32Array([1,0,0,0, 0,1,0,0, 0,0,1,0, x,y,z,1]); }}
function mat4RotY(a) {{ const c = Math.cos(a), s = Math.sin(a); return new Float32Array([c,0,-s,0, 0,1,0,0, s,0,c,0, 0,0,0,1]); }}
function mat4RotX(a) {{ const c = Math.cos(a), s = Math.sin(a); return new Float32Array([1,0,0,0, 0,c,s,0, 0,-s,c,0, 0,0,0,1]); }}
const proj = mat4Perspective(42 * Math.PI / 180, 1080 / 1920, 0.1, 100.0);
const scenes = {json.dumps(scenes_payload)};
const summary = [];
for (const sc of scenes) {{
  const obj = ctx.window.ExplainerPrimitives.createSpherePrimitive(gl, 0, 0, sc.sphere);
  let bad = 0, minX = 9999, maxX = -9999, minY = 9999, maxY = -9999;
  for (let f = 0; f < sc.frames; f++) {{
    const t = f / 30.0;
    const camZ = (sc.cameraZ || -7.8) + Math.sin(t * 0.4) * 0.18;
    const view = mat4Translate(0, 0, camZ);
    const anchors = obj.draw(proj, view, mat4Mul, mat4Translate, mat4RotX, mat4RotY, t, sc.sphere.yOffset);
    const sat = anchors && anchors.satellite;
    if (!sat || sat.x < 194 || sat.x > 886 || sat.y < 422 || sat.y > 1306) bad++;
    if (sat) {{ minX = Math.min(minX, sat.x); maxX = Math.max(maxX, sat.x); minY = Math.min(minY, sat.y); maxY = Math.max(maxY, sat.y); }}
  }}
  summary.push({{ scene: sc.scene, frames: sc.frames, bad, minX, maxX, minY, maxY }});
}}
console.log(JSON.stringify(summary));
"""
        r = subprocess.run(["node", "-e", node_code], capture_output=True, text=True, check=True)
        rows = json.loads(r.stdout.strip())
        for row in rows:
            self.assertEqual(row["bad"], 0, f"Satellite left safe box in scene {row}")

    def test_satellite_visible_and_in_safe_box(self):
        """Real sphere.js + index.html maths: Earth must never hide the satellite, and it stays in the safe box."""
        import subprocess
        scenes = [  # sphere radius, yOffset, orbitRadius, frames (30 fps)
            {"radius": 1.15, "yOffset": -0.35, "frames": 125},
            {"radius": 1.05, "yOffset": -0.45, "frames": 258},
            {"radius": 0.95, "yOffset": -0.45, "orbitRadius": 1.62, "frames": 187},
        ]
        base = ROOT / "explainer_3d"
        node_code = """
const fs = require("fs"), vm = require("vm");
const [spherePath, htmlPath, scenesJson] = process.argv.slice(1);
const src = fs.readFileSync(spherePath, "utf8"), patched = src.replace("satAnchor = {", "satAnchor = { mv: mat4Mul(view, orbitModel), sx, sz,");
if (patched === src) throw new Error("satAnchor hook not found");
const gl = new Proxy({}, { get: (_, k) => (String(k) === String(k).toUpperCase() ? 1 : () => 0) });
const html = fs.readFileSync(htmlPath, "utf8");
const camZ0 = Number(html.match(/CFG\\.cameraZ \\|\\| (-[\\d.]+)/)[1]);
const M = vm.runInNewContext("(() => {" + html.slice(html.indexOf("function mat4Perspective"), html.indexOf("function compile")) +
  "return { mat4Perspective, mat4Mul, mat4Translate, mat4RotX, mat4RotY }; })()", { Math, Float32Array });
const ctx = { window: {}, Math, Float32Array, Uint16Array };
vm.runInNewContext(patched, ctx);
const proj = M.mat4Perspective(42 * Math.PI / 180, 1080 / 1920, 0.1, 100);
console.log(JSON.stringify(JSON.parse(scenesJson).map((s) => {
  const obj = ctx.window.ExplainerPrimitives.createSpherePrimitive(gl, 0, 0, { ...s, mode: "earth", orbit: true });
  let hidden = 0, outside = 0;
  for (let f = 0; f < s.frames; f++) {
    const t = f / 30, view = M.mat4Translate(0, 0, camZ0 + Math.sin(t * 0.4) * 0.18);
    const a = obj.draw(proj, view, M.mat4Mul, M.mat4Translate, M.mat4RotX, M.mat4RotY, t, s.yOffset).satellite;
    if (a.x < 194 || a.x > 886 || a.y < 422 || a.y > 1306) outside++;
    const q = [0, 1, 2].map((i) => a.mv[i] * a.sx + a.mv[8 + i] * a.sz + a.mv[12 + i]);
    const c = [0, s.yOffset, view[14]], L = Math.hypot(...q);
    const b = q.reduce((n, v, i) => n + (v / L) * c[i], 0);
    const D = b * b - (c[1] * c[1] + c[2] * c[2] - s.radius * s.radius);
    if (D > 0 && b - Math.sqrt(D) < L - 0.02) hidden++;
  }
  return { hidden, outside };
})));
"""
        r = subprocess.run(["node", "-e", node_code, str(base / "primitives" / "sphere.js"), str(base / "index.html"), json.dumps(scenes)],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout), [{"hidden": 0, "outside": 0}] * len(scenes))


if __name__ == "__main__":
    unittest.main()
