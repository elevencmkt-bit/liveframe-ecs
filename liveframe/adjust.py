"""Quick fix: per-photo adjustments (Auto, sliders) and the photographer's adjustment presets.

Order of the treatment (treat.py): adjustment → Look (LUT) → resize → signature.

An adjustment is a small dict of slider values; all zero = the photo as the camera made it.
V2.3 groups them like a simplified Lightroom Develop panel:

    Light   exposure -2.0 … +2.0 (EV) · contrast · highlights · shadows · whites · blacks   (-100 … +100)
    Color   temperature (+ = warmer) · tint (+ = magenta) · vibrance · saturation           (-100 … +100)

Presets ("Dark booth", "Bright aisle"…) live in adjust_presets.json in the LiveFrame home, so they
work for every event. A preset is applied to the open photo only (V2.2.1): every new photo comes in
as shot, with no adjustment, and nothing carries over to the next one. Presets saved before V2.3
simply have the new sliders at 0.
"""
from __future__ import annotations

import json
import math
import os
import re
import threading
import time
from pathlib import Path

from PIL import Image, ImageChops, ImageEnhance, ImageFilter, ImageOps, ImageStat

# name: (min, max, step) of the stored value. V2.2.3: the screen moves each slider from -100 to +100 in steps
# of 1 on a curve that is gentle near 0 (see SLIDER_CURVE in web/index.html); the value it stores is finer
# than this step, so presets saved before keep exactly the strength they had.
SLIDERS = {
    "exposure": (-2.0, 2.0, 0.05),
    "contrast": (-100, 100, 1),
    "highlights": (-100, 100, 1),
    "shadows": (-100, 100, 1),
    "whites": (-100, 100, 1),       # V2.3
    "blacks": (-100, 100, 1),       # V2.3
    "temperature": (-100, 100, 1),
    "tint": (-100, 100, 1),         # V2.3
    "vibrance": (-100, 100, 1),     # V2.3
    "saturation": (-100, 100, 1),
    "clarity": (-100, 100, 1),      # V2.5: local contrast (midtones), like Lightroom's Clarity
    "sharpness": (0, 100, 1),       # V2.5: applied at the photo's final size (treat.render), after the Look
}
GROUPS = {"light": ["exposure", "contrast", "highlights", "shadows", "whites", "blacks"],
          "color": ["temperature", "tint", "vibrance", "saturation"],
          "detail": ["clarity", "sharpness"]}
TONE = ("exposure", "contrast", "highlights", "shadows", "whites", "blacks", "temperature", "tint")
MAX_PRESETS = 9  # shortcuts 1–9
GAMMA = 2.2
TEMP_STOPS = 0.35  # temperature ±100 = ±0.35 stop on red and the opposite on blue
TINT_STOPS = 0.25  # tint ±100 = ±0.25 stop less / more green (+ = magenta)


class AdjustError(ValueError):
    pass


def clean(values: dict | None) -> dict:
    """Slider values from the screen or a file → a complete, clamped adjustment."""
    out = {}
    values = values or {}
    for k, (lo, hi, step) in SLIDERS.items():
        try:
            v = float(values.get(k) or 0)
        except (TypeError, ValueError):
            v = 0.0
        if not math.isfinite(v):
            v = 0.0
        v = min(hi, max(lo, v))
        # V2.2.3: finer values (the screen's slider curve gives small steps near 0); whole numbers stay ints
        v = round(v, 3) if isinstance(step, float) else round(v, 2)
        out[k] = int(v) if v == int(v) else v
    return out


def is_neutral(adj: dict | None) -> bool:
    return not adj or all(not v for v in clean(adj).values())


def _curve(adj: dict, gain: float) -> list[int]:
    ev, c = adj["exposure"], adj["contrast"] / 100
    hi, sh = adj["highlights"] / 100, adj["shadows"] / 100
    wh, bl = adj.get("whites", 0) / 100, adj.get("blacks", 0) / 100
    k = 2 ** ev * gain
    out = []
    for i in range(256):
        x = i / 255
        x = min(1.0, (x ** GAMMA) * k) ** (1 / GAMMA)                  # exposure + white balance (linear light)
        x += sh * 0.35 * (27 / 4) * x * (1 - x) ** 2                   # shadows: strongest around 1/3
        x += hi * 0.35 * (27 / 4) * x * x * (1 - x)                    # highlights: strongest around 2/3
        x += wh * (0.25 if wh > 0 else 0.12) * x ** 3                  # whites: moves the top end (V2.3)
        x += bl * 0.10 * (1 - x) ** 3                                  # blacks: moves the bottom end (V2.3)
        x = min(1.0, max(0.0, x))
        x -= c * 0.15 * math.sin(2 * math.pi * x)                      # contrast: gentle S-curve, stays monotonic
        out.append(int(round(min(1.0, max(0.0, x)) * 255)))
    return out


