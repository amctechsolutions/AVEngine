#!/usr/bin/env python3
"""Motion-graphics templates: the channel's recognisable look (animated numbers, comparisons, callouts, pins, timelines).

    render(graphic, dur, out, background=None) -> Path
        Renders one scene clip: 1080x1920, 30 fps, yuv420p, muted, exactly round(dur*30) frames (same format as
        stock_footage.make_clip). With `background` (a video clip or a still image) the graphic is drawn on top of it:
        number/compare/timeline dim + blur it, label/map_pin only dim it lightly (the viewer must see what is pointed at).
        Without a background: a slowly moving brand gradient (map_pin/label fall back to it too, with a faint dot grid).

    python3 motion_graphics.py demo [outdir]   renders every template + contact sheet + stitched preview
    python3 motion_graphics.py render spec.json out.mp4 DUR [background]   (spec.json = one `graphic` dict)

Look, colours, fonts, safe zones and timings come from brand.json (next to this file). Frames are drawn with Pillow
(anti-aliased shapes via supersampled sprites) and composited over the background by ffmpeg; only the animated part is
drawn, the final frame is held (tpad) for the rest of the clip, except label/map_pin whose marker keeps pulsing.
Nothing important starts before ~0.25 s or lands in the last 0.30 s (join_clips crossfades there); animations are
compressed automatically for short clips.

The `graphic` field of a script segment
---------------------------------------
Every graphic is a dict with "type" plus the fields below. Unknown keys are rejected (catches typos). Text is drawn
as given, except short tags (number label/unit, compare title/bar labels, timeline title), which are upper-cased. Positions (x, y) are FRACTIONS 0..1 of the OUTPUT
1080x1920 frame, i.e. after the background has been cover-scaled and centre-cropped to 9:16 (so a landscape source's
own pixel coordinates do not map directly: pick the point on a 9:16 frame of the scene clip).

number    count-up to a value, ease-out, a pop at the end
    value     (required) int/float, e.g. 274 or 0.69 or 4.6e9
    unit      str, shown under the number in the accent colour ("moons")
    label     str, small tag above the number ("Saturn")
    note      str, small muted line at the bottom ("as of 2025")
    from      number to count from (default 0)
    decimals  int 0..4 (default: as many as `value` has, max 3)
    prefix / suffix   short str glued to the number ("~", "+", "%", "x")
    e.g. {"type": "number", "value": 274, "unit": "moons", "label": "Saturn"}

compare   two or three bars growing to their values
    items     (required) 2-3 of {"label": str, "value": number > 0, "color": optional "#RRGGBB"}
    title     str ("Density")      unit  str shown after the title and used for values ("g/cm³")
    note      str, small muted line under the title
    decimals  int 0..4 (default: inferred from the values)
    e.g. {"type": "compare", "title": "Density", "unit": "g/cm³",
          "items": [{"label": "Saturn", "value": 0.69}, {"label": "Water", "value": 1.0}]}

label     a callout box + connector line pointing at a point of the background
    text      (required) str (wraps to 2 lines)      sub  str, second line in the accent colour
    x, y      (required) target point, fractions of the frame
    e.g. {"type": "label", "text": "Acid crater lake", "sub": "pH around 0.5", "x": 0.42, "y": 0.70}

map_pin   a pin dropping onto (x, y) of the supplied background, with a place label
    name      (required) str ("Kawah Ijen")      sub  str ("Java, Indonesia")
    x, y      (required) pin tip, fractions of the frame (no map is downloaded: the background IS the map)
    e.g. {"type": "map_pin", "name": "Chaîne des Puys", "sub": "France", "x": 0.55, "y": 0.42}

timeline  2-5 dated points revealing left to right (labels alternate above/below the axis)
    points    (required) 2-5 of {"date": str|int, "text": str}
    title     str
    e.g. {"type": "timeline", "title": "Missions to Europa",
          "points": [{"date": 1979, "text": "Voyager flybys"}, {"date": 2024, "text": "Clipper launches"}]}

Safe zones (approximate, brand.json): all text and panels stay inside x 130..950, y 180..1110, i.e. clear of the Shorts
UI (right ~12 %, bottom ~22 %) and of the caption band (y ~1130..1400) where finishing.py burns the captions. Markers
(pin, target ring) sit wherever the point is; their labels are clamped into the zone. Invalid input raises
GraphicError (a ValueError) naming the field.
"""
from __future__ import annotations

import json, math, shutil, subprocess, sys, tempfile, time
from functools import lru_cache
from pathlib import Path
from typing import Optional

from PIL import Image, ImageDraw, ImageFilter, ImageFont

ROOT = Path(__file__).resolve().parent
BRAND = json.loads((ROOT / "brand.json").read_text(encoding="utf-8"))
W, H, FPS = BRAND["canvas"]["width"], BRAND["canvas"]["height"], BRAND["canvas"]["fps"]
FF = shutil.which("ffmpeg") or str(Path.home() / "bin" / "ffmpeg")
PAL = BRAND["palette"]
SZ = BRAND["safe_zone"]
TM = BRAND["timing"]
ZONE = (SZ["left"], SZ["top"], SZ["right"], SZ["content_bottom"])   # where text + panels may go
CX = (SZ["left"] + SZ["right"]) // 2                                 # 540: centred on the frame AND the zone
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"}
TYPES = ("number", "compare", "label", "map_pin", "timeline")


class GraphicError(ValueError):
    """Invalid `graphic` dict; the message names the field."""


# ---------------------------------------------------------------- validation

_FIELDS = {
    "number": {"type", "value", "unit", "label", "note", "from", "decimals", "prefix", "suffix"},
    "compare": {"type", "items", "title", "unit", "note", "decimals"},
    "label": {"type", "text", "sub", "x", "y"},
    "map_pin": {"type", "name", "sub", "x", "y"},
    "timeline": {"type", "points", "title"},
}


def _num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _need_str(g, k, required=False, maxlen=80):
    v = g.get(k)
    if v is None:
        if required:
            raise GraphicError(f"{g['type']}: '{k}' is required")
        return None
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        v = str(v)
    if not isinstance(v, str) or not v.strip():
        raise GraphicError(f"{g['type']}: '{k}' must be a non-empty string, got {v!r}")
    if len(v) > maxlen:
        raise GraphicError(f"{g['type']}: '{k}' is {len(v)} chars, max {maxlen}")
    return v.strip()


def _frac(g, k):
    v = g.get(k)
    if not _num(v) or not 0 <= v <= 1:
        raise GraphicError(f"{g['type']}: '{k}' must be a number between 0 and 1 (fraction of the 1080x1920 frame), got {v!r}")
    return float(v)


def _decimals(g, values):
    d = g.get("decimals")
    if d is not None:
        if not isinstance(d, int) or isinstance(d, bool) or not 0 <= d <= 4:
            raise GraphicError(f"{g['type']}: 'decimals' must be an int 0..4, got {d!r}")
        return d
    best = 0
    for v in values:
        if isinstance(v, float) and not v.is_integer():
            s = f"{v:.6f}".rstrip("0")
            best = max(best, min(len(s.split(".")[1]), 3))
    return best


