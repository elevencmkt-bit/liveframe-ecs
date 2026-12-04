"""LiveTake ECS (V2.4): a highlights video of up to 30 s, assembled while the event runs.

Levi picks the takes and shoots them short; LiveTake only does the mechanical cut:

    clips in work/<event>/video  →  light proxy + motion read (one clip at a time, low priority)
                                 →  plan: order, best part of each clip, cuts on the beat, ≤ 30 s
                                 →  low-res preview (from the proxies, seconds)
    Levi reorders / moves an in-point / changes the crop / removes a clip → new preview
    Approve  →  final 1080×1920 H.264 from the camera files (queued, low priority)
             →  work/<event>/livetake/<event>-livetake.mp4  (the Hub gallery takes photos only for now)

Template "Clean cuts" (the only one in this round): cuts on the beat, the event title over the first
seconds, the Look (event LUT + vertical signature) on the clips, an end card, the track under everything.

LiveFrame has priority on the Mac: every ffmpeg runs under `nice`, one clip is prepared at a time,
previews are small and the final render waits in its own queue.
"""
from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import platform
import re
import shutil
import subprocess
import threading
import time
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, ImageOps

from . import tools

log = logging.getLogger("liveframe.livetake")

VIDEO_EXT = {".mp4", ".mov", ".mxf", ".m4v"}
MUSIC_EXT = {".m4a", ".mp3", ".wav", ".aac"}
CROPS = ("left", "center", "right")
TEMPLATES = {"clean": "Clean cuts"}

MAX_TOTAL = 30.0        # the whole video, end card included
END_CARD = 2.0          # seconds of end card
MIN_SEG = 1.0           # shortest shot (rounded up to whole beats)
MAX_SEG = 6.0           # longest shot: with few clips the video gets shorter instead of slower
TITLE_IN, TITLE_OUT = 0.15, 2.6
FPS = 30
DEFAULT_BPM = 120.0
PROXY_EDGE = 960        # proxies: 960×540 (or 540×960), enough for the preview
PREVIEW = (360, 640)
FINAL = (1080, 1920)
MOTION_FPS = 10
SETTLE = 3.0            # a clip counts as copied when its size stays the same this long
WATCH_FOR = 1800.0      # events looked at in the last 30 min are watched for new clips
MAX_CLIP = 8 * 1024 ** 3
MAX_MUSIC = 60 * 1024 ** 2


class LiveTakeError(ValueError):
    pass


# ── reading clips ────────────────────────────────────────────────────────────────
_DURATION = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")


def probe(path: Path) -> dict:
    """What ffmpeg says about a clip (no ffprobe inside the app): duration, size, codec, date."""
    r = subprocess.run([tools.ffmpeg(), "-hide_banner", "-i", str(path)], capture_output=True, text=True,
                       errors="replace")
    err = r.stderr
    m = _DURATION.search(err)
    if not m:
        raise LiveTakeError(f"{path.name}: this file can't be read as a video.")
    h, mi, s = m.groups()
    info = {"duration": int(h) * 3600 + int(mi) * 60 + float(s), "width": 0, "height": 0, "codec": "",
            "pix_fmt": "", "fps": 0.0, "created": 0.0, "hlg": "arib-std-b67" in err}
    vline = next((ln for ln in err.splitlines() if "Video:" in ln), "")
    if not vline:
        raise LiveTakeError(f"{path.name}: no picture in this file.")
    if (c := re.search(r"Video: (\w+)", vline)):
        info["codec"] = c.group(1)
    if (p := re.search(r"Video: [^,]+, (\w+)", vline)):
        info["pix_fmt"] = p.group(1)
    if (sz := re.search(r"\b(\d{2,5})x(\d{2,5})\b", vline)):
        info["width"], info["height"] = int(sz.group(1)), int(sz.group(2))
    if (f := re.search(r"([\d.]+) fps", vline)):
        info["fps"] = float(f.group(1))
    rot = re.search(r"rotation of (-?[\d.]+) degrees", err) or re.search(r"rotate\s*:\s*(-?\d+)", err)
    if rot and abs(round(float(rot.group(1)))) % 180 == 90:
        info["width"], info["height"] = info["height"], info["width"]  # ffmpeg turns it upright
    if (ct := re.search(r"creation_time\s*:\s*(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)", err)):
        try:
            info["created"] = time.mktime(time.strptime(ct.group(1), "%Y-%m-%dT%H:%M:%S"))
        except ValueError:
            pass
    return info


def motion_series(frames: bytes, w: int, h: int) -> list[float]:
    """Mean absolute change between consecutive tiny gray frames (0–255), one value per frame."""
    n = w * h
    count = len(frames) // n
    out = [0.0]
    for i in range(1, count):
        a, b = frames[(i - 1) * n:i * n], frames[i * n:(i + 1) * n]
        out.append(sum(abs(x - y) for x, y in zip(a, b)) / n)
    if len(out) > 1:
        out[0] = out[1]
    return out[:count] if count else []


def natural_key(name: str):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", name)]


def order_clips(clips: list[dict]) -> list[str]:
    """Default order: numbered names (01_…, 2-…) in name order; otherwise recording time, then name."""
    if clips and all(re.match(r"^\d+[ _.-]", c["name"]) for c in clips):
        return [c["name"] for c in sorted(clips, key=lambda c: natural_key(c["name"]))]
    return [c["name"] for c in sorted(clips, key=lambda c: (c.get("created") or c.get("mtime") or 0,
                                                            natural_key(c["name"])))]