def apply(img: Image.Image, adj: dict | None) -> Image.Image:
    """Applies the adjustment to an RGB photo (before the Look)."""
    if is_neutral(adj):
        return img
    a = clean(adj)
    if img.mode != "RGB":
        img = img.convert("RGB")
    t = a["temperature"] / 100 * TEMP_STOPS
    g = 2 ** (-a["tint"] / 100 * TINT_STOPS)
    if any(a[k] for k in TONE):
        img = img.point(_curve(a, 2 ** t) + _curve(a, g) + _curve(a, 2 ** -t))
    if a["vibrance"]:
        img = _vibrance(img, a["vibrance"] / 100)
    if a["saturation"]:
        img = ImageEnhance.Color(img).enhance(1 + a["saturation"] / 100)
    if a["clarity"]:
        img = _clarity(img, a["clarity"] / 100)
    return img


def _clarity(img: Image.Image, c: float) -> Image.Image:
    """Local contrast with a wide radius (relative to the photo, so the preview and the export match).
    + adds punch to textures and edges in the midtones; − softens (skin, haze)."""
    radius = max(2.0, max(img.size) * 0.012)
    if c > 0:
        return img.filter(ImageFilter.UnsharpMask(radius=radius, percent=int(round(c * 60)), threshold=2))
    return Image.blend(img, img.filter(ImageFilter.GaussianBlur(radius * 0.6)), min(1.0, -c * 0.6))


def sharpen(img: Image.Image, adj: dict | None, edge_ratio: float = 1.0) -> Image.Image:
    """Sharpness (0–100) at the output size. edge_ratio = output long edge / 2048 keeps the small preview
    and the gallery photo looking the same."""
    s = clean(adj).get("sharpness", 0) if adj else 0
    if not s:
        return img
    radius = max(0.6, 1.0 * edge_ratio)
    return img.filter(ImageFilter.UnsharpMask(radius=radius, percent=int(round(s * 1.6)), threshold=3))


def _vibrance(img: Image.Image, v: float) -> Image.Image:
    """Saturation that spares colors already strong (skin, brand colors): weighted by how muted each pixel is."""
    sat = img.convert("HSV").getchannel("S")
    mask = ImageChops.invert(sat)                                  # muted pixels get the most
    stronger = ImageEnhance.Color(img).enhance(1 + v * (0.8 if v > 0 else 1.0))
    return Image.composite(stronger, img, mask)


def _pct(hist: list[int], p: float) -> float:
    total = sum(hist) or 1
    acc, goal = 0, p * total
    for i, n in enumerate(hist):
        acc += n
        if acc >= goal:
            return i / 255
    return 1.0


def _luma_hist(img: Image.Image) -> list[int]:
    return img.convert("L").histogram()


def _log_key(hist: list[int]) -> float:
    """How bright the photo looks, like a light meter: the log-average of the light (linear), back in 0–1.

    A bright window or lamp barely moves it, so a dark room with one light still reads as dark."""
    total = sum(hist) or 1
    acc = sum(n * math.log(((i + 0.5) / 256) ** GAMMA + 0.001) for i, n in enumerate(hist) if n)
    return max(0.0, math.exp(acc / total) - 0.001) ** (1 / GAMMA)


PLANCK_GREEN = 0.11   # warm / cool light (a lamp, the sky) carries this much green per stop of red ↔ blue
AUTO_TEMP_MAX = 18    # Auto moves Temperature / Tint only a little (stored values; the slider shows ≤ ±42 / ±28)
AUTO_TINT_MAX = 8


