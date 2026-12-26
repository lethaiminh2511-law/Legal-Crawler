from __future__ import annotations

import re
import unicodedata
from typing import Any


HTML_TAG_PATTERN = re.compile(r"<[^>]+>")


def clean_text(text: Any) -> str:
    if text is None:
        return ""

    normalized = str(text).replace("\xa0", " ")
    normalized = HTML_TAG_PATTERN.sub(" ", normalized)
    normalized = re.sub(r"\s+", " ", normalized)
    return normalized.strip()


def normalize_for_search(text: Any) -> str:
    return clean_text(text).lower()


def same_headline(title: str, value: str) -> bool:
    """CMS metadata may change case, spacing or the Unicode form of Vietnamese marks."""
    def key(text: str) -> str:
        return unicodedata.normalize("NFC", " ".join(text.split())).casefold().rstrip(".…").strip()

    return key(title) == key(value)
