"""Hourly notice: "{N} new photos" + gallery link, by SMS through Quo (sms.py).

The app sends it by itself every hour while the event is live (only when there are new approved
photos in the gallery), plus "Send update now" on screen. `liveframe notify` does the same from the
terminal; with --dry-run it only shows the text.
"""
from __future__ import annotations

import time
from dataclasses import dataclass

from . import sms
from .config import Event
from .state import Ledger


@dataclass
class Notice:
    count: int
    message: str


def build(event: Event, ledger: Ledger, now: float | None = None) -> Notice | None:
    since = ledger.last_notice_at()
    n = ledger.sent_since(since)
    if n == 0:
        return None
    msg = event.notice_template.format(n=n, event=event.name, link=event.gallery_link)
    return Notice(n, msg)


def run(event: Event, dry_run: bool = False, now: float | None = None) -> Notice | None:
    ledger = Ledger(event.state_db)
    try:
        notice = build(event, ledger, now)
        if notice is None or dry_run:
            return notice
        mobiles = event.client_mobiles or [event.client_mobile]
        results = []
        for i, to in enumerate(mobiles):  # V2.5: every mobile of the event
            try:
                results.append((to, sms.send(to, notice.message)))
            except sms.SMSError:
                if i == len(mobiles) - 1 and not results:
                    raise  # nobody got it: nothing recorded
        ledger.record_notice(notice.count, notice.message, now)
    finally:
        ledger.close()
    for to, r in results:
        sms.log_entry(event.root / "sms.log", to, "update", r["status"], "", notice.count)
        with open(event.root / "notices.log", "a", encoding="utf-8") as fh:
            fh.write(f"{time.strftime('%Y-%m-%d %H:%M')}\t+{notice.count}\tSMS {to}\n")
    return notice