def _white_balance(small: Image.Image) -> tuple[int, int]:
    """Temperature / Tint that bring the photo's neutral grays (walls, shirts, floor) closer to gray.

    V2.3.1: only pixels that are really near gray count (never skin, wood, brand colors), clipped ones don't,
    and if the photo has almost none, the whole photo is read at half strength. The cast is measured in
    linear light; Temperature takes part of the warm/cool cast (the room keeps a bit of its mood) and Tint
    only the green/magenta that is left after the warm/cool light's own green, so a warm room never turns
    pink. Each photo gets its own values, small ones."""
    s_chan = small.convert("HSV").getchannel("S")
    # near gray = saturation under 18 %, or the least saturated 30 % of the photo when a strong cast tints
    # every white (still under 30 %, so skin, wood and brand colors never count)
    limit = min(77, max(46, int(_pct(s_chan.histogram(), 0.30) * 255) + 1))
    gray = s_chan.point(lambda v: 255 if v < limit else 0)
    lum = small.convert("L").point(lambda v: 255 if 25 < v < 235 else 0)         # no deep shadows, no clipped
    mask = ImageChops.multiply(gray, lum)
    strength = 1.0
    if sum(mask.histogram()[128:]) < 0.04 * small.width * small.height:
        # almost nothing gray (a blue-lit stage, a photo tinted all over): the whole photo, at half strength
        # (only when the mid tones are most of the frame: in a blown-out photo they are just the colored bits)
        mask, strength = lum, 0.5
        if sum(mask.histogram()[128:]) < 0.5 * small.width * small.height:
            return 0, 0
    linear = small.point([((i + 0.5) / 256) ** GAMMA * 255 for i in range(256)] * 3)
    r, g, b = (max(v, 1e-3) for v in ImageStat.Stat(linear, mask).mean)
    rb = math.log2(r / b)                                     # + = warm (red over blue)
    gm = math.log2(g / math.sqrt(r * b)) - PLANCK_GREEN * rb  # + = greenish, beyond the light's own green
    rb = math.copysign(max(0.0, abs(rb) - 0.15), rb)          # beige walls / a touch of warmth stay as they are
    gm = math.copysign(max(0.0, abs(gm) - 0.04), gm)
    temp = -0.3 * strength * 100 * (rb / 2) / TEMP_STOPS      # warm → a bit cooler, cool → a bit warmer
    tint = 0.5 * strength * 100 * gm / TINT_STOPS             # greenish → magenta, magenta → green
    # soft limit (never a fixed value): a stronger cast still gets a slightly bigger move than a mild one
    temp = int(round(AUTO_TEMP_MAX * math.tanh(temp / AUTO_TEMP_MAX)))
    tint = int(round(AUTO_TINT_MAX * math.tanh(tint / AUTO_TINT_MAX)))
    return (0 if abs(temp) < 3 else temp), (0 if abs(tint) < 3 else tint)


def auto(img: Image.Image, look=None) -> dict:
    """One click, like Lightroom's Auto (V2.3.1): reads the photo's own histogram and grays.

    - Exposure: measured like a light meter (log-average), so a dark photo is lifted toward a healthy middle
      even with a lamp or window in it; a well-exposed photo keeps its light (0); a bright one is brought down
      only when it is really over (most of it near white), and only a little.
    - Highlights recover clipped areas, Shadows open the dark ones a little, Whites / Blacks set the ends of
      the histogram, Contrast only when the photo is flat. All small.
    - White balance: small Temperature / Tint moves from the photo's near-gray areas (see _white_balance).
    - Safety net: the result is measured, and if the photo came out darker than it was (and it wasn't
      overexposed), whatever darkened it is taken back. The sliders show what changed, to fine-tune.
    - V2.5, look: the event's Look (a function photo → photo with the LUT). Auto measures what the client will
      see, Look included: a LUT that already brightens / adds contrast (S-Log → Rec.709) no longer gets
      Auto's lift on top of it (that was the blown-out Auto at the Ferrari event). And it protects the
      highlights: if the result (with the Look) clips more than the photo did, Whites go back to 0, the
      exposure lift comes down and Highlights recover, until it doesn't.
    """
    small = ImageOps.exif_transpose(img).convert("RGB")
    small.thumbnail((320, 320))
    final = (lambda a: look(apply(small, a))) if look else (lambda a: apply(small, a))
    view = look(small) if look else small                     # what the client sees with no adjustment
    lum = _luma_hist(view)
    total = sum(lum) or 1
    median, mean = _pct(lum, 0.5), sum(i * n for i, n in enumerate(lum)) / total / 255
    clipped0 = sum(lum[250:]) / total
    key = 0.5 * median + 0.5 * mean   # for the safety net and "really over"
    meter = _log_key(lum)             # for the exposure: what a light meter reads (sRGB 0–1, ~0.46 = middle)

    # exposure ---------------------------------------------------------------------------------------
    ev = 0.0
    overexposed = key > 0.70 and clipped0 > 0.08
    if meter < 0.40:                                 # dark: lift toward a healthy middle
        ev = 0.9 * GAMMA * math.log2(0.46 / max(meter, 0.02))
        # don't push what is already bright into white: the 99th percentile may reach ~0.97, plus a bit
        # (Highlights recovers it below); a lamp in the frame never stops a dark photo from being lifted
        p99 = max(_pct(lum, 0.99), 0.05)
        room = GAMMA * math.log2(0.97 / p99) if p99 < 0.97 else 0.0
        ev = min(ev, max(room, 0.4) + 0.6)
    elif overexposed:                                # really over: most of it near white, lots clipped
        ev = -min(0.6, 0.6 * GAMMA * math.log2(key / 0.62))
    ev = max(-0.6, min(2.0, ev))
    if abs(ev) < 0.15:
        ev = 0.0

    temp, tint = _white_balance(small)

    # tones after the exposure -----------------------------------------------------------------------
    k = 2 ** ev
    moved = [0] * 256
    for i, cnt in enumerate(lum):
        moved[int(round(min(1.0, ((i / 255) ** GAMMA) * k) ** (1 / GAMMA) * 255))] += cnt
    clipped = sum(moved[250:]) / total
    dark = sum(moved[:20]) / total
    highlights = -int(round(min(45, 12 + clipped * 350))) if clipped > 0.02 else 0
    shadows = int(round(min(30, 6 + dark * 200))) if dark > 0.04 else 0
    p_lo, p_hi = _pct(moved, 0.005), _pct(moved, 0.995)
    blacks = -int(round(min(10, (p_lo - 0.06) * 120))) if p_lo > 0.10 else 0       # washed-out blacks
    whites = int(round(min(20, (0.93 - p_hi) * 120))) if p_hi < 0.86 else 0        # dull whites
    spread = _pct(moved, 0.95) - _pct(moved, 0.05)
    contrast = int(round(min(10, (0.62 - spread) * 60))) if spread < 0.50 else 0     # only a flat photo
    adj = clean({"exposure": ev, "contrast": contrast, "highlights": highlights, "shadows": shadows,
                 "whites": whites, "blacks": blacks, "temperature": temp, "tint": tint,
                 "vibrance": 0, "saturation": 0})

    # safety net: never darker than it came (unless it was overexposed) -------------------------------
    def bright(adjust_values):
        h = _luma_hist(final(adjust_values))
        return 0.5 * _pct(h, 0.5) + 0.5 * sum(i * n for i, n in enumerate(h)) / (sum(h) or 1) / 255

    if not overexposed:
        for _ in range(4):
            if bright(adj) >= key - 0.01:
                break
            for name in ("exposure", "highlights", "blacks", "contrast"):
                if adj[name] < 0:
                    adj[name] = adj[name] / 2 if abs(adj[name]) > 4 else 0
            adj = clean(adj)
        if bright(adj) < key - 0.01:  # still darker: keep only white balance and the shadows lift
            adj = clean({**{k2: 0 for k2 in SLIDERS}, "temperature": temp, "tint": tint, "shadows": shadows})

    # highlights: never more blown out than the photo already was (V2.5) -------------------------------
    def clipped_after(adjust_values):
        h = _luma_hist(final(adjust_values))
        return sum(h[250:]) / (sum(h) or 1)

    allowed = max(clipped0, 0.01) + 0.005
    for _ in range(8):
        if clipped_after(adj) <= allowed:
            break
        if adj["whites"] > 0:
            adj["whites"] = 0
        elif adj["exposure"] > 0:
            adj["exposure"] = max(0.0, adj["exposure"] - 0.2)
        if adj["highlights"] > -70:
            adj["highlights"] -= 12
        adj = clean(adj)
    return adj


