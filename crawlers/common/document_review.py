"""Prepare bounded, document-only evidence for an already eligible legal alert."""
import logging
from time import monotonic
from urllib.parse import unquote, urlsplit

import requests

from .document_download import download_document, normalize_attachment_url
from .document_text import FAILURES, MAX_PASSAGES, document_order, scan_document
from .priority import PRIORITY, is_source_item, is_vib_draft
from .tracking import is_calendar_url

MAX_LINKS = 5
REVIEW_SECONDS = 30
MAX_INPUT_BYTES = 16000


def review_links(item: dict) -> list[str]:
    """Fast polls and scheduled digests may use different fields for the same links."""
    urls = (item.get("download_urls") or []) + (item.get("attachment_urls") or [])
    if not urls:
        return []
    url = item["url"]
    if not (is_source_item("moj-appraisals", item) or is_vib_draft(item)
            or (is_calendar_url(url) and any(is_source_item(name, item) for name in PRIORITY))):
        return []
    links = dict.fromkeys(link for raw in urls if (link := normalize_attachment_url(raw, url)))
    return sorted(links, key=lambda link: document_order(unquote(urlsplit(link).path.rsplit("/", 1)[-1])))


def read_passages(links: list[str]) -> list[tuple[str, str]]:
    """One time budget per alert. A failed transfer must not mask a readable sibling."""
    deadline = monotonic() + REVIEW_SECONDS
    passages = []
    seen = set()
    # The crawler also lists spreadsheets for download, but these readers cannot parse them.
    readable = [link for link in links if not urlsplit(link).path.lower().endswith((".xls", ".xlsx"))]
    for link in readable[:MAX_LINKS]:
        if monotonic() >= deadline:
            break
        try:
            data, name = download_document(link, deadline=deadline)
            result = scan_document(data, name, review=True, deadline=deadline)
            if result["errors"] or not result["passages"]:
                logging.warning("Incomplete or unreadable AI attachment on %s", urlsplit(link).hostname)
            for filename, text in result["passages"]:
                if text not in seen:
                    passages.append((filename, text))
                    seen.add(text)
                    if len(passages) >= MAX_PASSAGES:
                        return passages
        except (*FAILURES, requests.RequestException) as exc:
            logging.warning("AI attachment unavailable on %s (%s)", urlsplit(link).hostname, type(exc).__name__)
    return passages


def review_input(title: str, passages: list[tuple[str, str]]) -> tuple[str, str]:
    """Preserve boundaries for quote validation. File names belong only in local reports."""
    parts = [" ".join(title[:500].split())]
    remaining = MAX_INPUT_BYTES - len(parts[0].encode())
    names = []
    shortened = False
    for i, (name, text) in enumerate(passages):
        # Reserve a fair share for each remaining excerpt, with extra space for the main text.
        count = len(passages) - i
        limit = remaining // min(2, count) if not i else remaining // count
        value = " ".join(text.split()).encode()
        shortened |= len(value) > limit - 2
        fragment = value[:limit - 2].decode(errors="ignore")
        parts.append(fragment)
        remaining -= len(fragment.encode()) + 2
        names.append(name[:200])
    scope = "attachment excerpt: " + " | ".join(dict.fromkeys(names))
    if shortened:
        scope += " (truncated)"
    return "\n\n".join(parts), scope
