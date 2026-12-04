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

from PIL import Image, ImageChops, ImageEnhance, ImageOps, ImageStat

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
}
GROUPS = {"light": ["exposure", "contrast", "highlights", "shadows", "whites", "blacks"],
          "color": ["temperature", "tint", "vibrance", "saturation"]}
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
    return img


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


def auto(img: Image.Image) -> dict:
    """One click, like Lightroom's Auto (V2.3): a well-exposed, natural photo.

    - Exposure only lifts a photo that is clearly dark; a correctly exposed photo keeps its light, and a bright
      photo is brought down only when it is really over (most of it near white), and only a little.
    - Highlights recover clipped areas, Shadows open the dark ones a little, Whites / Blacks set the ends of
      the histogram, Contrast only when the photo is flat. Neutral white balance (Temperature / Tint).
    - Safety net: the result is measured, and if the photo came out darker than it was (and it wasn't
      overexposed), whatever darkened it is taken back. The sliders show what changed, to fine-tune.
    """
    small = ImageOps.exif_transpose(img).convert("RGB")
    small.thumbnail((320, 320))
    lum = _luma_hist(small)
    total = sum(lum) or 1
    median, mean = _pct(lum, 0.5), sum(i * n for i, n in enumerate(lum)) / total / 255
    clipped0 = sum(lum[250:]) / total
    key = 0.5 * median + 0.5 * mean  # a robust "how bright is it" (one huge white wall can't fool it)

    # exposure ---------------------------------------------------------------------------------------
    ev = 0.0
    if key < 0.36:                                   # dark: lift toward a healthy middle
        ev = 0.8 * GAMMA * math.log2(0.44 / max(key, 0.02))
        # don't push what is already bright into white: the 99th percentile may reach ~0.97 at most
        p99 = max(_pct(lum, 0.99), 0.05)
        room = GAMMA * math.log2(0.97 / p99) if p99 < 0.97 else 0.0
        ev = min(ev, max(room, 0.35) + 0.5)          # a bit past it is fine: Highlights recovers it below
    elif key > 0.70 and clipped0 > 0.08:             # really over: most of it near white, lots clipped
        ev = -min(0.6, 0.6 * GAMMA * math.log2(key / 0.62))
    ev = max(-0.6, min(2.0, ev))
    if abs(ev) < 0.1:
        ev = 0.0

    # white balance: the near-neutral mid tones (walls, shirts, floor) should be gray, in linear light.
    # Strongly colored areas (brand walls, red cars) don't count, so they never tint the photo.
    # "near-neutral" = the least saturated third of the photo (so an overall blue or green cast still counts)
    s_chan = small.convert("HSV").getchannel("S")
    limit = max(60, int(_pct(s_chan.histogram(), 0.35) * 255) + 1)
    sat = s_chan.point(lambda v: 255 if v < limit else 0)
    mid = ImageChops.multiply(small.convert("L").point(lambda v: 255 if 30 < v < 240 else 0), sat)
    linear = small.point([round(((i / 255) ** GAMMA) * 255) for i in range(256)] * 3)
    stat = ImageStat.Stat(linear, mid)
    sums, n = stat.sum, stat.count[0]
    neutral = (sum(mid.histogram()[128:]) / total) if n else 0.0
    temp = tint = 0
    if neutral > 0.05 and min(sums) > 0:
        temp = 0.5 * 100 * math.log2(sums[2] / sums[0]) / (2 * TEMP_STOPS)      # bluish → warm it up
        temp = int(round(max(-35, min(35, temp))))
        tint = 0.4 * 100 * math.log2(sums[1] / math.sqrt(sums[0] * sums[2])) / TINT_STOPS  # greenish → magenta
        tint = int(round(max(-20, min(20, tint))))
        temp = 0 if abs(temp) < 5 else temp
        tint = 0 if abs(tint) < 5 else tint

    # tones after the exposure -----------------------------------------------------------------------
    k = 2 ** ev
    moved = [0] * 256
    for i, cnt in enumerate(lum):
        moved[int(round(min(1.0, ((i / 255) ** GAMMA) * k) ** (1 / GAMMA) * 255))] += cnt
    clipped = sum(moved[250:]) / total
    dark = sum(moved[:20]) / total
    highlights = -int(round(min(50, 15 + clipped * 400))) if clipped > 0.015 else 0
    shadows = int(round(min(35, 8 + dark * 250))) if dark > 0.03 else 0
    p_lo, p_hi = _pct(moved, 0.005), _pct(moved, 0.995)
    blacks = -int(round(min(20, (p_lo - 0.03) * 250))) if p_lo > 0.06 else 0       # washed-out blacks
    whites = int(round(min(25, (0.93 - p_hi) * 150))) if p_hi < 0.88 else 0         # dull whites
    spread = _pct(moved, 0.95) - _pct(moved, 0.05)
    contrast = int(round(min(20, (0.70 - spread) * 80))) if spread < 0.62 else 0      # only a flat photo
    adj = clean({"exposure": ev, "contrast": contrast, "highlights": highlights, "shadows": shadows,
                 "whites": whites, "blacks": blacks, "temperature": temp, "tint": tint,
                 "vibrance": 0, "saturation": 0})

    # safety net: never darker than it came (unless it was overexposed) -------------------------------
    def bright(adjust_values):
        h = _luma_hist(apply(small, adjust_values))
        return 0.5 * _pct(h, 0.5) + 0.5 * sum(i * n for i, n in enumerate(h)) / (sum(h) or 1) / 255

    overexposed = key > 0.70 and clipped0 > 0.08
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
