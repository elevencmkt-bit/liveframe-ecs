"""Looks: named presets that bundle the photo treatment, so nobody has to touch folders.

A Look = LUT (.cube) + horizontal signature + vertical signature + style + output size.
V2.3: the LUT and the signature are optional. A Look with neither ("Original", built in) only resizes.
Files live in <home>/assets (the app copies dropped files there); the list is <home>/looks.json.
An event keeps a copy of its Look's settings when it is saved, so editing a Look later never
changes photos of an event that already ran.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageOps

from .config import Event
from .lut import apply_lut
from .treat import apply_signature

STYLES = {"none": "No signature", "frame": "Full frame", "logo": "Corner logo"}
SIZES = (2048, 2560, 1600)

# The studio's own Looks (files already in the Mac's assets folder, 30/11/2026).
BUILTIN = [
    {"slug": "ecs-clean", "name": "ECS Clean", "lut": "ECS_Clean_v1.cube",
     "signature": "ECS_signature_test_horizontal.png", "signature_portrait": "ECS_signature_test_vertical.png",
     "style": "frame", "long_edge": 2048, "builtin": True},
    {"slug": "ecs-neutral", "name": "ECS Neutral", "lut": "ECS_Neutral_identity.cube",
     "signature": "ECS_signature_test_horizontal.png", "signature_portrait": "ECS_signature_test_vertical.png",
     "style": "frame", "long_edge": 2048, "builtin": True},
]
# V2.3: the photo as shot (no color change, no signature), only resized. Added once to existing Macs too.
ORIGINAL = {"slug": "original", "name": "Original", "lut": "", "signature": "", "signature_portrait": "",
            "style": "none", "long_edge": 2048, "builtin": True}
BUILTIN.insert(0, ORIGINAL)


class LookError(ValueError):
    pass


def slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:60]


def write_identity_cube(path: Path, size: int = 17) -> Path:
    """Neutral LUT (changes nothing). Lets "ECS Neutral" work even before its file is copied."""
    lines = ['TITLE "ECS Neutral identity"', f"LUT_3D_SIZE {size}"]
    for b in range(size):
        for g in range(size):
            for r in range(size):
                lines.append(" ".join(f"{x / (size - 1):.6f}" for x in (r, g, b)))
    path.write_text("\n".join(lines) + "\n")
    return path


class Looks:
    def __init__(self, home: Path):
        self.home = Path(home)
        self.assets = self.home / "assets"
        self.file = self.home / "looks.json"
        if not self.file.exists():
            neutral = self.assets / "ECS_Neutral_identity.cube"
            if not neutral.exists():
                write_identity_cube(neutral)
            self._write([dict(x) for x in BUILTIN])
        self._add_original_once()

    def _add_original_once(self) -> None:
        """V2.3: Macs from before get the "Original" Look once (deleting it later is respected)."""
        mark = self.home / ".looks_v23"
        if mark.exists():
            return
        looks = self._read()
        if not any(x.get("slug") == ORIGINAL["slug"] for x in looks):
            self._write([dict(ORIGINAL)] + looks)
        try:
            mark.write_text("original look added\n")
        except OSError:
            pass

    # storage ---------------------------------------------------------------
    def _read(self) -> list[dict]:
        try:
            data = json.loads(self.file.read_text())
            return data if isinstance(data, list) else []
        except (FileNotFoundError, ValueError):
            return []

    def _write(self, looks: list[dict]) -> None:
        tmp = self.file.with_suffix(".tmp")
        tmp.write_text(json.dumps(looks, indent=2, ensure_ascii=False))
        os.replace(tmp, self.file)

    def missing(self, look: dict) -> list[str]:
        out = []
        for k in ("lut", "signature", "signature_portrait"):
            if k == "signature" and look.get("style") == "none":
                continue
            v = look.get(k)
            if v and not (self.assets / v).is_file():
                out.append(v)
        if look.get("style", "frame") != "none" and not look.get("signature"):
            out.append("signature (PNG)")
        return out

    @staticmethod
    def labels(look: dict) -> dict:
        style = look.get("style") or "frame"
        return {"style_label": STYLES.get(style, ""),
                "color_label": "No color change" if not look.get("lut") else Path(look["lut"]).stem}

    def all(self) -> list[dict]:
        return [{**x, **self.labels(x), "missing": self.missing(x)} for x in self._read()]

    def get(self, slug: str) -> dict:
        for x in self._read():
            if x.get("slug") == slug:
                return {**x, **self.labels(x), "missing": self.missing(x)}
        raise LookError("Choose a Look.")

    def clean(self, data: dict) -> dict:
        name = str(data.get("name", "")).strip()
        if not name:
            raise LookError("Give the Look a name.")
        style = data.get("style") or "frame"
        if style not in STYLES:
            raise LookError("Unknown signature style.")
        try:
            long_edge = int(data.get("long_edge") or 2048)
        except ValueError as exc:
            raise LookError("Output size must be a number of pixels.") from exc
        if not 256 <= long_edge <= 8000:
            raise LookError("Output size must be between 256 and 8000 px.")
        look = {"name": name[:60], "style": style, "long_edge": long_edge}
        use_lut = data.get("use_lut", True) not in (False, "false", "0", 0, "off", "")
        for k, ext in (("lut", ".cube"), ("signature", ".png"), ("signature_portrait", ".png")):
            v = Path(str(data.get(k) or "")).name
            if (k == "lut" and not use_lut) or (k != "lut" and style == "none"):
                v = ""  # V2.3: "No color change" / "No signature" leave the photo as it is
            if v and (Path(v).suffix.lower() != ext or not (self.assets / v).is_file()):
                raise LookError(f"File not found: {v}. Drop it on the Look again.")
            look[k] = v
        if style != "none" and not look["signature"]:
            raise LookError("Add the horizontal signature PNG, or turn on “No signature”.")
        return look

    def save(self, data: dict, slug: str | None = None) -> dict:
        look = self.clean(data)
        looks = self._read()
        if slug:
            for i, x in enumerate(looks):
                if x.get("slug") == slug:
                    looks[i] = {**x, **look, "slug": slug}
                    break
            else:
                raise LookError("Unknown Look.")
        else:
            base = slugify(look["name"]) or "look"
            slug, n = base, 2
            taken = {x.get("slug") for x in looks}
            while slug in taken:
                slug, n = f"{base}-{n}", n + 1
            looks.append({"slug": slug, **look})
        self._write(looks)
        return self.get(slug)

    def exists(self, slug: str) -> bool:
        return any(x.get("slug") == slug for x in self._read())

    def delete(self, slug: str) -> None:
        """Only the entry in looks.json; Studio.delete_look checks the events and cleans assets/."""
        looks = self._read()
        left = [x for x in looks if x.get("slug") != slug]
        if len(left) == len(looks):
            raise LookError("Unknown Look.")
        self._write(left)

    # files -----------------------------------------------------------------
    def add_file(self, name: str, data: bytes) -> str:
        """Copies a dropped .cube / .png into assets/. Same content = same file; a different file with
        the same name gets a numbered name. Returns the name to use."""
        name = Path(name or "").name
        stem, ext = Path(name).stem, Path(name).suffix.lower()
        if ext not in (".cube", ".png"):
            raise LookError("Drop a LUT (.cube) or a signature (.png).")
        stem = re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("._") or "file"
        if ext == ".png":
            try:
                with Image.open(_bytes_io(data)) as im:
                    im.verify()
            except Exception as exc:
                raise LookError("That PNG can't be opened.") from exc
        else:
            if b"LUT_3D_SIZE" not in data[:4096] and b"LUT_3D_SIZE" not in data:
                raise LookError("That .cube is not a 3D LUT (no LUT_3D_SIZE).")
        self.assets.mkdir(parents=True, exist_ok=True)
        cand, n = f"{stem}{ext}", 2
        while (self.assets / cand).exists():
            if (self.assets / cand).read_bytes() == data:
                return cand
            cand, n = f"{stem}_{n}{ext}", n + 1
        tmp = self.assets / f".{cand}.part"
        tmp.write_bytes(data)
        os.replace(tmp, self.assets / cand)
        return cand

    # preview ---------------------------------------------------------------
    def sample_photo(self) -> Path:
        """The newest camera photo of any event; a generated scene when there is none yet."""
        newest, t = None, 0.0
        for p in (self.home / "work").glob("*/originals/*"):
            if p.suffix.lower() in (".jpg", ".jpeg"):
                m = p.stat().st_mtime
                if m > t:
                    newest, t = p, m
        if newest:
            return newest
        f = self.home / ".cache" / "sample_scene.jpg"
        if not f.exists():
            f.parent.mkdir(parents=True, exist_ok=True)
            _scene().save(f, "JPEG", quality=90)
        return f

    def preview(self, data: dict, orient: str = "h", which: str = "after", size: int = 900) -> Path:
        """Before/after picture of the Look on the sample photo, horizontal (h) or vertical (v)."""
        style = data.get("style") or "frame"
        if style not in STYLES:
            style = "frame"
        files = {}
        for k in ("lut", "signature", "signature_portrait"):
            v = Path(str(data.get(k) or "")).name
            files[k] = self.assets / v if v and (self.assets / v).is_file() else None
        src = self.sample_photo()
        key = hashlib.sha1(json.dumps([str(src), src.stat().st_mtime, orient, which, style, size] + [
            [str(p), p.stat().st_mtime] if p else None for p in files.values()]).encode()).hexdigest()[:20]
        out = self.home / ".cache" / "previews" / f"{key}.jpg"
        if out.exists():
            return out
        with Image.open(src) as im:
            im = ImageOps.exif_transpose(im).convert("RGB")
        w, h = im.size
        if orient == "v" and w > h:
            im = ImageOps.fit(im, (round(h * 2 / 3), h), method=Image.LANCZOS)
        elif orient == "h" and h > w:
            im = ImageOps.fit(im, (w, round(w * 2 / 3)), method=Image.LANCZOS)
        im.thumbnail((size, size), Image.LANCZOS)
        if which == "after":
            im = apply_lut(im, files["lut"])
            ev = Event(slug="preview", name="preview", root=Path(tempfile.gettempdir()),
                       signature=files["signature"], signature_portrait=files["signature_portrait"],
                       signature_mode=style)
            im = apply_signature(im, ev)
        out.parent.mkdir(parents=True, exist_ok=True)
        tmp = out.with_name("." + out.name)
        im.save(tmp, "JPEG", quality=85)
        os.replace(tmp, out)
        return out

    def thumb(self, slug: str) -> Path:
        look = self.get(slug)
        return self.preview(look, "h", "after", 320)


def _bytes_io(data: bytes):
    import io
    return io.BytesIO(data)


def _scene() -> Image.Image:
    """A soft booth-like picture (sky gradient, warm floor, a figure) so a LUT is easy to judge."""
    w, h = 1800, 1200
    im = Image.new("RGB", (w, h))
    d = ImageDraw.Draw(im)
    for y in range(h):
        t = y / h
        c = (int(70 + 120 * t), int(110 + 80 * t), int(170 + 40 * (1 - t))) if t < .62 else \
            (int(150 - 40 * (t - .62)), int(110 - 30 * (t - .62)), int(80 - 20 * (t - .62)))
        d.line([(0, y), (w, y)], fill=c)
    d.rectangle([150, 260, 620, 760], fill=(232, 200, 64))
    d.rectangle([1200, 200, 1650, 740], fill=(40, 44, 52))
    d.ellipse([800, 300, 1000, 500], fill=(224, 172, 140))
    d.rounded_rectangle([760, 500, 1040, 1000], radius=60, fill=(30, 60, 120))
    return im.filter(ImageFilter.GaussianBlur(2))
