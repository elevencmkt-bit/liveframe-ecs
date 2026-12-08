"""Event configuration (one TOML file per event)."""
from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

CURATION_MODES = ("review", "all", "flagged")
SIGNATURE_MODES = ("frame", "logo", "none")
PUBLISH_BACKENDS = ("hub", "folder", "rclone")
DEFAULT_HUB_URL = "https://hub.elevencreativestudio.com"
DEFAULT_NOTICE = ("📸 {n} new photos from {event} are live: {link} — Eleven Creative Studio. "
                  "Reply STOP to opt out.")


class ConfigError(ValueError):
    pass


@dataclass
class Event:
    slug: str
    name: str
    root: Path                      # working folder of this event (incoming/ready/sent/...)
    lut: Path | None = None
    signature: Path | None = None
    signature_portrait: Path | None = None
    signature_mode: str = "frame"   # frame = full-size PNG on top; logo = corner mark
    logo_width: float = 0.18        # logo width as a fraction of the image width
    logo_margin: float = 0.03
    logo_corner: str = "bottom-right"
    long_edge: int = 2048
    jpeg_quality: int = 90
    curation: str = "review"        # review (Levi approves each photo) | all | flagged (in-camera rating)
    min_rating: int = 1
    client: str = ""
    publish_backend: str = "folder"  # hub (Hub gallery, V2) | folder / rclone (Drive, V1 fallback)
    publish_target: str = ""        # folder path (Drive for desktop) or rclone remote:path
    hub_url: str = DEFAULT_HUB_URL
    hub_key_ref: str = ""           # name of the gallery key in the Keychain (never the key itself)
    gallery_link: str = ""
    client_mobile: str = ""         # client's mobile for the SMS notices, E.164 (+14075550123)
    notice_template: str = DEFAULT_NOTICE
    client_email: str = ""          # V2.2.3: client's email for the same notices (sent by the Hub)
    notice_channel: str = "sms"     # how the client gets the notices: sms | email | both
    # V2.5: more than one person can get the gallery link and the notices (client_mobile / client_email
    # stay the first of each, for old screens and the CLI)
    client_mobiles: list = field(default_factory=list)
    client_emails: list = field(default_factory=list)
    extra: dict = field(default_factory=dict)

    # folders -----------------------------------------------------------
    @property
    def incoming(self) -> Path: return self.root / "incoming"
    @property
    def originals(self) -> Path: return self.root / "originals"
    @property
    def ready(self) -> Path: return self.root / "ready"
    @property
    def sent(self) -> Path: return self.root / "sent"
    @property
    def skipped(self) -> Path: return self.root / "skipped"
    @property
    def failed(self) -> Path: return self.root / "failed"
    @property
    def video(self) -> Path: return self.root / "video"
    # review mode: treated photos wait in review/; Levi drags them to approved/ or rejected/
    @property
    def review(self) -> Path: return self.root / "review"
    @property
    def approved(self) -> Path: return self.root / "approved"
    @property
    def rejected(self) -> Path: return self.root / "rejected"
    @property
    def state_db(self) -> Path: return self.root / "state.sqlite"

    def ensure_dirs(self) -> None:
        for d in (self.incoming, self.originals, self.ready, self.sent,
                  self.skipped, self.failed, self.video):
            d.mkdir(parents=True, exist_ok=True)
        if self.curation == "review":
            for d in (self.review, self.approved, self.rejected):
                d.mkdir(parents=True, exist_ok=True)


def _path(base: Path, value: str | None) -> Path | None:
    if not value:
        return None
    p = Path(value).expanduser()
    return p if p.is_absolute() else (base / p).resolve()