def _color(v, where):
    if v is None:
        return None
    if not (isinstance(v, str) and len(v) == 7 and v[0] == "#" and all(c in "0123456789abcdefABCDEF" for c in v[1:])):
        raise GraphicError(f"{where}: 'color' must be '#RRGGBB', got {v!r}")
    return v


def validate(graphic: dict) -> dict:
    """Checks a `graphic` dict and returns a normalised copy. Raises GraphicError with a clear message."""
    if not isinstance(graphic, dict):
        raise GraphicError(f"graphic must be a dict, got {type(graphic).__name__}")
    t = graphic.get("type")
    if t not in TYPES:
        raise GraphicError(f"graphic 'type' must be one of {', '.join(TYPES)}; got {t!r}")
    extra = set(graphic) - _FIELDS[t]
    if extra:
        raise GraphicError(f"{t}: unknown field(s) {sorted(extra)}; allowed: {sorted(_FIELDS[t])}")
    g = {"type": t}
    if t == "number":
        v = graphic.get("value")
        if not _num(v):
            raise GraphicError(f"number: 'value' is required and must be a number, got {v!r}")
        f = graphic.get("from", 0)
        if not _num(f):
            raise GraphicError(f"number: 'from' must be a number, got {f!r}")
        g.update(value=v, start=f, decimals=_decimals({**graphic, "type": t}, [v]))
        for k, n in (("unit", 24), ("label", 28), ("note", 60), ("prefix", 3), ("suffix", 3)):
            g[k] = _need_str({**graphic, "type": t}, k, maxlen=n)
    elif t == "compare":
        items = graphic.get("items")
        if not isinstance(items, list) or not 2 <= len(items) <= 3:
            raise GraphicError(f"compare: 'items' must be a list of 2 or 3 bars, got {items!r}")
        out = []
        for i, it in enumerate(items):
            where = f"compare.items[{i}]"
            if not isinstance(it, dict):
                raise GraphicError(f"{where} must be a dict with 'label' and 'value'")
            bad = set(it) - {"label", "value", "color"}
            if bad:
                raise GraphicError(f"{where}: unknown field(s) {sorted(bad)}")
            if not _num(it.get("value")) or it["value"] <= 0:
                raise GraphicError(f"{where}: 'value' must be a number > 0, got {it.get('value')!r}")
            out.append({"label": _need_str({**it, "type": where}, "label", True, 22), "value": it["value"],
                        "color": _color(it.get("color"), where)})
        g.update(items=out, decimals=_decimals({**graphic, "type": t}, [i["value"] for i in out]))
        for k, n in (("title", 28), ("unit", 14), ("note", 48)):
            g[k] = _need_str({**graphic, "type": t}, k, maxlen=n)
    elif t == "label":
        g.update(text=_need_str(graphic, "text", True, 60), sub=_need_str(graphic, "sub", maxlen=40),
                 x=_frac(graphic, "x"), y=_frac(graphic, "y"))
    elif t == "map_pin":
        g.update(name=_need_str(graphic, "name", True, 32), sub=_need_str(graphic, "sub", maxlen=40),
                 x=_frac(graphic, "x"), y=_frac(graphic, "y"))
    else:
        pts = graphic.get("points")
        if not isinstance(pts, list) or not 2 <= len(pts) <= 5:
            raise GraphicError(f"timeline: 'points' must be a list of 2 to 5 points, got {pts!r}")
        out = []
        for i, p in enumerate(pts):
            where = f"timeline.points[{i}]"
            if not isinstance(p, dict):
                raise GraphicError(f"{where} must be a dict with 'date' and 'text'")
            bad = set(p) - {"date", "text"}
            if bad:
                raise GraphicError(f"{where}: unknown field(s) {sorted(bad)}")
            out.append({"date": _need_str({**p, "type": where}, "date", True, 12),
                        "text": _need_str({**p, "type": where}, "text", True, 40)})
        g.update(points=out, title=_need_str(graphic, "title", maxlen=32))
    return g


# ---------------------------------------------------------------- drawing primitives

def rgb(hexstr):
    h = hexstr.lstrip("#")
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


def rgba(name_or_hex, a=1.0):
    return rgb(PAL.get(name_or_hex, name_or_hex)) + (int(round(255 * a)),)


@lru_cache(maxsize=256)
def font(role, size):
    spec = BRAND["fonts"][role]
    for s in (spec, BRAND["fonts"]["fallback"]):
        try:
            return ImageFont.truetype(s["file"], int(size), index=s.get("index", 0))
        except OSError:
            continue
    return ImageFont.load_default()


def clamp(v, lo=0.0, hi=1.0):
    return lo if v < lo else hi if v > hi else v


def ease_out(p):        # cubic
    p = clamp(p)
    return 1 - (1 - p) ** 3


def ease_out_quint(p):
    p = clamp(p)
    return 1 - (1 - p) ** 5


def ease_in_out(p):
    p = clamp(p)
    return 4 * p ** 3 if p < 0.5 else 1 - (-2 * p + 2) ** 3 / 2


def ease_back(p, s=2.2):
    p = clamp(p)
    return 1 + (s + 1) * (p - 1) ** 3 + s * (p - 1) ** 2


def ease_bounce(p):
    p = clamp(p)
    n, d = 7.5625, 2.75
    if p < 1 / d:
        return n * p * p
    if p < 2 / d:
        p -= 1.5 / d
        return n * p * p + 0.75
    if p < 2.5 / d:
        p -= 2.25 / d
        return n * p * p + 0.9375
    p -= 2.625 / d
    return n * p * p + 0.984375


def prog(t, start, length):
    return clamp((t - start) / length) if length > 0 else float(t >= start)


def fade(sprite, a):
    if a >= 0.999:
        return sprite
    s = sprite.copy()
    s.putalpha(sprite.getchannel("A").point(lambda v: int(v * max(a, 0.0))))
    return s