# ── beat ─────────────────────────────────────────────────────────────────────────
def estimate_beat(samples: bytes, rate: int = 8000, lo_bpm: float = 70, hi_bpm: float = 180) -> tuple[float, float]:
    """(bpm, first beat in seconds) from mono 16-bit PCM. Energy flux + autocorrelation, no numpy."""
    import array
    pcm = array.array("h")
    pcm.frombytes(samples[: len(samples) // 2 * 2])
    hop = rate // 200                       # 200 envelope values per second
    env = []
    for i in range(0, len(pcm) - hop, hop):
        seg = pcm[i:i + hop]
        env.append(sum(abs(x) for x in seg) / hop)
    if len(env) < 400:
        return DEFAULT_BPM, 0.0
    flux = [0.0] + [max(0.0, env[i] - env[i - 1]) for i in range(1, len(env))]
    mean = sum(flux) / len(flux)
    flux = [max(0.0, f - mean) for f in flux]
    if not any(flux):
        return DEFAULT_BPM, 0.0
    sr = 200.0
    lo_lag, hi_lag = int(sr * 60 / hi_bpm), int(math.ceil(sr * 60 / lo_bpm))
    n = len(flux)
    ac = {}
    for lag in range(lo_lag - 1, hi_lag + 2):
        ac[lag] = sum(flux[i] * flux[i + lag] for i in range(n - lag)) / (n - lag)
    # a mild preference for 100–130 BPM keeps half / double tempo from winning by a hair
    def weight(lag):
        bpm = 60 * sr / lag
        return math.exp(-0.5 * (math.log2(bpm / 118.0) / 0.9) ** 2)
    best = max(range(lo_lag, hi_lag + 1), key=lambda L: ac[L] * weight(L))
    a, b, c = ac[best - 1], ac[best], ac[best + 1]
    den = a - 2 * b + c
    frac = 0.5 * (a - c) / den if den else 0.0
    lag = best + max(-0.5, min(0.5, frac))
    bpm = 60 * sr / lag
    # phase: where the beats line up with the most onsets (first 20 s)
    span = min(n, int(sr * 20))
    best_phase, best_score = 0, -1.0
    for ph in range(int(lag)):
        score, k = 0.0, 0
        while True:
            idx = int(round(ph + k * lag))
            if idx >= span:
                break
            score += flux[idx] + 0.5 * (flux[idx - 1] if idx else 0) + 0.5 * (flux[idx + 1] if idx + 1 < n else 0)
            k += 1
        if score > best_score:
            best_phase, best_score = ph, score
    return round(bpm, 2), round(best_phase / sr, 3)


def read_beat(music: Path) -> tuple[float, float]:
    r = subprocess.run([tools.ffmpeg(), "-hide_banner", "-loglevel", "error", "-t", "45", "-i", str(music),
                        "-ac", "1", "-ar", "8000", "-f", "s16le", "-"], capture_output=True)
    if r.returncode != 0 or not r.stdout:
        raise LiveTakeError(f"{music.name}: this track can't be read.")
    return estimate_beat(r.stdout)


# ── plan ─────────────────────────────────────────────────────────────────────────
def best_start(motion: list[float], mfps: float, duration: float, length: float) -> float:
    """Start of the best `length` seconds: the middle by default, pulled toward the part that moves most.
    The first/last moments (camera still settling) are left out when the clip is long enough."""
    room = duration - length
    if room <= 0.05:
        return 0.0
    edge = min(max(0.3, duration * 0.08), room / 2)
    lo, hi = edge, room - edge
    mid = room / 2
    if hi <= lo or not motion:
        return round(max(0.0, min(mid, room)), 2)
    cap = sorted(motion)[int(len(motion) * 0.85)] or 1.0     # whip pans and shakes don't win alone
    m = [min(v, cap) for v in motion]
    peak = max(m) or 1.0
    best, best_score, s = mid, -1.0, lo
    while s <= hi + 1e-9:
        a, b = int(s * mfps), max(int(s * mfps) + 1, int((s + length) * mfps))
        win = m[a:b] or [0.0]
        score = (sum(win) / len(win)) / peak                    # 0..1, how much happens
        score -= 0.35 * abs(s - mid) / max(mid, 1e-6)          # the middle wins when nothing moves
        if score > best_score + 1e-9:
            best, best_score = s, score
        s += 0.1
    return round(best, 2)


def make_plan(clips: list[dict], edits: dict, bpm: float, offset: float, max_total: float = MAX_TOTAL,
              end_card: float = END_CARD) -> dict:
    """clips: ordered, active, prepared ({name, duration, motion, mfps}). Returns the cut list.

    The track starts on its first beat, so every cut lands on a beat: each shot is a whole number of
    beats (at least MIN_SEG, at most MAX_SEG seconds) and the body + end card fits in max_total.
    """
    period = 60.0 / (bpm or DEFAULT_BPM)
    kmin = max(1, math.ceil(MIN_SEG / period - 1e-9))
    kmax = max(kmin, int(MAX_SEG / period + 1e-9))
    budget = int((max_total - end_card) / period + 1e-9)       # beats available before the end card
    warnings, skipped, use = [], [], []
    for c in clips:
        e = edits.get(c["name"], {})
        manual = e.get("in") is not None
        usable = c["duration"] - (float(e["in"]) if manual else 0.0) - 0.05
        cap = min(kmax, int(usable / period + 1e-9))
        if cap < kmin:
            skipped.append(c["name"])
            warnings.append(f"{c['name']} is too short (needs at least {kmin * period:.1f} s"
                            f"{' after the in-point' if manual else ''}).")
            continue
        use.append((c, cap))
    fit = budget // kmin
    if len(use) > fit:
        extra = [c["name"] for c, _ in use[fit:]]
        skipped += extra
        warnings.append(f"Only {fit} clips fit in {max_total:.0f} s: left out {', '.join(extra)}. "
                        f"Remove a clip to choose which ones stay.")
        use = use[:fit]
    beats = [kmin] * len(use)
    left = budget - kmin * len(use)
    for step in (2, 1):                                         # even shares, two beats at a time (phrases)
        grew = True
        while left >= step and grew:
            grew = False
            for i, (_, cap) in enumerate(use):
                if left >= step and beats[i] + step <= cap:
                    beats[i] += step
                    left -= step
                    grew = True
    segments, t = [], 0.0
    for (c, _), k in zip(use, beats):
        length = round(k * period, 3)
        e = edits.get(c["name"], {})
        if e.get("in") is not None:
            start = max(0.0, min(float(e["in"]), c["duration"] - length - 0.05))
        else:
            start = best_start(c.get("motion") or [], c.get("mfps") or MOTION_FPS, c["duration"] - 0.05, length)
        segments.append({"clip": c["name"], "start": round(start, 2), "length": length, "at": round(t, 3),
                         "beats": k, "crop": e.get("crop") if e.get("crop") in CROPS else "center",
                         "auto": e.get("in") is None, "duration": round(c["duration"], 2)})
        t += length
    body = round(t, 3)
    return {"segments": segments, "body": body, "end_card": end_card if segments else 0.0,
            "total": round(body + (end_card if segments else 0.0), 3), "bpm": round(60.0 / period, 2),
            "beat_offset": round(offset, 3), "skipped": skipped, "warnings": warnings}


# ── graphics (title and end card, drawn with Pillow: no font support needed in ffmpeg) ─────
FONT_FILES = ("/System/Library/Fonts/Supplemental/Arial Bold.ttf", "/Library/Fonts/Arial Bold.ttf",
              "/System/Library/Fonts/Helvetica.ttc", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf")
FONT_REGULAR = ("/System/Library/Fonts/Supplemental/Arial.ttf", "/Library/Fonts/Arial.ttf",
                "/System/Library/Fonts/Helvetica.ttc", "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")
YELLOW = (255, 210, 63)


@lru_cache(maxsize=32)
def _font(size: int, bold: bool = True):
    for f in FONT_FILES if bold else FONT_REGULAR:
        try:
            return ImageFont.truetype(f, size)
        except OSError:
            continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:  # Pillow < 10.1
        return ImageFont.load_default()


def _wrap(draw, text: str, font, width: int, max_lines: int = 3) -> list[str] | None:
    words, lines, cur = text.split(), [], ""
    for w in words:
        t = f"{cur} {w}".strip()
        if draw.textlength(t, font=font) <= width:
            cur = t
        else:
            if cur:
                lines.append(cur)
            cur = w
            if draw.textlength(w, font=font) > width:
                return None
    if cur:
        lines.append(cur)
    return lines if len(lines) <= max_lines else None


def _fit_text(draw, text: str, width: int, start: int, bold: bool = True, max_lines: int = 3):
    size = start
    while size > 18:
        font = _font(size, bold)
        lines = _wrap(draw, text, font, width, max_lines)
        if lines:
            return font, lines
        size = int(size * 0.9)
    font = _font(18, bold)
    return font, [text]


def title_png(text: str, out: Path, W: int = 1080, H: int = 1920) -> Path:
    """The event title over the first seconds: white bold type on a soft dark band, yellow bar above."""
    im = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    font, lines = _fit_text(d, text.upper(), int(W * 0.84), int(W * 0.085))
    asc, desc = font.getmetrics()
    lh = int((asc + desc) * 1.08)
    block = lh * len(lines)
    y0 = int(H * 0.62)
    shade = Image.new("L", (1, H), 0)
    for y in range(H):  # gradient behind the text so it reads on any shot
        k = max(0.0, 1 - abs(y - (y0 + block / 2)) / (block * 1.2 + H * 0.08))
        shade.putpixel((0, y), int(150 * k))
    band = Image.new("RGBA", (W, H), (0, 0, 0, 255))
    band.putalpha(shade.resize((W, H)))
    im = Image.alpha_composite(band, im)
    d = ImageDraw.Draw(im)
    bar_w, bar_h = int(W * 0.09), max(4, int(W * 0.008))
    d.rectangle([(W - bar_w) // 2, y0 - bar_h * 4, (W + bar_w) // 2, y0 - bar_h * 3], fill=YELLOW + (255,))
    for i, ln in enumerate(lines):
        tw = d.textlength(ln, font=font)
        d.text(((W - tw) / 2, y0 + i * lh), ln, font=font, fill=(255, 255, 255, 255))
    out.parent.mkdir(parents=True, exist_ok=True)
    im.save(out)
    return out


def end_png(line1: str, line2: str, out: Path, W: int = 1080, H: int = 1920, image: Path | None = None) -> Path:
    """End card: the client's/ECS card. A PNG from Levi (setup → End card image) or a clean dark card."""
    if image and image.is_file():
        with Image.open(image) as src:
            im = ImageOps.fit(src.convert("RGB"), (W, H), method=Image.LANCZOS)
    else:
        im = Image.new("RGB", (W, H), (11, 13, 16))
        d = ImageDraw.Draw(im)
        m, L, t = int(W * 0.07), int(W * 0.08), max(3, int(W * 0.006))
        d.rectangle([m, m, m + L, m + t], fill=YELLOW)                      # yellow corners, ECS style
        d.rectangle([m, m, m + t, m + L], fill=YELLOW)
        d.rectangle([W - m - L, H - m - t, W - m, H - m], fill=YELLOW)
        d.rectangle([W - m - t, H - m - L, W - m, H - m], fill=YELLOW)
        y = H * 0.44
        if line1.strip():
            font, lines = _fit_text(d, line1.strip().upper(), int(W * 0.8), int(W * 0.075))
            asc, desc = font.getmetrics()
            lh = int((asc + desc) * 1.08)
            y = H * 0.46 - lh * len(lines) / 2
            for i, ln in enumerate(lines):
                tw = d.textlength(ln, font=font)
                d.text(((W - tw) / 2, y + i * lh), ln, font=font, fill=(242, 242, 239))
            y += lh * len(lines) + H * 0.02
        if line2.strip():
            f2 = _font(int(W * 0.034), False)
            txt = " ".join(line2.strip().upper())  # letter-spaced
            tw = d.textlength(txt, font=f2)
            if tw > W * 0.86:
                txt = line2.strip().upper()
                tw = d.textlength(txt, font=f2)
            d.text(((W - tw) / 2, y), txt, font=f2, fill=YELLOW)
    out.parent.mkdir(parents=True, exist_ok=True)
    im.save(out)
    return out


# ── ffmpeg commands ──────────────────────────────────────────────────────────────
def _esc(path: Path) -> str:
    return str(path).replace("\\", "\\\\").replace(":", "\\:").replace("'", "\\'")


@lru_cache(maxsize=None)
def has_encoder(name: str) -> bool:
    try:
        r = subprocess.run([tools.ffmpeg(), "-hide_banner", "-encoders"], capture_output=True, text=True, timeout=20)
        return f" {name} " in r.stdout
    except Exception:
        return False


def _hw() -> list[str]:
    """Hardware decode on the Mac (4K H.264/HEVC); ffmpeg falls back to software when it can't."""
    return ["-hwaccel", "videotoolbox"] if platform.system() == "Darwin" else []


def _nice(level: int) -> list[str]:
    n = shutil.which("nice")
    return [n, "-n", str(level)] if n and os.name == "posix" else []


CROP_X = {"left": "0", "center": "(iw-ow)/2", "right": "iw-ow"}


def render_cmd(plan: dict, sources: dict[str, Path], out: Path, size: tuple[int, int], *, final: bool,
               title: Path | None, end: Path | None, music: Path | None, music_start: float = 0.0,
               lut: Path | None = None, signature: Path | None = None, sig_mode: str = "none",
               logo_width: float = 0.18, logo_margin: float = 0.03, hw: bool = True) -> list[str]:
    W, H = size
    segs, total, body = plan["segments"], plan["total"], plan["body"]
    cmd = [tools.ffmpeg(), "-y", "-hide_banner", "-loglevel", "error"]
    for s in segs:
        cmd += (_hw() if hw else []) + ["-ss", f"{s['start']:.3f}", "-t", f"{s['length'] + 0.25:.3f}",
                                        "-i", str(sources[s["clip"]])]
    idx = len(segs)

    def add(args):
        nonlocal idx
        cmd.extend(args)
        idx += 1
        return idx - 1

    i_music = add(["-ss", f"{music_start:.3f}", "-i", str(music)]) if music else \
        add(["-f", "lavfi", "-t", f"{total:.3f}", "-i", "anullsrc=r=48000:cl=stereo"])
    # stills are read once and repeated inside the graph (a looped input decodes the PNG every frame)
    i_end = add(["-i", str(end)]) if end and plan["end_card"] else None
    i_title = add(["-i", str(title)]) if title else None
    i_sig = add(["-i", str(signature)]) if signature and sig_mode in ("frame", "logo") else None

    def hold(seconds: float) -> str:
        return f"loop=loop=-1:size=1:start=0,setpts=N/{FPS}/TB,trim=duration={seconds:.3f}"

    grade = f",format=gbrp,lut3d=file='{_esc(lut)}'" if lut else ""
    f = []
    for i, s in enumerate(segs):
        frames = max(1, round(s["length"] * FPS))
        f.append(f"[{i}:v]setpts=PTS-STARTPTS,fps={FPS},trim=end_frame={frames},setpts=PTS-STARTPTS,"
                 f"scale={W}:{H}:force_original_aspect_ratio=increase,"
                 f"crop={W}:{H}:{CROP_X.get(s['crop'], CROP_X['center'])}:(ih-oh)/2{grade},"
                 f"setsar=1,format=yuv420p[v{i}]")
    chain = "".join(f"[v{i}]" for i in range(len(segs)))
    n = len(segs)
    if i_end is not None:
        f.append(f"[{i_end}:v]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},setsar=1,"
                 f"format=yuv420p,{hold(plan['end_card'])},fade=t=in:st=0:d=0.3[vend]")
        chain += "[vend]"
        n += 1
    f.append(f"{chain}concat=n={n}:v=1:a=0[c0]")
    last = "c0"
    if i_sig is not None:
        if sig_mode == "frame":
            f.append(f"[{i_sig}:v]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},format=rgba,"
                     f"{hold(body)}[sg]")
            pos = "0:0"
        else:
            f.append(f"[{i_sig}:v]scale={max(2, int(W * logo_width)) // 2 * 2}:-2,format=rgba,{hold(body)}[sg]")
            m = int(min(W, H) * logo_margin)
            pos = f"W-w-{m}:H-h-{m}"
        f.append(f"[{last}][sg]overlay={pos}:eof_action=pass[c1]")
        last = "c1"
    if i_title is not None:
        f.append(f"[{i_title}:v]scale={W}:{H},format=rgba,{hold(TITLE_OUT + 0.1)},fade=t=in:st={TITLE_IN}:d=0.35:alpha=1,"
                 f"fade=t=out:st={TITLE_OUT - 0.4}:d=0.4:alpha=1[tt]")
        f.append(f"[{last}][tt]overlay=0:0:eof_action=pass[c2]")
        last = "c2"
    f.append(f"[{last}]format=yuv420p[vout]")
    if music:
        f.append(f"[{i_music}:a]atrim=0:{total:.3f},asetpts=PTS-STARTPTS,afade=t=in:st=0:d=0.05,"
                 f"afade=t=out:st={max(0.0, total - 1.5):.3f}:d=1.5[aout]")
    else:
        f.append(f"[{i_music}:a]atrim=0:{total:.3f}[aout]")
    cmd += ["-filter_complex", ";".join(f), "-map", "[vout]", "-map", "[aout]", "-r", str(FPS),
            "-t", f"{total:.3f}"]
    if final:
        if hw and has_encoder("h264_videotoolbox") and platform.system() == "Darwin":
            cmd += ["-c:v", "h264_videotoolbox", "-b:v", "14M", "-maxrate", "20M", "-profile:v", "high"]
        else:
            cmd += ["-c:v", "libx264", "-preset", "faster", "-crf", "19", "-maxrate", "16M", "-bufsize", "32M",
                    "-profile:v", "high", "-threads", "4"]
        cmd += ["-c:a", "aac", "-b:a", "192k", "-ac", "2", "-ar", "48000", "-color_primaries", "bt709", "-color_trc", "bt709",
                "-colorspace", "bt709"]
    else:
        cmd += ["-c:v", "libx264", "-preset", "ultrafast", "-crf", "28", "-threads", "4",
                "-c:a", "aac", "-b:a", "96k", "-ac", "2", "-ar", "48000"]
    cmd += ["-pix_fmt", "yuv420p", "-movflags", "+faststart", str(out)]
    return cmd


def run_ffmpeg(cmd: list[str], nice: int = 10, timeout: float | None = None) -> None:
    """Runs ffmpeg at low priority; with Mac hardware decoding first and plain software if that fails."""
    r = subprocess.run(_nice(nice) + cmd, capture_output=True, text=True, errors="replace", timeout=timeout)
    if r.returncode != 0 and "videotoolbox" in cmd:
        plain = []
        skip = False
        for a in cmd:
            if skip:
                skip = False
                continue
            if a == "-hwaccel":
                skip = True
                continue
            plain.append(a)
        if "h264_videotoolbox" in plain:
            k = plain.index("h264_videotoolbox")
            plain[k - 1:k + 7] = ["-c:v", "libx264", "-preset", "faster", "-crf", "18", "-profile:v", "high"]
        r = subprocess.run(_nice(nice) + plain, capture_output=True, text=True, errors="replace", timeout=timeout)
    if r.returncode != 0:
        raise LiveTakeError((r.stderr or "ffmpeg failed").strip()[-900:])


# ── the LiveTake side of the app ─────────────────────────────────────────────────
DEFAULT_SETUP = {"template": "clean", "music": "", "bpm": 0, "title": "", "end_line1": "",
                 "end_line2": "Eleven Creative Studio", "end_card": "", "use_look": True}


class LiveTake:
    def __init__(self, studio):
        self.studio = studio
        self.lock = threading.RLock()
        self._watch: dict[str, float] = {}
        self._seen: dict[tuple[str, str], tuple[int, float]] = {}
        self._busy: dict[str, str] = {}             # slug → what the light worker is doing
        self._work_locks: dict[str, threading.Lock] = {}
        self._final_q: list[str] = []
        self._final_cv = threading.Condition()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []

    # threads ---------------------------------------------------------------------
    def ensure_started(self) -> None:
        with self.lock:
            if self._threads:
                return
            for name, fn in (("livetake-light", self._light_loop), ("livetake-final", self._final_loop)):
                t = threading.Thread(target=fn, name=name, daemon=True)
                t.start()
                self._threads.append(t)

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        with self._final_cv:
            self._final_cv.notify_all()

    def _light_loop(self) -> None:
        while not self._stop.is_set():
            did = False
            now = time.time()
            for slug in [s for s, t in list(self._watch.items()) if now - t < WATCH_FOR]:
                try:
                    did = self.work_once(slug) or did
                except Exception:
                    log.exception("LiveTake %s: cycle failed", slug)
            if not did:
                self._wake.wait(1.0)
                self._wake.clear()

    def _final_loop(self) -> None:
        while not self._stop.is_set():
            with self._final_cv:
                while not self._final_q and not self._stop.is_set():
                    self._final_cv.wait(2.0)
                if self._stop.is_set():
                    return
                slug = self._final_q.pop(0)
            try:
                self.render_final(slug)
            except Exception:
                log.exception("LiveTake %s: final render failed", slug)

    # files -----------------------------------------------------------------------
    def event(self, slug: str):
        return self.studio.event(slug)

    @staticmethod
    def root(ev) -> Path:
        return ev.root / "livetake"

    @staticmethod
    def clips_dir(ev) -> Path:
        return ev.video

    def final_path(self, ev) -> Path:
        return self.root(ev) / f"{ev.slug}-livetake.mp4"

    def _state_file(self, ev) -> Path:
        return self.root(ev) / "livetake.json"

    def load(self, ev) -> dict:
        try:
            st = json.loads(self._state_file(ev).read_text())
        except (FileNotFoundError, ValueError):
            st = {}
        st.setdefault("setup", {})
        st["setup"] = {**DEFAULT_SETUP, "title": ev.name, "end_line1": ev.client or "", **st["setup"]}
        st.setdefault("order", [])
        st.setdefault("clips", {})
        st.setdefault("preview", {})
        st.setdefault("final", {})
        st.setdefault("approved", None)
        st.setdefault("timings", [])
        return st

    def save(self, ev, st: dict) -> None:
        f = self._state_file(ev)
        f.parent.mkdir(parents=True, exist_ok=True)
        tmp = f.with_suffix(".tmp")
        tmp.write_text(json.dumps(st, indent=2, ensure_ascii=False))
        os.replace(tmp, f)

    def _timing(self, ev, kind: str, seconds: float, **extra) -> None:
        with self.lock:
            st = self.load(ev)
            st["timings"] = (st["timings"] + [{"kind": kind, "seconds": round(seconds, 1), "at": time.time(),
                                               **extra}])[-40:]
            self.save(ev, st)
        line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {kind} {seconds:.1f}s {json.dumps(extra)}\n"
        try:
            with open(self.root(ev) / "timings.log", "a") as fh:
                fh.write(line)
        except OSError:
            pass

    # clips -----------------------------------------------------------------------
    def _files(self, ev) -> list[Path]:
        d = self.clips_dir(ev)
        if not d.is_dir():
            return []
        return sorted((p for p in d.iterdir() if p.is_file() and not p.name.startswith(".")
                       and p.suffix.lower() in VIDEO_EXT), key=lambda p: natural_key(p.name))

    def _settled(self, ev, p: Path) -> bool:
        try:
            st = p.stat()
        except OSError:
            return False
        key, now = (ev.slug, p.name), time.time()
        size, since = self._seen.get(key, (-1, now))
        if size != st.st_size:
            self._seen[key] = (st.st_size, now)
            return False
        return now - since >= SETTLE

    @staticmethod
    def _fkey(p: Path) -> str:
        st = p.stat()
        return f"{st.st_size}-{int(st.st_mtime)}"

    def _meta_file(self, ev, name: str) -> Path:
        return self.root(ev) / "clips" / f"{name}.json"

    def _proxy(self, ev, name: str) -> Path:
        return self.root(ev) / "proxy" / f"{name}.mp4"

    def meta(self, ev, p: Path) -> dict | None:
        try:
            m = json.loads(self._meta_file(ev, p.name).read_text())
        except (FileNotFoundError, ValueError):
            return None
        try:
            if m.get("key") != self._fkey(p):
                return None
        except OSError:
            return None
        return m

    def prepare(self, ev, p: Path) -> dict:
        """Proxy (960 px, light H.264) + motion read of one clip. Cached by file size and date."""
        t0 = time.time()
        key = self._fkey(p)
        mf = self._meta_file(ev, p.name)
        mf.parent.mkdir(parents=True, exist_ok=True)
        try:
            info = probe(p)
            proxy = self._proxy(ev, p.name)
            proxy.parent.mkdir(parents=True, exist_ok=True)
            tmp = proxy.with_name(f".{proxy.stem}.{threading.get_ident()}.part.mp4")
            run_ffmpeg([tools.ffmpeg(), "-y", "-hide_banner", "-loglevel", "error", *_hw(), "-i", str(p), "-an",
                        "-vf", f"fps={FPS},scale={PROXY_EDGE}:{PROXY_EDGE}:force_original_aspect_ratio=decrease:"
                               f"force_divisible_by=2,format=yuv420p",
                        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "26", "-g", "15", "-threads", "3",
                        str(tmp)], nice=12)
            os.replace(tmp, proxy)
            r = subprocess.run(_nice(12) + [tools.ffmpeg(), "-hide_banner", "-loglevel", "error", "-i", str(proxy),
                                            "-vf", f"fps={MOTION_FPS},scale=48:27,format=gray", "-f", "rawvideo",
                                            "-"], capture_output=True)
            motion = [round(v, 2) for v in motion_series(r.stdout, 48, 27)] if r.returncode == 0 else []
            pd = tools.media_duration(proxy) or info["duration"]
            m = {**info, "duration": round(min(info["duration"], pd), 3), "name": p.name, "key": key,
                 "motion": motion, "mfps": MOTION_FPS, "mtime": p.stat().st_mtime, "ready": True,
                 "prepare_seconds": round(time.time() - t0, 1)}
        except (LiveTakeError, OSError, subprocess.SubprocessError) as exc:
            m = {"name": p.name, "key": key, "ready": False, "error": str(exc)[-300:]}
        mf.write_text(json.dumps(m))
        if m.get("ready"):
            self._timing(ev, "clip", time.time() - t0, clip=p.name, duration=m["duration"],
                         size=f"{m.get('width')}x{m.get('height')}", codec=m.get("codec"), pix_fmt=m.get("pix_fmt"))
        return m

    def clips(self, ev, st: dict | None = None) -> list[dict]:
        """Every clip in the folder, in LiveTake order, with its edits and whether it's ready."""
        st = st or self.load(ev)
        out = []
        for p in self._files(ev):
            m = self.meta(ev, p) or {}
            e = st["clips"].get(p.name, {})
            out.append({"name": p.name, "ready": bool(m.get("ready")), "error": m.get("error", ""),
                        "duration": m.get("duration", 0), "created": m.get("created", 0),
                        "mtime": m.get("mtime") or p.stat().st_mtime,
                        "width": m.get("width", 0), "height": m.get("height", 0), "codec": m.get("codec", ""),
                        "pix_fmt": m.get("pix_fmt", ""), "hlg": m.get("hlg", False),
                        "motion": m.get("motion", []), "mfps": m.get("mfps", MOTION_FPS),
                        "in": e.get("in"), "crop": e.get("crop", "center"), "removed": bool(e.get("removed"))})
        default = order_clips(out)
        rank = {n: i for i, n in enumerate([n for n in st["order"] if n in default] +
                                           [n for n in default if n not in st["order"]])}
        return sorted(out, key=lambda c: rank[c["name"]])

    # music / look ----------------------------------------------------------------
    def music_path(self, setup: dict) -> Path | None:
        name = setup.get("music") or ""
        if not name:
            return None
        p = self.studio.home / "assets" / Path(name).name
        return p if p.is_file() and p.suffix.lower() in MUSIC_EXT else None

    def beat(self, ev, setup: dict) -> tuple[float, float, str]:
        """(bpm, first beat, how) for the template's track; cached per track file."""
        music = self.music_path(setup)
        manual = float(setup.get("bpm") or 0)
        if not music:
            return (manual or DEFAULT_BPM), 0.0, "manual" if manual else "default"
        cache = self.root(ev) / "beats.json"
        try:
            data = json.loads(cache.read_text())
        except (FileNotFoundError, ValueError):
            data = {}
        k = f"{music.name}:{self._fkey(music)}"
        if k not in data:
            try:
                data[k] = list(read_beat(music))
            except LiveTakeError:
                data[k] = [DEFAULT_BPM, 0.0]
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_text(json.dumps(data))
        bpm, off = data[k]
        if manual:
            return manual, off % (60.0 / manual), "manual"
        return bpm, off, "track"

    def look(self, ev, setup: dict) -> dict:
        if not setup.get("use_look", True):
            return {"lut": None, "signature": None, "sig_mode": "none"}
        sig = None
        if ev.signature_mode == "frame":
            sig = ev.signature_portrait or None                    # a horizontal frame doesn't fit 9:16
        elif ev.signature_mode == "logo":
            sig = ev.signature or ev.signature_portrait
        return {"lut": ev.lut if ev.lut and ev.lut.is_file() else None,
                "signature": sig if sig and sig.is_file() else None,
                "sig_mode": ev.signature_mode if sig and sig.is_file() else "none",
                "logo_width": ev.logo_width, "logo_margin": ev.logo_margin}

    # plan ------------------------------------------------------------------------
    def current_plan(self, ev, st: dict | None = None) -> tuple[dict, list[dict], str]:
        st = st or self.load(ev)
        clips = self.clips(ev, st)
        active = [c for c in clips if not c["removed"] and c["ready"]]
        bpm, off, how = self.beat(ev, st["setup"])
        plan = make_plan(active, st["clips"], bpm, off)
        plan["beat_from"] = how
        lk = self.look(ev, st["setup"])
        setup = st["setup"]
        sig = json.dumps({"p": plan["segments"], "s": {k: setup.get(k) for k in DEFAULT_SETUP},
                          "m": self._fkey(self.music_path(setup)) if self.music_path(setup) else "",
                          "l": {k: str(v) for k, v in lk.items()}, "o": off}, sort_keys=True)
        return plan, clips, hashlib.sha1(sig.encode()).hexdigest()[:16]

    def _gfx(self, ev, setup: dict, size: tuple[int, int]) -> tuple[Path | None, Path]:
        W, H = size
        g = self.root(ev) / "gfx"
        title = None
        if str(setup.get("title") or "").strip():
            h = hashlib.sha1(f"{setup['title']}|{W}".encode()).hexdigest()[:10]
            title = g / f"title-{h}.png"
            if not title.exists():
                title_png(str(setup["title"]).strip(), title, W, H)
        img = self.studio.home / "assets" / Path(setup["end_card"]).name if setup.get("end_card") else None
        key = f"{setup.get('end_line1')}|{setup.get('end_line2')}|{W}|{img.name if img else ''}|" \
              f"{img.stat().st_mtime if img and img.is_file() else ''}"
        end = g / f"end-{hashlib.sha1(key.encode()).hexdigest()[:10]}.png"
        if not end.exists():
            end_png(str(setup.get("end_line1") or ""), str(setup.get("end_line2") or ""), end, W, H,
                    img if img and img.is_file() else None)
        return title, end

    def _render(self, ev, plan: dict, setup: dict, out: Path, final: bool) -> float:
        size = FINAL if final else PREVIEW
        files = {p.name: p for p in self._files(ev)}
        sources = {}
        for s in plan["segments"]:
            src = files.get(s["clip"]) if final else self._proxy(ev, s["clip"])
            if not src or not src.is_file():
                raise LiveTakeError(f"{s['clip']} is not in the clips folder anymore.")
            sources[s["clip"]] = src
        title, end = self._gfx(ev, setup, size)
        bpm, off, _ = self.beat(ev, setup)
        lk = self.look(ev, setup)
        out.parent.mkdir(parents=True, exist_ok=True)
        tmp = out.with_name(f".{out.stem}.part.mp4")
        t0 = time.time()
        cmd = render_cmd(plan, sources, tmp, size, final=final, title=title, end=end,
                         music=self.music_path(setup), music_start=off, lut=lk["lut"], signature=lk["signature"],
                         sig_mode=lk["sig_mode"], logo_width=lk.get("logo_width", 0.18),
                         logo_margin=lk.get("logo_margin", 0.03), hw=final)
        run_ffmpeg(cmd, nice=15 if final else 10)
        os.replace(tmp, out)
        return time.time() - t0

    # one light cycle ---------------------------------------------------------------
    def work_once(self, slug: str) -> bool:
        """Prepare the next clip that finished copying; when all are ready, rebuild the preview if the
        plan changed. Returns True if it did something (the loop then goes again at once)."""
        with self.lock:
            wl = self._work_locks.setdefault(slug, threading.Lock())
        if not wl.acquire(blocking=False):
            return False                                # another cycle is on this event already
        try:
            return self._work_once(slug)
        finally:
            wl.release()

    def _work_once(self, slug: str) -> bool:
        try:
            ev = self.event(slug)
        except Exception:
            self._watch.pop(slug, None)
            return False
        for p in self._files(ev):
            if self.meta(ev, p) is not None:
                continue
            if not self._settled(ev, p):
                continue
            self._busy[slug] = f"Preparing {p.name}"
            try:
                self.prepare(ev, p)
            finally:
                self._busy.pop(slug, None)
            return True
        with self.lock:
            st = self.load(ev)
            plan, clips, h = self.current_plan(ev, st)
        waiting = [c for c in clips if not c["ready"] and not c["error"] and not c["removed"]]
        if waiting or not plan["segments"]:
            return False
        pv = st["preview"]
        if pv.get("hash") == h and pv.get("status") in ("ready", "error"):
            return False
        self._busy[slug] = "Building the preview"
        try:
            secs = self._render(ev, plan, st["setup"], self.root(ev) / "preview.mp4", final=False)
            last = max((c["mtime"] for c in clips if c["ready"]), default=0)
            res = {"status": "ready", "hash": h, "seconds": round(secs, 1), "at": time.time(),
                   "total": plan["total"], "clips": len(plan["segments"])}
            self._timing(ev, "preview", secs, clips=len(plan["segments"]), total=plan["total"])
        except (LiveTakeError, OSError, subprocess.SubprocessError) as exc:
            res = {"status": "error", "hash": h, "error": str(exc)[-400:], "at": time.time()}
            last = 0
        finally:
            self._busy.pop(slug, None)
        with self.lock:
            st = self.load(ev)
            st["preview"] = res
            self.save(ev, st)
        if res["status"] == "ready" and last:
            log.info("LiveTake %s: preview ready %.1fs after the last clip arrived", slug, time.time() - last)
        return True

    # final -----------------------------------------------------------------------
    def render_final(self, slug: str) -> dict:
        with self.lock:
            fl = self._work_locks.setdefault(f"final:{slug}", threading.Lock())
        with fl:                                        # one export of an event at a time
            return self._render_final(slug)

    def _render_final(self, slug: str) -> dict:
        ev = self.event(slug)
        with self.lock:
            st = self.load(ev)
            ap = st.get("approved")
            if not ap or (st["final"].get("status") == "done" and st["final"].get("hash") == ap["hash"]):
                return st["final"]                      # nothing approved, or already exported
            st["final"] = {"status": "rendering", "hash": ap["hash"], "started": time.time()}
            self.save(ev, st)
        out = self.final_path(ev)
        try:
            secs = self._render(ev, ap["plan"], ap["setup"], out, final=True)
            got = tools.media_duration(out) or 0
            res = {"status": "done", "hash": ap["hash"], "seconds": round(secs, 1), "at": time.time(),
                   "file": str(out), "duration": round(got, 2), "mb": round(out.stat().st_size / 1024 / 1024, 1)}
            self._timing(ev, "final", secs, total=ap["plan"]["total"])
            (self.root(ev) / f"{ev.slug}-livetake.json").write_text(json.dumps(
                {"plan": ap["plan"], "setup": ap["setup"], "approved_at": ap["at"]}, indent=2, ensure_ascii=False))
        except (LiveTakeError, OSError, subprocess.SubprocessError) as exc:
            res = {"status": "error", "hash": ap["hash"], "error": str(exc)[-400:], "at": time.time()}
        with self.lock:
            st = self.load(ev)
            st["final"] = res
            self.save(ev, st)
        return res

    # what the screen calls ---------------------------------------------------------
    def info(self, slug: str) -> dict:
        ev = self.event(slug)
        self._watch[slug] = time.time()
        self.ensure_started()
        with self.lock:
            st = self.load(ev)
            plan, clips, h = self.current_plan(ev, st)
        bpm, off, how = self.beat(ev, st["setup"])
        ap = st.get("approved")
        assets = self.studio.assets()
        warn = list(plan["warnings"])
        if not self.music_path(st["setup"]):
            warn.append("No track yet: the preview is silent and cuts on 120 BPM. Add the licensed track in Setup.")
        if any(c.get("hlg") for c in clips):
            warn.append("Some clips are HLG: the colors will look flat with the event Look. Shoot standard "
                        "(no HLG / S-Log) for LiveTake, or turn the Look off.")
        lk = self.look(ev, st["setup"])
        return {
            "slug": ev.slug, "name": ev.name, "client": ev.client, "status": self.studio.status_of(ev),
            "setup": st["setup"], "templates": TEMPLATES, "music_files": assets.get("music", []),
            "png_files": assets.get("signature", []),
            "look": {"lut": lk["lut"].name if lk["lut"] else "", "signature": lk["signature"].name if lk["signature"] else "",
                     "mode": lk["sig_mode"], "name": ev.extra.get("app", {}).get("look_name", "")},
            "beat": {"bpm": round(bpm, 1), "offset": off, "from": how},
            "clips": [{k: v for k, v in c.items() if k != "motion"} for c in clips],
            "plan": plan, "hash": h, "busy": self._busy.get(slug, ""),
            "preview": st["preview"], "preview_current": st["preview"].get("hash") == h,
            "approved": bool(ap), "approved_current": bool(ap) and ap["hash"] == h,
            "approved_at": ap["at"] if ap else 0,
            "final": st["final"], "final_current": st["final"].get("hash") == h,
            "final_file": str(self.final_path(ev)), "clips_folder": str(self.clips_dir(ev)),
            "timings": st["timings"][-12:], "warnings": warn,
            "limits": {"max_total": MAX_TOTAL, "end_card": END_CARD, "min_seg": MIN_SEG, "max_seg": MAX_SEG},
        }

    def save_setup(self, slug: str, data: dict) -> dict:
        ev = self.event(slug)
        with self.lock:
            st = self.load(ev)
            s = st["setup"]
            if "template" in data and data["template"] not in TEMPLATES:
                raise LiveTakeError("Unknown template.")
            for k in ("template", "title", "end_line1", "end_line2"):
                if k in data:
                    s[k] = str(data[k] or "").strip()[:120]
            if "music" in data:
                name = Path(str(data["music"] or "")).name
                if name and not self.music_path({"music": name}):
                    raise LiveTakeError(f"Track not found: {name}")
                s["music"] = name
            if "end_card" in data:
                name = Path(str(data["end_card"] or "")).name
                if name and not (self.studio.home / "assets" / name).is_file():
                    raise LiveTakeError(f"Image not found: {name}")
                s["end_card"] = name
            if "bpm" in data:
                try:
                    bpm = float(data["bpm"] or 0)
                except (TypeError, ValueError):
                    raise LiveTakeError("BPM must be a number (or empty for automatic).") from None
                if bpm and not 60 <= bpm <= 200:
                    raise LiveTakeError("BPM between 60 and 200 (or empty for automatic).")
                s["bpm"] = bpm
            if "use_look" in data:
                s["use_look"] = bool(data["use_look"])
            self.save(ev, st)
        self._wake.set()
        return self.info(slug)

    def edit(self, slug: str, data: dict) -> dict:
        """{order: [names]} and/or {name, in (seconds or null = automatic), crop, removed}."""
        ev = self.event(slug)
        with self.lock:
            st = self.load(ev)
            names = {p.name for p in self._files(ev)}
            if "order" in data:
                order = data["order"]
                if not isinstance(order, list) or not all(isinstance(n, str) for n in order):
                    raise LiveTakeError("order must be a list of clip names")
                st["order"] = [n for n in order if n in names]
            if data.get("name"):
                name = str(data["name"])
                if name not in names:
                    raise LiveTakeError("That clip is not in the folder anymore.")
                e = st["clips"].setdefault(name, {})
                if "in" in data:
                    if data["in"] is None:
                        e.pop("in", None)
                    else:
                        try:
                            e["in"] = max(0.0, round(float(data["in"]), 2))
                        except (TypeError, ValueError):
                            raise LiveTakeError("in must be seconds") from None
                if "crop" in data:
                    if data["crop"] not in CROPS:
                        raise LiveTakeError("crop: left, center or right")
                    e["crop"] = data["crop"]
                if "removed" in data:
                    e["removed"] = bool(data["removed"])
            self.save(ev, st)
        self._wake.set()
        return self.info(slug)

    def approve(self, slug: str, hash_: str) -> dict:
        """Levi approves exactly what the preview shows; the final render is queued."""
        ev = self.event(slug)
        with self.lock:
            st = self.load(ev)
            plan, clips, h = self.current_plan(ev, st)
            if any(not c["ready"] and not c["error"] and not c["removed"] for c in clips):
                raise LiveTakeError("Wait: a clip is still being prepared.")
            if not plan["segments"]:
                raise LiveTakeError("No clips to export yet.")
            if hash_ != h or st["preview"].get("hash") != h or st["preview"].get("status") != "ready":
                raise LiveTakeError("The preview changed: watch the new one, then approve.")
            st["approved"] = {"hash": h, "at": time.time(), "plan": plan, "setup": dict(st["setup"])}
            st["final"] = {"status": "queued", "hash": h, "queued": time.time()}
            self.save(ev, st)
        with self._final_cv:
            if slug not in self._final_q:
                self._final_q.append(slug)
            self._final_cv.notify_all()
        self.ensure_started()
        return self.info(slug)

    def retry(self, slug: str) -> dict:
        """Try the preview (and a failed final) again."""
        ev = self.event(slug)
        with self.lock:
            st = self.load(ev)
            st["preview"] = {}
            for p in self._files(ev):
                m = self.meta(ev, p)
                if m and not m.get("ready"):
                    self._meta_file(ev, p.name).unlink(missing_ok=True)
            again = st["final"].get("status") == "error" and st.get("approved")
            if again:
                st["final"] = {"status": "queued", "hash": st["approved"]["hash"], "queued": time.time()}
            self.save(ev, st)
        if again:
            with self._final_cv:
                self._final_q.append(slug)
                self._final_cv.notify_all()
        self._wake.set()
        return self.info(slug)

    def add_clip(self, slug: str, name: str, stream, length: int) -> dict:
        """One file from the Add clips box, copied straight into the event's clips folder."""
        ev = self.event(slug)
        name = Path(str(name or "")).name
        ext = Path(name).suffix.lower()
        if ext not in VIDEO_EXT:
            raise LiveTakeError(f"{name}: only video clips (MP4, MOV, MXF).")
        if not 0 < length <= MAX_CLIP:
            raise LiveTakeError(f"{name}: empty or over {MAX_CLIP // 1024 ** 3} GB.")
        folder = self.clips_dir(ev)
        folder.mkdir(parents=True, exist_ok=True)
        stem = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(name).stem).strip("._") or "clip"
        dst, n = folder / f"{stem}{ext}", 2
        while dst.exists():
            if dst.stat().st_size == length:
                stream.read(length)  # same clip again: keep the one we have
                return {"name": dst.name, "duplicate": True}
            dst, n = folder / f"{stem}_{n}{ext}", n + 1
        tmp = folder / f".{dst.name}.part"
        left = length
        with open(tmp, "wb") as fh:
            while left:
                chunk = stream.read(min(left, 1024 * 1024))
                if not chunk:
                    break
                fh.write(chunk)
                left -= len(chunk)
        if left:
            tmp.unlink(missing_ok=True)
            raise LiveTakeError(f"{name}: the copy stopped halfway. Try again.")
        os.replace(tmp, dst)
        self._watch[slug] = time.time()
        self._wake.set()
        return {"name": dst.name}

    def add_music(self, name: str, data: bytes) -> str:
        name = Path(str(name or "")).name
        ext = Path(name).suffix.lower()
        if ext not in MUSIC_EXT:
            raise LiveTakeError("Drop the track as M4A, MP3, WAV or AAC.")
        if not data or len(data) > MAX_MUSIC:
            raise LiveTakeError("Track empty or over 60 MB.")
        assets = self.studio.home / "assets"
        stem = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(name).stem).strip("._") or "track"
        cand, n = f"{stem}{ext}", 2
        while (assets / cand).exists():
            if (assets / cand).read_bytes() == data:
                return cand
            cand, n = f"{stem}_{n}{ext}", n + 1
        tmp = assets / f".{cand}.part{ext}"
        tmp.write_bytes(data)
        if not tools.media_duration(tmp):
            tmp.unlink(missing_ok=True)
            raise LiveTakeError("That track can't be read.")
        os.replace(tmp, assets / cand)
        return cand

    def thumb(self, slug: str, name: str, at: float, crop: str) -> Path | None:
        """9:16 frame of a clip at `at` seconds with its crop (from the proxy: fast)."""
        ev = self.event(slug)
        proxy = self._proxy(ev, Path(name).name)
        if not proxy.is_file():
            return None
        crop = crop if crop in CROPS else "center"
        out = self.root(ev) / "thumbs" / f"{Path(name).name}-{round(at, 1)}-{crop}.jpg"
        if out.is_file():
            return out
        out.parent.mkdir(parents=True, exist_ok=True)
        tmp = out.with_name(f".{out.stem}.{threading.get_ident()}.jpg")
        r = subprocess.run([tools.ffmpeg(), "-y", "-hide_banner", "-loglevel", "error", "-ss", f"{max(0.0, at):.2f}",
                            "-i", str(proxy), "-frames:v", "1", "-vf",
                            f"scale=216:384:force_original_aspect_ratio=increase,crop=216:384:{CROP_X[crop]}:(ih-oh)/2",
                            "-q:v", "4", str(tmp)], capture_output=True)
        if r.returncode != 0 or not tmp.is_file():
            tmp.unlink(missing_ok=True)
            return None
        os.replace(tmp, out)
        return out

    def video(self, slug: str, which: str) -> Path | None:
        ev = self.event(slug)
        p = self.root(ev) / "preview.mp4" if which == "preview" else self.final_path(ev)
        return p if p.is_file() else None

    def open_folder(self, slug: str, which: str) -> dict:
        ev = self.event(slug)
        if which == "final":
            target = self.final_path(ev)
            args = ["open", "-R", str(target)] if target.is_file() else ["open", str(self.root(ev))]
            folder = str(target if target.is_file() else self.root(ev))
        else:
            self.clips_dir(ev).mkdir(parents=True, exist_ok=True)
            args, folder = ["open", str(self.clips_dir(ev))], str(self.clips_dir(ev))
        if platform.system() == "Darwin":
            subprocess.run(args, check=False)
            return {"opened": True, "folder": folder}
        return {"opened": False, "folder": folder}
