"""V2.2 Quick fix: per-photo adjustments (Auto, sliders) and the photographer's adjustment presets.

Order of the treatment (treat.py): adjustment → Look (LUT) → resize → signature.

An adjustment is a small dict of slider values; all zero = the photo as the camera made it:

    exposure      -2.0 … +2.0  (EV)
    contrast      -100 … +100
    highlights    -100 … +100  (negative = bring bright areas down)
    shadows       -100 … +100  (positive = open up dark areas)
    temperature   -100 … +100  (positive = warmer)
    saturation    -100 … +100

Presets ("Dark booth", "Bright aisle"…) live in adjust_presets.json in the LiveFrame home, so they
work for every event. The active preset is applied to every new photo until it is changed or off.
"""
from __future__ import annotations

import json
import math
import os
import re
import threading
import time
from pathlib import Path

from PIL import Image, ImageEnhance, ImageOps, ImageStat

SLIDERS = {  # name: (min, max, step)
    "exposure": (-2.0, 2.0, 0.05),
    "contrast": (-100, 100, 1),
    "highlights": (-100, 100, 1),
    "shadows": (-100, 100, 1),
    "temperature": (-100, 100, 1),
    "saturation": (-100, 100, 1),
}
MAX_PRESETS = 9  # shortcuts 1–9
GAMMA = 2.2
TEMP_STOPS = 0.35  # temperature ±100 = ±0.35 stop on red and the opposite on blue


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
        out[k] = round(v, 2) if isinstance(step, float) else int(round(v))
    return out


def is_neutral(adj: dict | None) -> bool:
    return not adj or all(not v for v in clean(adj).values())


def _curve(adj: dict, gain: float) -> list[int]:
    ev, c = adj["exposure"], adj["contrast"] / 100
    hi, sh = adj["highlights"] / 100, adj["shadows"] / 100
    k = 2 ** ev * gain
    out = []
    for i in range(256):
        x = i / 255
        x = min(1.0, (x ** GAMMA) * k) ** (1 / GAMMA)                  # exposure + white balance (linear light)
        x += sh * 0.35 * (27 / 4) * x * (1 - x) ** 2                   # shadows: strongest around 1/3
        x += hi * 0.35 * (27 / 4) * x * x * (1 - x)                    # highlights: strongest around 2/3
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
    if any(a[k] for k in ("exposure", "contrast", "highlights", "shadows", "temperature")):
        img = img.point(_curve(a, 2 ** t) + _curve(a, 1.0) + _curve(a, 2 ** -t))
    if a["saturation"]:
        img = ImageEnhance.Color(img).enhance(1 + a["saturation"] / 100)
    return img


def auto(img: Image.Image) -> dict:
    """One click: exposure, white balance and contrast from the photo itself (fills the sliders)."""
    small = ImageOps.exif_transpose(img).convert("RGB")
    small.thumbnail((256, 256))
    lum = small.convert("L").histogram()
    total = sum(lum) or 1

    def pct(hist, p):
        acc, goal = 0, p * total
        for i, n in enumerate(hist):
            acc += n
            if acc >= goal:
                return i / 255
        return 1.0

    median = max(pct(lum, 0.5), 0.02)
    ev = max(-2.0, min(2.0, 0.85 * GAMMA * math.log2(0.46 / median)))
    if abs(ev) < 0.1:
        ev = 0.0
    # gray world on the mid tones (ignores blown highlights and black areas), in linear light
    mid = small.convert("L").point(lambda v: 255 if 25 < v < 235 else 0)
    linear = small.point([round(((i / 255) ** GAMMA) * 255) for i in range(256)] * 3)
    stat = ImageStat.Stat(linear, mid)
    sums, n = stat.sum, stat.count[0]
    temp = 0
    if n > 50 and sums[0] > 0 and sums[2] > 0:
        ratio = sums[2] / sums[0]                       # > 1: bluish → warm it up
        temp = 0.6 * 100 * math.log2(ratio) / (2 * TEMP_STOPS)
        temp = int(round(max(-60, min(60, temp))))
        if abs(temp) < 4:
            temp = 0
    # contrast / highlights / shadows on the exposure-corrected tones
    k = 2 ** ev
    moved = [0] * 256
    for i, cnt in enumerate(lum):
        j = int(round(min(1.0, ((i / 255) ** GAMMA) * k) ** (1 / GAMMA) * 255))
        moved[j] += cnt
    lo, hi = pct(moved, 0.02), pct(moved, 0.98)
    spread = hi - lo
    contrast = int(round(max(0, min(40, (0.78 - spread) * 120))))
    if not 0.33 < pct(moved, 0.5) < 0.62:
        contrast = 0  # still dark (or bright) after exposure: the S-curve would push it further
    clipped = sum(moved[250:]) / total
    dark = sum(moved[:13]) / total
    highlights = -int(round(min(60, clipped * 1200))) if clipped > 0.01 else 0
    shadows = int(round(min(50, dark * 500))) if dark > 0.02 else 0
    return clean({"exposure": ev, "contrast": contrast, "highlights": highlights, "shadows": shadows,
                  "temperature": temp, "saturation": 0})


class Presets:
    """adjust_presets.json: {"presets": [{"id", "name", "adjust"}], "active": id or ""} (no secrets)."""

    def __init__(self, home: Path):
        self.file = Path(home) / "adjust_presets.json"
        self.lock = threading.RLock()

    def _read(self) -> dict:
        try:
            data = json.loads(self.file.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            data = {}
        presets = [p for p in data.get("presets", []) if isinstance(p, dict) and p.get("id") and p.get("name")]
        active = data.get("active") or ""
        if active and not any(p["id"] == active for p in presets):
            active = ""
        return {"presets": presets, "active": active}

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
            if d["active"] == pid:
                d["active"] = ""
            self._write(d)
        return self.all()

    def set_active(self, pid: str | None) -> dict:
        with self.lock:
            d = self._read()
            if pid and not any(p["id"] == pid for p in d["presets"]):
                raise AdjustError("unknown preset")
            d["active"] = pid or ""
            self._write(d)
        return self.all()

    def active(self) -> dict | None:
        """The preset new photos get, or None."""
        d = self.all()
        return next((p for p in d["presets"] if p["id"] == d["active"]), None)