@lru_cache(maxsize=1024)
def text_sprite(text, role, size, color, tracking=0.0):
    """Tight RGBA sprite of one text line; tracking = extra letter spacing in em."""
    f = font(role, size)
    asc, desc = f.getmetrics()
    if tracking:
        adv = [f.getlength(c) + tracking * size for c in text]
        w = int(math.ceil(sum(adv) - tracking * size)) + 8
    else:
        w = int(math.ceil(f.getlength(text))) + 8
    im = Image.new("RGBA", (max(w, 1), asc + desc + 8), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    if tracking:
        x = 4
        for c, a in zip(text, adv):
            d.text((x, 4), c, font=f, fill=rgba(color))
            x += a
    else:
        d.text((4, 4), text, font=f, fill=rgba(color))
    bb = im.getbbox() or (0, 0, 1, 1)
    # keep the full line height (so baselines align) but trim horizontal padding
    return im.crop((bb[0], 0, bb[2], im.height))


@lru_cache(maxsize=256)
def digit_sprite(s, role, size, color):
    """Number string with fixed-width digit cells, so a count-up never wobbles."""
    f = font(role, size)
    cell = max(f.getlength(str(d)) for d in range(10))
    adv = [cell if c.isdigit() else f.getlength(c) for c in s]
    asc, desc = f.getmetrics()
    im = Image.new("RGBA", (int(math.ceil(sum(adv))) + 8, asc + desc + 8), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    x = 4
    for c, a in zip(s, adv):
        cw = f.getlength(c)
        d.text((x + (a - cw) / 2, 4), c, font=f, fill=rgba(color))
        x += a
    bb = im.getbbox() or (0, 0, 1, 1)
    return im.crop((bb[0], 0, bb[2], im.height))


def ink_box(sprite):
    return sprite.getbbox() or (0, 0, sprite.width, sprite.height)


@lru_cache(maxsize=128)
def glow_digits(s, size, color, radius, role="display"):
    sprite = digit_sprite(s, role, size, color)
    pad = radius * 3
    big = Image.new("RGBA", (sprite.width + 2 * pad, sprite.height + 2 * pad), (0, 0, 0, 0))
    big.alpha_composite(sprite, (pad, pad))
    return big.filter(ImageFilter.GaussianBlur(radius)), pad


@lru_cache(maxsize=256)
def rrect(w, h, r, fill, border=None, ss=3):
    """Anti-aliased rounded rectangle sprite; fill/border are RGBA tuples."""
    w, h = max(int(w), 2), max(int(h), 2)
    r = min(r, w // 2, h // 2)
    im = Image.new("RGBA", (w * ss, h * ss), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    d.rounded_rectangle((0, 0, w * ss - 1, h * ss - 1), r * ss, fill=fill)
    if border:
        d.rounded_rectangle((0, 0, w * ss - 1, h * ss - 1), r * ss, outline=border[:4], width=border[4] * ss)
    return im.resize((w, h), Image.LANCZOS)


@lru_cache(maxsize=64)
def shadow(w, h, r, blur=28, alpha=0.55):
    pad = blur * 2
    im = Image.new("RGBA", (w + 2 * pad, h + 2 * pad), (0, 0, 0, 0))
    ImageDraw.Draw(im).rounded_rectangle((pad, pad + 10, pad + w, pad + h + 10), r, fill=(0, 0, 0, int(255 * alpha)))
    return im.filter(ImageFilter.GaussianBlur(blur)), pad


@lru_cache(maxsize=256)
def disc(radius, fill, ring=None, ss=4):
    """Filled circle (fill may be None) with optional ring=(r,g,b,a,width)."""
    rr = int(math.ceil(radius)) + 2
    n = rr * 2
    im = Image.new("RGBA", (n * ss, n * ss), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    c = rr * ss
    R = radius * ss
    if fill:
        d.ellipse((c - R, c - R, c + R, c + R), fill=fill)
    if ring:
        d.ellipse((c - R, c - R, c + R, c + R), outline=ring[:4], width=int(ring[4] * ss))
    return im.resize((n, n), Image.LANCZOS)


@lru_cache(maxsize=8)
def pin_sprite(size=1.3):
    """Map pin (teardrop), tip at the returned anchor."""
    ss = 4
    r = 44 * size
    hgt = r * 2.9
    w = int(r * 2 + 8)
    h = int(hgt + 8)
    im = Image.new("RGBA", (w * ss, h * ss), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    cx, cy = w * ss / 2, (r + 4) * ss
    R = r * ss
    tip = (cx, (hgt + 2) * ss)
    # tangent points of the tip lines on the circle
    dist = tip[1] - cy
    ang = math.acos(R / dist)
    p1 = (cx + R * math.sin(ang), cy + R * math.cos(ang))
    p2 = (cx - R * math.sin(ang), cy + R * math.cos(ang))
    col = rgba("primary")
    d.ellipse((cx - R, cy - R, cx + R, cy + R), fill=col)
    d.polygon([p1, tip, p2], fill=col)
    ri = R * 0.42
    d.ellipse((cx - ri, cy - ri, cx + ri, cy + ri), fill=rgba("background"))
    im = im.resize((w, h), Image.LANCZOS)
    return im, (w / 2, hgt + 2)


def line_sprite(x0, y0, x1, y1, width, color, ss=3):
    """Anti-aliased line with round caps; returns (sprite, left, top)."""
    pad = width + 2
    left, top = int(min(x0, x1) - pad), int(min(y0, y1) - pad)
    w, h = int(abs(x1 - x0) + 2 * pad) + 1, int(abs(y1 - y0) + 2 * pad) + 1
    im = Image.new("RGBA", (w * ss, h * ss), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    a = ((x0 - left) * ss, (y0 - top) * ss)
    b = ((x1 - left) * ss, (y1 - top) * ss)
    d.line([a, b], fill=color, width=int(width * ss))
    rr = width * ss / 2
    for p in (a, b):
        d.ellipse((p[0] - rr, p[1] - rr, p[0] + rr, p[1] + rr), fill=color)
    return im.resize((w, h), Image.LANCZOS), left, top


def wrap(text, role, size, max_w, max_lines=2, min_size=30):
    """Greedy word wrap; shrinks the font until it fits in max_lines. Returns (lines, size)."""
    while True:
        f = font(role, size)
        words, lines, cur = text.split(), [], ""
        for w_ in words:
            trial = (cur + " " + w_).strip()
            if f.getlength(trial) <= max_w or not cur:
                cur = trial
            else:
                lines.append(cur)
                cur = w_
        lines.append(cur)
        if (len(lines) <= max_lines and all(f.getlength(l) <= max_w for l in lines)) or size <= min_size:
            return lines, size
        size -= 2


def fit_size(text, role, size, max_w, min_size=28, tracking=0.0):
    while size > min_size and text_sprite(text, role, size, "text", tracking).width > max_w:
        size -= 2
    return size


class Canvas:
    """One transparent 1080x1920 frame; records where text/panels/markers land (for safe-zone checks)."""

    def __init__(self, record=None):
        self.im = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        self.boxes = record

    def put(self, sprite, x, y, name="", kind="text", alpha=1.0, anchor="lt", ink=True):
        """Composite `sprite` with its anchor point at (x, y). anchor: l/m/r + t/m/b."""
        if alpha <= 0.003 or sprite.width < 1:
            return
        ax = {"l": 0, "m": sprite.width / 2, "r": sprite.width}[anchor[0]]
        ay = {"t": 0, "m": sprite.height / 2, "b": sprite.height}[anchor[1]]
        x0, y0 = int(round(x - ax)), int(round(y - ay))
        if self.boxes is not None and name:
            bb = ink_box(sprite) if ink else (0, 0, sprite.width, sprite.height)
            self.boxes.append((name, kind, x0 + bb[0], y0 + bb[1], x0 + bb[2], y0 + bb[3]))
        s = fade(sprite, alpha)
        cx0, cy0 = max(x0, 0), max(y0, 0)
        cx1, cy1 = min(x0 + s.width, W), min(y0 + s.height, H)
        if cx1 <= cx0 or cy1 <= cy0:
            return
        if (cx0, cy0, cx1, cy1) != (x0, y0, x0 + s.width, y0 + s.height):
            s = s.crop((cx0 - x0, cy0 - y0, cx1 - x0, cy1 - y0))
        self.im.alpha_composite(s, (cx0, cy0))

    def panel(self, x0, y0, x1, y1, name, alpha=1.0, r=40, accent=None):
        w, h = int(x1 - x0), int(y1 - y0)
        sh, pad = shadow(w, h, r)
        self.put(sh, x0 - pad, y0 - pad, alpha=alpha)
        body = rrect(w, h, r, rgba("panel", PAL["panel_alpha"]),
                     rgba("panel_border", PAL["panel_border_alpha"]) + (2,))
        self.put(body, x0, y0, name, "panel", alpha, ink=False)
        if accent:
            self.put(rrect(10, h - 2 * r + 20, 5, rgba(accent)), x0 + 22, y0 + r - 10, alpha=alpha)


def scale_time(dur, nominal):
    """Animation speed factor: the nominal script (seconds) must end before the crossfade tail."""
    avail = max(dur - TM["tail_guard"], 0.3)
    return min(1.0, avail / nominal)


def fmt(v, decimals, prefix=None, suffix=None):
    s = f"{v:,.{decimals}f}"
    return (prefix or "") + s + (suffix or "")


# ---------------------------------------------------------------- templates
# Each template: nominal(g) -> seconds of animation at full pace; draw(cv, g, t) with t on the nominal timeline;
# ambient = keeps moving after the animation (so every frame is drawn).

RISE = 14                                   # panel slide-in distance (kept inside the zone)
PANEL_X = (SZ["left"], SZ["right"])         # card = the full safe width
MID_Y = (SZ["top"] + SZ["content_bottom"]) / 2


def put_ink(cv, sp, x, cy, name="", alpha=1.0, kind="text", ha="m"):
    """Place a sprite by its INK box: vertical centre at cy; ha = l/m/r aligns the ink's left/centre/right to x."""
    b = ink_box(sp)
    if ha == "m":
        x0 = x - (b[0] + b[2]) / 2
    elif ha == "l":
        x0 = x - b[0]
    else:
        x0 = x - b[2]
    cv.put(sp, x0, cy - (b[1] + b[3]) / 2, name, kind, alpha)


def ink_height(sp):
    b = ink_box(sp)
    return b[3] - b[1]


def card_box(content_top, content_bottom, pad=80):
    """Card around the content, clamped so it (plus the slide-in) stays inside the content zone."""
    top = max(content_top - pad, SZ["top"] + 6)
    bottom = min(content_bottom + pad, SZ["content_bottom"] - RISE - 4)
    return top, bottom


class Number:
    ambient = False

    @staticmethod
    def nominal(g):
        return TM["intro_delay"] + 0.15 + TM["count"] + TM["pop"] + 0.05

    @staticmethod
    def layout(g):
        final = fmt(g["value"], g["decimals"], g["prefix"], g["suffix"])
        size = 600
        while size > 60 and digit_sprite(final, "number", size, "text").width > 660:   # room for the 1.12 pop
            size -= 6
        return final, size

    @staticmethod
    def sprites(g):
        final, size = Number.layout(g)
        lab = g["label"].upper() if g["label"] else None
        unit = g["unit"].upper() if g["unit"] else None
        return {
            "final": final, "size": size,
            "num": digit_sprite(final, "number", size, "text"),
            "label": text_sprite(lab, "label", fit_size(lab, "label", 76, 700, tracking=0.16), "accent", 0.16) if lab else None,
            "unit": text_sprite(unit, "display", fit_size(unit, "display", 128, 720, tracking=0.05), "primary", 0.05) if unit else None,
            "note": text_sprite(g["note"], "body", fit_size(g["note"], "body", 56, 700), "muted") if g["note"] else None,
        }

    @staticmethod
    def draw(cv, g, t):
        d0, enter = TM["intro_delay"], TM["enter"]
        S = Number.sprites(g)
        # vertical stack measured on ink: label, accent bar, number, unit, note
        rows = []
        if S["label"]:
            rows += [("label", ink_height(S["label"]), 70)]
        rows += [("num", ink_height(S["num"]), 70 if S["unit"] or S["note"] else 0)]
        if S["unit"]:
            rows += [("unit", ink_height(S["unit"]), 54 if S["note"] else 0)]
        if S["note"]:
            rows += [("note", ink_height(S["note"]), 0)]
        total = sum(h + gap for _, h, gap in rows)
        y = MID_Y - total / 2
        centre = {}
        for name, h, gap in rows:
            centre[name] = y + h / 2
            y += h + gap
        top, bottom = card_box(MID_Y - total / 2, MID_Y + total / 2, 90)
        pe = ease_out(prog(t, d0, enter))
        dy = (1 - pe) * RISE
        cv.panel(PANEL_X[0], top + dy, PANEL_X[1], bottom + dy, "panel", pe, r=56)
        if S["label"]:
            pl = ease_out(prog(t, d0 + 0.1, enter))
            put_ink(cv, S["label"], CX, centre["label"] + dy, "label", pl)
            cv.put(rrect(72, 8, 4, rgba("accent")), CX, centre["label"] + ink_height(S["label"]) / 2 + 35 + dy,
                   alpha=pl, anchor="mm")
        # count-up, then pop (re-rasterised at the scaled size, centred on the final number's ink centre)
        c0 = d0 + 0.15
        pc = ease_out_quint(prog(t, c0, TM["count"]))
        v = g["value"] if pc >= 1 else g["start"] + (g["value"] - g["start"]) * pc
        s = fmt(v, g["decimals"], g["prefix"], g["suffix"])
        pop_t = prog(t, c0 + TM["count"], TM["pop"])
        scale = 1 + 0.12 * math.sin(math.pi * pop_t) * (1 - pop_t * 0.3) if 0 < pop_t < 1 else 1.0
        landed = pc >= 1
        col = "primary" if landed and pop_t > 0.15 else "text"
        sz = max(int(S["size"] * scale), 10)
        num = digit_sprite(s, "number", sz, col)
        ncy = centre["num"] + dy
        if landed and 0 < pop_t:
            gl, pad = glow_digits(s, sz, "primary", 30, "number")
            b = ink_box(num)
            cv.put(gl, CX - (b[0] + b[2]) / 2 - pad, ncy - (b[1] + b[3]) / 2 - pad, alpha=0.55 * (1 - pop_t * 0.4) * pe)
        put_ink(cv, num, CX, ncy, "number", min(1.0, pe * 1.4))
        if S["unit"]:
            pu = ease_out(prog(t, c0 + 0.25, enter))
            put_ink(cv, S["unit"], CX, centre["unit"] + dy + (1 - pu) * 24, "unit", pu)
        if S["note"]:
            pn = ease_out(prog(t, c0 + 0.45, enter))
            put_ink(cv, S["note"], CX, centre["note"] + dy, "note", pn)


class Compare:
    ambient = False
    BASE, MAXH = 950, 330

    @staticmethod
    def nominal(g):
        n = len(g["items"])
        return TM["intro_delay"] + 0.2 + (n - 1) * TM["stagger"] + 1.3 + 0.1

    @staticmethod
    def draw(cv, g, t):
        d0 = TM["intro_delay"]
        items, n = g["items"], len(g["items"])
        vmax = max(i["value"] for i in items)
        cols = [PAL["primary"], PAL["accent"], PAL["accent_2"]]
        span = 400 if n == 2 else 520
        bw = 250 if n == 2 else 170
        col_w = 380 if n == 2 else 240                       # label/value width per bar
        xs = [CX - span / 2 + span * k / (n - 1) for k in range(n)]
        B, M = Compare.BASE, Compare.MAXH
        pe = ease_out(prog(t, d0, TM["enter"]))
        dy = (1 - pe) * RISE
        # header
        head = []
        if g["title"]:
            tt = g["title"].upper()
            head.append(("title", text_sprite(tt, "display", fit_size(tt, "display", 92, 720, tracking=0.06), "text", 0.06), 34))
        if g["unit"]:
            head.append(("unit", text_sprite(g["unit"], "label", 56, "muted"), 30))
        if g["note"]:
            head.append(("note", text_sprite(g["note"], "body", fit_size(g["note"], "body", 52, 720), "accent"), 0))
        y = 270
        top, bottom = card_box(y if head else B - M - 120, B + 90, 70)
        cv.panel(PANEL_X[0], top + dy, PANEL_X[1], bottom + dy, "panel", pe, r=56)
        for k, (name, sp, gap) in enumerate(head):
            h = ink_height(sp)
            pk = ease_out(prog(t, d0 + 0.08 * k, TM["enter"]))
            put_ink(cv, sp, CX, y + h / 2 + dy, name, pk)
            y += h + gap
        # baseline
        bl = ease_in_out(prog(t, d0 + 0.05, 0.5))
        if bl > 0:
            L = (PANEL_X[1] - PANEL_X[0] - 120) * bl
            cv.put(rrect(int(max(L, 4)), 5, 2, rgba("text", 0.35)), CX, B + 2, anchor="mm")
        for k, it in enumerate(items):
            st = d0 + 0.2 + k * TM["stagger"]
            p = ease_out(prog(t, st, 1.1))
            col = it["color"] or cols[k]
            h = max(M * it["value"] / vmax, 30) * p
            if h >= 2:
                cv.put(bar_sprite(int(bw), int(round(h)), col, 28), xs[k], B, "bar%d" % k, "panel", anchor="mb", ink=False)
            if p > 0:
                s = fmt(it["value"] * p, g["decimals"])
                vs = 96
                while vs > 50 and digit_sprite(fmt(it["value"], g["decimals"]), "display", vs, "text").width > col_w:
                    vs -= 4
                sp = digit_sprite(s, "display", vs, "text")
                put_ink(cv, sp, xs[k], B - h - 26 - ink_height(sp) / 2, "value%d" % k, clamp(p * 3))
            pl = ease_out(prog(t, st + 0.1, TM["enter"]))
            lab = it["label"].upper()
            sp = text_sprite(lab, "label", fit_size(lab, "label", 62, col_w, tracking=0.06), col, 0.06)
            put_ink(cv, sp, xs[k], B + 52 + (1 - pl) * 12, "label%d" % k, pl)


@lru_cache(maxsize=1024)
def bar_sprite(w, h, color, r=22):
    """Rounded bar with a soft vertical gradient (lighter at the top) and a top highlight."""
    base = rgb(color)
    top = tuple(min(255, int(c + (255 - c) * 0.25)) for c in base)
    bot = tuple(int(c * 0.72) for c in base)
    grad = Image.new("RGBA", (1, 256))
    for i in range(256):
        a = i / 255
        grad.putpixel((0, i), tuple(int(top[j] * (1 - a) + bot[j] * a) for j in range(3)) + (255,))
    grad = grad.resize((w, h), Image.BILINEAR)
    mask = rrect(w, h, min(r, h // 2), (255, 255, 255, 255)).getchannel("A")
    out = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    out.paste(grad, (0, 0), mask)
    return out


def _wrap_sprites(text, role, size, color, max_w, max_lines=2):
    lines, sz = wrap(text, role, size, max_w, max_lines)
    return [text_sprite(l, role, sz, color) for l in lines]


def _callout_box(g_text, g_sub, max_w=740):
    """Sprites + box size for a callout (text lines + optional sub line)."""
    lines = _wrap_sprites(g_text, "display", 66, "text", max_w - 110, 2)
    sub = _wrap_sprites(g_sub, "label", 44, "primary", max_w - 110, 1) if g_sub else []
    inner_w = max(s.width for s in lines + sub)
    lh = [s.height - 8 for s in lines]
    sh = [s.height for s in sub]
    w = inner_w + 110
    h = sum(lh) + (sum(sh) + 4 if sub else 0) + 64
    return lines, sub, int(w), int(h)


def _place_box(tx, ty, w, h, gap):
    """Box away from the target, clamped inside the zone. Returns (x0, y0, above)."""
    zl, zt, zr, zb = ZONE
    mid = (zt + zb) / 2
    above = ty > mid if zt + h + gap <= ty else False
    if ty - gap - h < zt:
        above = False
    if ty + gap + h > zb:
        above = True
    y0 = ty - gap - h if above else ty + gap
    m = 30                                   # room for the slide-in motion
    y0 = clamp(y0, zt + m, zb - h - m)
    x0 = clamp(tx - w / 2, zl, zr - w)
    return x0, y0, above


def _pulse(cv, x, y, t, start, color, rmax=110, period=1.5, squash=1.0):
    if t < start:
        return
    for k in range(2):
        ph = ((t - start) / period + k * 0.5) % 1.0
        if t - start < k * period * 0.5:
            continue
        r = 24 + (rmax - 24) * ease_out(ph)
        a = (1 - ph) * 0.8
        ring = disc(r, None, rgba(color, 1.0) + (5 if squash == 1 else 7,))
        if squash != 1:   # a ring lying on the ground
            ring = ring.resize((ring.width, max(int(ring.height * squash), 1)), Image.LANCZOS)
        cv.put(ring, x, y, alpha=a, anchor="mm")


class Label:
    ambient = True

    @staticmethod
    def nominal(g):
        return TM["intro_delay"] + 0.3 + TM["line_draw"] + TM["enter"] + 0.2

    @staticmethod
    def draw(cv, g, t):
        d0 = TM["intro_delay"]
        tx, ty = g["x"] * W, g["y"] * H
        lines, sub, w, h = _callout_box(g["text"], g["sub"])
        x0, y0, above = _place_box(tx, ty, w, h, 190)
        # target: ring + dot, pulse
        pr = ease_back(prog(t, d0, 0.4))
        if pr > 0:
            cv.put(disc(30 * pr + 1, rgba("primary", 0.25), rgba("primary") + (6,)), tx, ty, "target", "marker", anchor="mm")
            cv.put(disc(10 * pr + 1, rgba("text")), tx, ty, anchor="mm")
        _pulse(cv, tx, ty, t, d0 + 0.3, "primary")
        # connector: from ring edge to the box edge
        ex = clamp(tx, x0 + 60, x0 + w - 60)
        ey = y0 + h if above else y0
        ang = math.atan2(ey - ty, ex - tx)
        sx, sy = tx + 36 * math.cos(ang), ty + 36 * math.sin(ang)
        pl = ease_in_out(prog(t, d0 + 0.3, TM["line_draw"]))
        if pl > 0.01:
            lx, ly = sx + (ex - sx) * pl, sy + (ey - sy) * pl
            sp, left, top = line_sprite(sx, sy, lx, ly, 6, rgba("primary"))
            cv.put(sp, left, top)
            cv.put(disc(9, rgba("primary")), lx, ly, anchor="mm")
        pb = ease_out(prog(t, d0 + 0.3 + TM["line_draw"] * 0.8, TM["enter"]))
        if pb > 0:
            dy = (1 - pb) * (24 if above else -24)
            cv.panel(x0, y0 + dy, x0 + w, y0 + h + dy, "box", pb, r=30, accent="primary")
            y = y0 + 30 + dy
            for k, s in enumerate(lines):
                pk = ease_out(prog(t, d0 + 0.45 + TM["line_draw"] * 0.8 + 0.08 * k, TM["enter"]))
                cv.put(s, x0 + 62 + (1 - pk) * 20, y, "text%d" % k, alpha=pk)
                y += s.height - 8
            for s in sub:
                pk = ease_out(prog(t, d0 + 0.6 + TM["line_draw"] * 0.8, TM["enter"]))
                cv.put(s, x0 + 62 + (1 - pk) * 20, y + 4, "sub", alpha=pk)


class MapPin:
    ambient = True

    @staticmethod
    def nominal(g):
        return TM["intro_delay"] + TM["pin_drop"] + 0.25 + TM["enter"] + 0.2

    @staticmethod
    def draw(cv, g, t):
        d0 = TM["intro_delay"]
        tx, ty = g["x"] * W, g["y"] * H
        pin, (ax, ay) = pin_sprite()
        pd = prog(t, d0, TM["pin_drop"])
        landed = pd >= 1
        # shadow on the ground grows as the pin lands
        if pd > 0:
            sh = disc(30, (0, 0, 0, 150))
            sh = sh.resize((int(sh.width * 1.6), max(int(sh.height * 0.5), 1)), Image.LANCZOS)
            cv.put(sh, tx, ty, alpha=ease_out(pd) * 0.9, anchor="mm")
        _pulse(cv, tx, ty, t, d0 + TM["pin_drop"], "primary", rmax=130, period=1.6, squash=0.42)
        if pd > 0:
            fall = (1 - ease_bounce(pd)) * 320
            # tiny squash on impact
            sq = 1.0
            if landed:
                q = prog(t, d0 + TM["pin_drop"], 0.18)
                sq = 1 - 0.08 * math.sin(math.pi * q)
            p = pin if sq >= 0.999 else pin.resize((int(pin.width / sq ** 0.5), max(int(pin.height * sq), 1)), Image.LANCZOS)
            cv.put(p, tx, ty - fall, "pin", "marker", alpha=clamp(pd * 4), anchor="mb")
        # label: above the pin when there is room, else below
        name = _wrap_sprites(g["name"], "display", 64, "text", 680, 1)
        sub = _wrap_sprites(g["sub"], "label", 42, "primary", 680, 1) if g["sub"] else []
        w = max(s.width for s in name + sub) + 90
        h = sum(s.height - 8 for s in name) + (sum(s.height for s in sub) + 2 if sub else 0) + 56
        x0, y0, above = _place_box(tx, ty - ay / 2 if ty - ay - 40 - h > ZONE[1] else ty, w, h, ay / 2 + 50)
        pb = ease_out(prog(t, d0 + TM["pin_drop"] + 0.1, TM["enter"]))
        if pb > 0:
            dy = (1 - pb) * (20 if above else -20)
            cv.panel(x0, y0 + dy, x0 + w, y0 + h + dy, "box", pb, r=28)
            y = y0 + 26 + dy
            for s in name:
                cv.put(s, x0 + w / 2, y, "name", alpha=pb, anchor="mt")
                y += s.height - 8
            for s in sub:
                pk = ease_out(prog(t, d0 + TM["pin_drop"] + 0.25, TM["enter"]))
                cv.put(s, x0 + w / 2, y + 2, "sub", alpha=pk, anchor="mt")


class Timeline:
    """2-3 points: horizontal, labels alternating above/below, revealed left to right.
    4-5 points: vertical (top to bottom), so the body text can stay >= 56 px on a 9:16 phone screen."""
    ambient = False
    BODY = 56

    @staticmethod
    def nominal(g):
        n = len(g["points"])
        return TM["intro_delay"] + 0.3 + 0.42 * (n - 1) + TM["enter"] + 0.2

    @staticmethod
    def _title(cv, g, t, dy, pe):
        if not g["title"]:
            return SZ["top"] + 70
        tt = g["title"].upper()
        sp = text_sprite(tt, "display", fit_size(tt, "display", 80, 720, tracking=0.06), "text", 0.06)
        h = ink_height(sp)
        put_ink(cv, sp, CX, 240 + h / 2 + dy, "title", pe)
        cv.put(rrect(72, 8, 4, rgba("accent")), CX, 240 + h + 32 + dy, alpha=pe, anchor="mm")
        return 240 + h + 66

    @staticmethod
    def draw(cv, g, t):
        d0 = TM["intro_delay"]
        pe = ease_out(prog(t, d0, TM["enter"]))
        dy = (1 - pe) * RISE
        top, bottom = card_box(240 if g["title"] else 300, 1040, 60)
        cv.panel(PANEL_X[0], top + dy, PANEL_X[1], bottom + dy, "panel", pe, r=56)
        y_after_title = Timeline._title(cv, g, t, dy, pe)
        if len(g["points"]) <= 3:
            Timeline._horizontal(cv, g, t, y_after_title)
        else:
            Timeline._vertical(cv, g, t, y_after_title)

    @staticmethod
    def _head(t, t_line, coords):
        """Progress head position along consecutive points (eased between them)."""
        n = len(coords)
        u = (t - t_line) / 0.42
        if u <= 0:
            return coords[0]
        k = int(clamp(u, 0, n - 1))
        if u >= n - 1:
            return coords[-1]
        return coords[k] + (coords[k + 1] - coords[k]) * ease_in_out(u - k)

    @staticmethod
    def _dot(cv, x, y, t, tk, k, track_alpha):
        pk = prog(t, tk, 0.35)
        if pk <= 0:
            cv.put(disc(15, rgba("background"), rgba("text", 0.5) + (5,)), x, y, alpha=track_alpha, anchor="mm")
            return False
        cv.put(disc(max(22 * ease_back(pk), 1), rgba("primary"), rgba("text") + (5,)), x, y, "dot%d" % k, "marker",
               anchor="mm")
        return True

    @staticmethod
    def _horizontal(cv, g, t, y_top):
        d0 = TM["intro_delay"]
        pts, n = g["points"], len(g["points"])
        xs = [300, 780] if n == 2 else [250, 540, 830]
        rows = {True: [k for k in range(n) if k % 2 == 0], False: [k for k in range(n) if k % 2 == 1]}
        A = 700
        x_start, x_end = SZ["left"] + 50, SZ["right"] - 50
        tr = ease_in_out(prog(t, d0, 0.4))
        if tr > 0:
            cv.put(rrect(int((x_end - x_start) * tr) + 4, 8, 4, rgba("text", 0.22)), x_start, A, anchor="lm")
        t_line = d0 + 0.3
        if t >= t_line:
            hx = Timeline._head(t, t_line, xs)
            cv.put(rrect(int(hx - x_start) + 8, 8, 4, rgba("primary")), x_start, A, anchor="lm")
        for k, p in enumerate(pts):
            tk = t_line + 0.42 * k
            if not Timeline._dot(cv, xs[k], A, t, tk, k, tr):
                continue
            up = k % 2 == 0
            slot = min(600, 800 / len(rows[up]) - 40)
            pl = ease_out(prog(t, tk + 0.05, TM["enter"]))
            stem = 40
            sy0 = A - 30 if up else A + 30
            sp, left, top = line_sprite(xs[k], sy0, xs[k], sy0 + (-stem if up else stem) * pl, 4, rgba("primary", 0.8))
            cv.put(sp, left, top)
            date = text_sprite(p["date"], "display", fit_size(p["date"], "display", 96, slot), "primary")
            ls, sz = wrap(p["text"], "label", Timeline.BODY, slot, 3, min_size=48)
            lines = [text_sprite(l, "label", sz, "text") for l in ls]
            w = max(s.width for s in [date] + lines)
            lx = clamp(xs[k], SZ["left"] + 40 + w / 2, SZ["right"] - 40 - w / 2)
            off = (1 - pl) * 20
            step = lines[0].height - 12
            if up:
                y = A - 30 - stem - 14 - off
                for s in reversed(lines):
                    cv.put(s, lx, y, "text%d" % k, alpha=pl, anchor="mb")
                    y -= step
                cv.put(date, lx, y + 4, "date%d" % k, alpha=pl, anchor="mb")
            else:
                y = A + 30 + stem + 8 + off
                cv.put(date, lx, y, "date%d" % k, alpha=pl, anchor="mt")
                y += date.height - 14
                for s in lines:
                    cv.put(s, lx, y, "text%d" % k, alpha=pl, anchor="mt")
                    y += step

    @staticmethod
    def _vertical(cv, g, t, y_top):
        """Rows top to bottom: dot on the axis, date (yellow) with the text under it."""
        d0 = TM["intro_delay"]
        pts, n = g["points"], len(g["points"])
        r0, r1 = y_top - 8, SZ["content_bottom"] - RISE - 26
        rh = (r1 - r0) / n
        AX = SZ["left"] + 64
        tx = AX + 46
        text_w = SZ["right"] - 40 - tx
        max_lines = 2 if rh >= 165 else 1
        blocks = []
        for p in pts:
            date = text_sprite(p["date"], "number", fit_size(p["date"], "number", 74, text_w), "primary")
            ls, sz = wrap(p["text"], "label", Timeline.BODY, text_w, max_lines, min_size=44)
            blocks.append((date, [text_sprite(l, "label", sz, "text") for l in ls], sz))
        ys = [r0 + rh * (k + 0.5) for k in range(n)]
        tops = []
        for k, (date, lines, sz) in enumerate(blocks):
            hd = ink_height(date)
            step = sz * 1.14
            total = hd + 12 + sz * 0.98 + step * (len(lines) - 1)
            tops.append(ys[k] - total / 2)
        dots = [tops[k] + ink_height(blocks[k][0]) / 2 for k in range(n)]
        tr = ease_in_out(prog(t, d0, 0.4))
        y_start, y_end = dots[0] - 30, dots[-1] + 30
        if tr > 0:
            cv.put(rrect(8, int((y_end - y_start) * tr) + 4, 4, rgba("text", 0.22)), AX, y_start, anchor="mt")
        t_line = d0 + 0.3
        if t >= t_line:
            hy = Timeline._head(t, t_line, dots)
            cv.put(rrect(8, int(hy - y_start) + 8, 4, rgba("primary")), AX, y_start, anchor="mt")
        for k, (date, lines, sz) in enumerate(blocks):
            tk = t_line + 0.42 * k
            if not Timeline._dot(cv, AX, dots[k], t, tk, k, tr):
                continue
            pl = ease_out(prog(t, tk + 0.05, TM["enter"]))
            off = (1 - pl) * 24
            put_ink(cv, date, tx + off, dots[k], "date%d" % k, pl, ha="l")
            y = tops[k] + ink_height(date) + 12
            for j, s in enumerate(lines):
                # place by line box (so baselines stay regular), measured from the cap height
                f = font("label", sz)
                cap_top = f.getbbox("H")[1] + 4          # sprite has 4 px top padding
                cv.put(s, tx + off + 0 - ink_box(s)[0], y + j * sz * 1.14 - cap_top, "text%d" % k if j == 0 else
                       "text%d_%d" % (k, j), "text", pl)


TEMPLATES = {"number": Number, "compare": Compare, "label": Label, "map_pin": MapPin, "timeline": Timeline}
POINTER_TYPES = {"label", "map_pin"}


# ---------------------------------------------------------------- frames + render

def timing(g, dur):
    """(speed factor, seconds of animation on the real clock)."""
    nom = TEMPLATES[g["type"]].nominal(g)
    s = scale_time(dur, nom)
    return s, nom * s


@lru_cache(maxsize=1)
def dot_grid(step=54):
    """Faint dot grid, the stand-in 'map' when label/map_pin get no background."""
    im = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    for y in range(step // 2, H, step):
        for x in range(step // 2, W, step):
            d.ellipse((x - 2, y - 2, x + 2, y + 2), fill=rgba("accent", 0.22))
    return im


def frame_at(graphic, t, dur=3.0, record=None, validated=False, grid=False):
    """Transparent overlay frame (PIL RGBA) at time t of a `dur`-second clip. record: list collecting
    (name, kind, x0, y0, x1, y1) of everything drawn (kind = text | panel | marker)."""
    g = graphic if validated else validate(graphic)
    s, _ = timing(g, dur)
    cv = Canvas(record)
    if grid and g["type"] in POINTER_TYPES:
        cv.im.alpha_composite(dot_grid())
    TEMPLATES[g["type"]].draw(cv, g, t / s)
    return cv.im


def layout(graphic, dur=3.0, times=None):
    """Boxes of everything drawn at the given times (default: 12 samples incl. the final frame)."""
    g = validate(graphic)
    n = max(round(dur * FPS), 1)
    times = times or [dur * k / 11 for k in range(11)] + [(n - 1) / FPS]
    rec = []
    for t in times:
        frame_at(g, t, dur, rec, validated=True)
    return rec


def _bg_input(background, dur, g):
    """ffmpeg input args + filter chain producing [bg] (1080x1920 rgb, 30 fps)."""
    B = BRAND["background"]
    pointer = g["type"] in POINTER_TYPES
    grain = f"noise=alls={B['grain']}:allf=t"
    if background is None:
        c0, c1, c2, c3 = PAL["background"], PAL["background_2"], PAL["background_glow"], PAL["background_3"]
        args = ["-f", "lavfi", "-i",
                f"gradients=s=270x480:r={FPS}:d={dur + 1:.3f}:n=4:c0=0x{c0[1:]}:c1=0x{c1[1:]}:c2=0x{c2[1:]}:c3=0x{c3[1:]}"
                f":x0=40:y0=0:x1=230:y1=480:speed=0.015:t=linear"]
        # slow rotation (gradients speed) + a slow drift (oversized frame, panning crop): subtle, never static
        chain = (f"[0:v]scale={W + 160}:{H + 280}:flags=bicubic,"
                 f"crop={W}:{H}:x='80+70*sin(t*0.7)':y='240-200*t/{dur + 1:.3f}',"
                 f"format=yuv420p,vignette=angle=PI/4.2,{grain},fps={FPS}[bg]")
        return args, chain
    background = Path(background)
    if not background.exists():
        raise FileNotFoundError(f"background not found: {background}")
    if background.suffix.lower() in IMAGE_EXT:
        args = ["-loop", "1", "-framerate", str(FPS), "-t", f"{dur + 1:.3f}", "-i", str(background)]
    else:
        args = ["-stream_loop", "-1", "-t", f"{dur + 1:.3f}", "-i", str(background)]
    k = 1 - (B["dim_pointer"] if pointer else B["dim"])
    cover = f"scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},setsar=1"
    blur = "" if pointer else f",gblur=sigma={B['blur_sigma']}"
    chain = (f"[0:v]{cover},fps={FPS},format=rgb24{blur},colorchannelmixer=rr={k:.3f}:gg={k:.3f}:bb={k:.3f},"
             f"format=yuv420p,vignette=angle=PI/4.5,{grain}[bg]")
    return args, chain


def render(graphic: dict, dur: float, out: Path, background: Optional[Path] = None) -> Path:
    """Render `graphic` to `out` (mp4): 1080x1920, 30 fps, yuv420p, muted, exactly round(dur*30) frames."""
    g = validate(graphic)
    if not _num(dur) or dur <= 0:
        raise GraphicError(f"dur must be a positive number of seconds, got {dur!r}")
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    n = max(round(dur * FPS), 1)
    _, anim = timing(g, dur)
    k = n if TEMPLATES[g["type"]].ambient else min(n, int(math.ceil(anim * FPS)) + 2)
    bg_args, bg_chain = _bg_input(background, n / FPS, g)
    hold = f",tpad=stop_mode=clone:stop={n - k + 2}" if k < n else ""
    fc = (f"{bg_chain};[1:v]format=rgba{hold}[ov];"
          f"[bg][ov]overlay=0:0:format=auto:shortest=0:eof_action=repeat,format=yuv420p[v]")
    cmd = [FF, "-v", "error", "-nostats", "-y", *bg_args,
           "-f", "rawvideo", "-pix_fmt", "rgba", "-s", f"{W}x{H}", "-r", str(FPS), "-i", "pipe:0",
           "-filter_complex", fc, "-map", "[v]", "-frames:v", str(n), "-r", str(FPS), "-an",
           "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p", "-movflags", "+faststart",
           str(out)]
    with tempfile.TemporaryFile() as err:
        p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=err, stdout=subprocess.DEVNULL)
        try:
            for i in range(k):
                p.stdin.write(frame_at(g, i / FPS, n / FPS, validated=True, grid=background is None).tobytes())
        except BrokenPipeError:
            pass
        finally:
            try:
                p.stdin.close()
            except BrokenPipeError:
                pass
        rc = p.wait()
        if rc != 0:
            err.seek(0)
            raise RuntimeError(f"ffmpeg failed ({rc}): {err.read().decode(errors='replace')[-1500:]}")
    return out


# ---------------------------------------------------------------- demo

DEMO = [
    ("number_saturn_moons", {"type": "number", "value": 274, "unit": "moons", "label": "Saturn",
                             "note": "confirmed moons, as of 2025"}, None),
    ("compare_saturn_density", {"type": "compare", "title": "Density", "unit": "g/cm³",
                                "note": "Saturn is less dense than water",
                                "items": [{"label": "Saturn", "value": 0.69}, {"label": "Water", "value": 1.0}]}, None),
    ("timeline_europa", {"type": "timeline", "title": "Missions to Europa",
                         "points": [{"date": 1979, "text": "Voyager flybys"},
                                    {"date": 1995, "text": "Galileo reaches Jupiter"},
                                    {"date": 2022, "text": "Juno flies past Europa"},
                                    {"date": 2024, "text": "Europa Clipper launches"},
                                    {"date": 2030, "text": "Clipper arrives"}]}, None),
    ("label_ijen_lake", {"type": "label", "text": "Acid crater lake", "sub": "pH around 0.5", "x": 0.55, "y": 0.80},
     "ijen"),
    ("map_pin_chaine_des_puys", {"type": "map_pin", "name": "Chaîne des Puys", "sub": "France · about 80 volcanoes",
                                 "x": 0.66, "y": 0.42}, "puys"),
]


def _demo_backgrounds(work):
    """Stills of the Ijen crater and of the French volcano chain, from the local stock cache if present."""
    cache = Path.home() / "faceless_content" / "stock_cache"
    out = {}
    ijen, puys = cache / "pixabay_37079.mp4", cache / "pixabay_50782.mp4"
    if ijen.exists():   # a still: markers do not track moving footage
        still = work / "ijen_still.jpg"
        subprocess.run([FF, "-v", "error", "-y", "-ss", "4", "-i", str(ijen), "-frames:v", "1", str(still)], check=True)
        out["ijen"] = still
    if puys.exists():
        still = work / "puys_still.jpg"
        subprocess.run([FF, "-v", "error", "-y", "-ss", "4", "-i", str(puys), "-frames:v", "1", str(still)], check=True)
        out["puys"] = still
    return out


def demo(outdir=None, dur=3.0):
    outdir = Path(outdir or Path.home() / "faceless_content" / "quality_lab" / "graphics")
    outdir.mkdir(parents=True, exist_ok=True)
    work = outdir / "_src"
    work.mkdir(exist_ok=True)
    bgs = _demo_backgrounds(work)
    clips, times = [], {}
    for name, g, bgkey in DEMO:
        t0 = time.perf_counter()
        p = render(g, dur, outdir / f"{name}.mp4", bgs.get(bgkey))
        times[name] = time.perf_counter() - t0
        clips.append(p)
        print(f"{name:28s} {times[name]:5.1f}s  -> {p}")
    # contact sheet: 4 frames per template (rows), from the real encoded clips
    ts = [0.45, 0.9, 1.5, dur - 0.05]
    rows = []
    for p in clips:
        sel = "+".join(f"eq(n\\,{int(t * FPS)})" for t in ts)
        rows.append(f"[{len(rows)}:v]select='{sel}',scale=270:480,tile=4x1:padding=6:color=0x05070d[r{len(rows)}]")
    fc = ";".join(rows) + ";" + "".join(f"[r{i}]" for i in range(len(clips))) + f"vstack={len(clips)}[s]"
    sheet = outdir / "contact_sheet.png"
    subprocess.run([FF, "-v", "error", "-y", *sum((["-i", str(c)] for c in clips), []), "-filter_complex", fc,
                    "-map", "[s]", "-frames:v", "1", "-update", "1", str(sheet)], check=True)
    # stitched preview (hard cuts; the real renderer crossfades)
    lst = work / "concat.txt"
    lst.write_text("".join(f"file '{c}'\n" for c in clips))
    prev = outdir / "preview_all.mp4"
    subprocess.run([FF, "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", str(lst), "-c", "copy", str(prev)],
                   check=True)
    (outdir / "render_times.json").write_text(json.dumps({k: round(v, 2) for k, v in times.items()}, indent=2))
    print("contact sheet ->", sheet)
    print("preview       ->", prev)
    return clips, sheet, prev, times


def _main(argv):
    if len(argv) >= 2 and argv[1] == "demo":
        demo(argv[2] if len(argv) > 2 else None)
    elif len(argv) >= 5 and argv[1] == "render":
        g = json.loads(Path(argv[2]).read_text(encoding="utf-8"))
        print(render(g, float(argv[4]), Path(argv[3]), Path(argv[5]) if len(argv) > 5 else None))
    else:
        print(__doc__.split("The `graphic` field")[0])
        print("usage: motion_graphics.py demo [outdir] | render graphic.json out.mp4 DUR [background]")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(_main(sys.argv))
