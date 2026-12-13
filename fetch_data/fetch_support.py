"""Shared entry point and helpers for the fetch_*.py scrapers."""
from __future__ import annotations

import asyncio
import io
import sys
import time
import traceback
from datetime import datetime
from pathlib import Path
from typing import Awaitable, Callable
from xml.etree import ElementTree as ET

import ha_notify

DIAG_RETENTION_DAYS = 14


def prune_diag(diag_dir: Path, days: int = DIAG_RETENTION_DAYS) -> None:
    """Delete diagnostics older than `days`. They pile up on a persistent disk."""
    if not diag_dir.is_dir():
        return
    cutoff = time.time() - days * 86400
    for f in diag_dir.iterdir():
        try:
            if f.is_file() and f.stat().st_mtime < cutoff:
                f.unlink()
        except OSError:
            pass


def latest_reading(xml_bytes: bytes) -> str:
    """Describe the newest IntervalReading start in a GreenButton XML.

    Logged on every run so the journal shows how far behind the portal is,
    which is what the timer's run time is tuned against.
    """
    newest: int | None = None
    try:
        for _, el in ET.iterparse(io.BytesIO(xml_bytes), events=("end",)):
            if el.tag.rsplit("}", 1)[-1] != "IntervalReading":
                continue
            for sub in el.iter():
                if sub.tag.rsplit("}", 1)[-1] == "start" and sub.text and sub.text.strip().isdigit():
                    ts = int(sub.text.strip())
                    if newest is None or ts > newest:
                        newest = ts
                    break
            el.clear()
    except ET.ParseError as err:
        return f"unparseable XML ({err})"
    if newest is None:
        return "no interval readings"
    dt = datetime.fromtimestamp(newest).astimezone()
    age_h = (time.time() - newest) / 3600
    return f"{dt:%Y-%m-%d %H:%M %Z} ({age_h:.0f} h ago)"


def run_main(source: str, run: Callable[[], Awaitable[None]], diag_dir: Path) -> int:
    """Run a scraper; on any failure print it, raise an HA notification, exit 1.

    `run` signals failure by raising. On success, any earlier failure
    notification for this source is dismissed.
    """
    prune_diag(diag_dir)
    try:
        asyncio.run(run())
    except Exception as err:  # noqa: BLE001
        traceback.print_exc()
        print(f"FAILED: {err}", file=sys.stderr)
        ha_notify.notify_failure(source, err)
        return 1
    ha_notify.notify_success(source)
    return 0