class Presets:
    """adjust_presets.json: {"presets": [{"id", "name", "adjust"}]} (no secrets).

    Files from 2.2.0 may still carry an "active" key: it is ignored and dropped on the next save."""

    def __init__(self, home: Path):
        self.file = Path(home) / "adjust_presets.json"
        self.lock = threading.RLock()

    def _read(self) -> dict:
        try:
            data = json.loads(self.file.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            data = {}
        presets = [p for p in data.get("presets", []) if isinstance(p, dict) and p.get("id") and p.get("name")]
        return {"presets": presets}

    def _write(self, data: dict) -> None:
        tmp = self.file.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.file)

    def all(self) -> dict:
        with self.lock:
            d = self._read()
        for i, p in enumerate(d["presets"]):
            p["adjust"] = clean(p.get("adjust"))
            p["key"] = i + 1
        return d

    def save(self, name: str, values: dict) -> dict:
        name = re.sub(r"\s+", " ", str(name or "")).strip()[:40]
        if not name:
            raise AdjustError("Give the preset a name, e.g. “Dark booth”.")
        with self.lock:
            d = self._read()
            same = next((p for p in d["presets"] if p["name"].lower() == name.lower()), None)
            if same:  # same name = update it, keeps its number
                same.update(name=name, adjust=clean(values))
            else:
                if len(d["presets"]) >= MAX_PRESETS:
                    raise AdjustError(f"Up to {MAX_PRESETS} presets (keys 1–9). Delete one first.")
                same = {"id": "p" + os.urandom(4).hex(), "name": name, "adjust": clean(values),
                        "created": int(time.time())}
                d["presets"].append(same)
            self._write(d)
        return self.all()

    def delete(self, pid: str) -> dict:
        with self.lock:
            d = self._read()
            d["presets"] = [p for p in d["presets"] if p["id"] != pid]
            self._write(d)
        return self.all()
