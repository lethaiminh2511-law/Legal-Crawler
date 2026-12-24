from __future__ import annotations

import logging
import os
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo

from .text import clean_text


VN_TZ = ZoneInfo("Asia/Ho_Chi_Minh")

DATETIME_FORMATS = [
    "%d/%m/%Y %H:%M:%S",
    "%d/%m/%Y %H:%M",
    "%d-%m-%Y %H:%M:%S",
    "%d-%m-%Y %H:%M",
    "%Y-%m-%dT%H:%M:%S%z",
    "%Y-%m-%dT%H:%M:%S.%f%z",
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%dT%H:%M:%S.%f",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%d/%m/%Y",
    "%d-%m-%Y",
    "%Y-%m-%d",
]


def try_parse_datetime(raw: Optional[Any]) -> Optional[datetime]:
    raw_text = clean_text(raw)
    if not raw_text:
        return None

    if raw_text.endswith("Z"):
        raw_text = raw_text[:-1] + "+0000"

    for fmt in DATETIME_FORMATS:
        try:
            parsed = datetime.strptime(raw_text, fmt)
        except ValueError:
            continue

        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=VN_TZ)
        return parsed.astimezone(VN_TZ)

    return None


def format_datetime(raw: Optional[Any]) -> Optional[str]:
    parsed = try_parse_datetime(raw)
    if not parsed:
        return None
    return parsed.strftime("%Y-%m-%d %H:%M")


_CLOCK = re.compile(r"(?<!\d)(?:[01]?\d|2[0-3]):[0-5]\d(?!\d)")
_DAY = r"\d{1,2}[/-]\d{1,2}[/-]\d{4}"


def explicit_timestamp(raw: object) -> str | None:
    """Read a publication field without inventing a clock for a bare date."""
    text = clean_text(raw)
    if not _CLOCK.search(text):
        return None
    parsed = format_datetime(text)
    if parsed:
        return parsed
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?:Z|[+-]\d{2}:?\d{2})?", text):
        return format_datetime(text[:16] + ":00" + text[16:])
    # Labels and weekday names are common in visible publication dates.
    match = re.search(rf"({_DAY})\s*[,|-]?\s+({_CLOCK.pattern})", text)
    if match:
        return format_datetime(f"{match[1]} {match[2]}")
    match = re.search(rf"({_CLOCK.pattern})(?::\d\d)?\s*[,|-]?\s+({_DAY})", text)
    return format_datetime(f"{match[2]} {match[1]}") if match else None


def html_publication_time(soup, selectors: str = "") -> str | None:
    """Look only at posting fields, never at dates in document titles or body text."""
    metadata = ('meta[property="article:published_time"], meta[itemprop="datePublished"], '
                'meta[name="pubdate"], meta[name="publishdate"], time[pubdate], time[itemprop="datePublished"]')
    for selector in filter(None, (metadata, selectors)):
        for node in soup.select(selector):
            if node.find_parent(["aside", "footer", "nav"]):
                continue
            value = explicit_timestamp(node.get("content") or node.get("datetime") or node.get_text(" "))
            if value:
                return value
    return None


def get_cutoff_datetime(days: Optional[int], now: Optional[datetime] = None) -> Optional[datetime]:
    if days is None:
        return None
    current = now or datetime.now(VN_TZ)
    if current.tzinfo is None:
        current = current.replace(tzinfo=VN_TZ)
    return current.astimezone(VN_TZ) - timedelta(days=days)


def is_within_days(
    published_at: Optional[str],
    days: Optional[int],
    now: Optional[datetime] = None,
) -> bool:
    if days is None:
        return True

    parsed = try_parse_datetime(published_at)
    if not parsed:
        return True

    cutoff = get_cutoff_datetime(days, now=now)
    return cutoff is None or parsed >= cutoff


def record_calendar_source() -> None:
    directory = os.getenv("LEGAL_CALENDAR_DISCOVERY")
    if directory and sys.argv:
        marker = Path(directory) / Path(sys.argv[0]).stem
        try:
            if not marker.exists():
                marker.parent.mkdir(parents=True, exist_ok=True)
                marker.touch()
        except OSError:
            logging.exception("Cannot register date-only feed %s", marker)


def publication_time(parsed: datetime, raw: object) -> str:
    """Preserve calendar dates without losing genuinely timed midnight posts."""
    if parsed.hour == parsed.minute == 0 and not isinstance(raw, (float, int, datetime)):
        text = str(raw or "").strip()
        if not _CLOCK.search(text) and not text.isdigit():
            record_calendar_source()
            return parsed.date().isoformat()
    return parsed.strftime("%Y-%m-%d %H:%M")