def load_event(config_file: str | Path) -> Event:
    config_file = Path(config_file).expanduser().resolve()
    with open(config_file, "rb") as fh:
        raw = tomllib.load(fh)
    base = config_file.parent
    ev = raw.get("event", {})
    tr = raw.get("treatment", {})
    pub = raw.get("publish", {})
    ntf = raw.get("notice", {})

    name = ev.get("name") or ""
    slug = ev.get("slug") or re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    if not slug:
        raise ConfigError("event.name or event.slug is required")
    root = _path(base, ev.get("root")) or (base / "work" / slug)

    event = Event(
        slug=slug, name=name or slug, root=root,
        lut=_path(base, tr.get("lut")),
        signature=_path(base, tr.get("signature")),
        signature_portrait=_path(base, tr.get("signature_portrait")),
        signature_mode=tr.get("signature_mode", "frame"),
        logo_width=float(tr.get("logo_width", 0.18)),
        logo_margin=float(tr.get("logo_margin", 0.03)),
        logo_corner=tr.get("logo_corner", "bottom-right"),
        long_edge=int(tr.get("long_edge", 2048)),
        jpeg_quality=int(tr.get("jpeg_quality", 90)),
        curation=ev.get("curation", "review"),
        client=str(ev.get("client", "")),
        min_rating=int(ev.get("min_rating", 1)),
        publish_backend=pub.get("backend", "folder"),
        publish_target=str(pub.get("target", "")),
        hub_url=str(pub.get("hub_url", DEFAULT_HUB_URL)).rstrip("/"),
        hub_key_ref=str(pub.get("hub_key_ref", "") or slug),
        gallery_link=pub.get("gallery_link", ""),
        # client_whatsapp: events saved before v2.1 (the number is the same mobile)
        client_mobile=normalize_mobile(ntf.get("client_mobile") or ntf.get("client_whatsapp") or ""),
        notice_template=_notice_template(ntf.get("template")),
        client_email=normalize_email(ntf.get("client_email") or ""),
        notice_channel=ntf.get("channel") if ntf.get("channel") in CHANNELS else "sms",
        extra=raw,
    )
    mobiles = normalize_list(ntf.get("client_mobiles"), normalize_mobile)
    emails = normalize_list(ntf.get("client_emails"), normalize_email)
    event.client_mobiles = mobiles or ([event.client_mobile] if event.client_mobile else [])
    event.client_emails = emails or ([event.client_email] if event.client_email else [])
    event.client_mobile = event.client_mobiles[0] if event.client_mobiles else ""
    event.client_email = event.client_emails[0] if event.client_emails else ""
    validate(event)
    return event


def normalize_mobile(value: str) -> str:
    """Phone as E.164 (+14075550123). US numbers may come without the 1. '' when empty or invalid."""
    digits = re.sub(r"\D", "", str(value or ""))
    if len(digits) == 10:
        digits = "1" + digits
    return "+" + digits if 11 <= len(digits) <= 15 else ""


CHANNELS = ("sms", "email", "both")
EMAIL_RE = re.compile(r"[^\s@<>()\",;:]+@[^\s@<>()\",;:]+\.[A-Za-z]{2,}")


def normalize_email(value: str) -> str:
    """Trimmed email, or '' when empty or not an email address."""
    v = str(value or "").strip()
    return v if len(v) <= 200 and EMAIL_RE.fullmatch(v) else ""


MAX_RECIPIENTS = 10


def split_list(value) -> list[str]:
    """A list, or one text with several entries (commas, semicolons or new lines) → the entries."""
    if isinstance(value, (list, tuple)):
        items = [str(v) for v in value]
    else:
        items = re.split(r"[,;\n]+", str(value or ""))
    return [i.strip() for i in items if i and i.strip()]


def normalize_list(value, norm) -> list[str]:
    """Valid, normalized and without repeats (first one kept), in the order given."""
    out = []
    for item in split_list(value):
        v = norm(item)
        if v and v.lower() not in {o.lower() for o in out}:
            out.append(v)
    return out[:MAX_RECIPIENTS]


def _notice_template(value: str | None) -> str:
    # The V1 WhatsApp text is replaced by the SMS text (with opt-out) for old event files.
    if not value or value.startswith("📸 +{n} new photos from {event} are live in your gallery"):
        return DEFAULT_NOTICE
    return value


def validate(e: Event) -> None:
    if e.curation not in CURATION_MODES:
        raise ConfigError(f"curation must be one of {CURATION_MODES}")
    if e.signature_mode not in SIGNATURE_MODES:
        raise ConfigError(f"signature_mode must be one of {SIGNATURE_MODES}")
    if e.publish_backend not in PUBLISH_BACKENDS:
        raise ConfigError(f"publish.backend must be one of {PUBLISH_BACKENDS}")
    if e.publish_backend == "hub":
        if not e.hub_url.startswith(("https://", "http://127.0.0.1", "http://localhost")):
            raise ConfigError("publish.hub_url must be https")
    elif not e.publish_target:
        raise ConfigError("publish.target is required")
    if e.logo_corner not in ("top-left", "top-right", "bottom-left", "bottom-right"):
        raise ConfigError("logo_corner must be top-left/top-right/bottom-left/bottom-right")
    for p in (e.lut, e.signature, e.signature_portrait):
        if p is not None and not p.exists():
            raise ConfigError(f"file not found: {p}")
    if e.long_edge < 256:
        raise ConfigError("long_edge too small")
