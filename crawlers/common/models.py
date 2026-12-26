from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional


@dataclass
class ParsedArticle:
    title: str
    url: str
    source: str
    published_at: Optional[str]
    summary_raw: str
    # Some sites expose only an issue date, a deadline or a modification time.
    # Keep published_at for scheduling, and track the actual posting time separately.
    publication_time_known: bool | None = field(default=None, kw_only=True)
    source_published_at: str | None = field(default=None, kw_only=True)
    download_urls: list[str] = field(default_factory=list, kw_only=True)

    def posting_time(self) -> str | None:
        if self.source_published_at:
            return self.source_published_at
        if self.publication_time_known is False or ":" not in (self.published_at or ""):
            return None
        if self.publication_time_known is None and self.published_at.endswith(" 00:00"):
            return None  # Older document listings padded dates to midnight.
        return self.published_at


def article_to_json_dict(article: ParsedArticle) -> dict[str, str | bool | list[str] | None]:
    row: dict[str, str | bool | list[str] | None] = {
        "title": article.title,
        "url": article.url,
        "source": article.source,
        "published_at": article.published_at,
        "summary_raw": article.summary_raw,
    }
    # Only emit overrides for ambiguous or substituted times. Ordinary timestamps
    # and calendar-only strings keep their original feed shape.
    if article.source_published_at and article.source_published_at != article.published_at:
        row["source_published_at"] = article.source_published_at
        row["publication_time_known"] = True
    elif article.publication_time_known is not None and ":" in (article.published_at or ""):
        if not article.publication_time_known or article.published_at.endswith(" 00:00"):
            row["publication_time_known"] = article.publication_time_known
    if article.download_urls:
        row["download_urls"] = article.download_urls
    return row
