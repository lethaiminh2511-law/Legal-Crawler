"""One scheduled check of the MOJ appraisal list, independent of the general digest."""
import json
import logging
import time
from datetime import datetime, timedelta
from pathlib import Path

import requests

from crawlers import moj
from whatsapp_sender import APPRAISAL_HISTORY, filter_items_by_window, send_appraisal_alerts


def poll_once(*, state_dir: Path = APPRAISAL_HISTORY.parent, now: datetime | None = None) -> None:
    now = now or datetime.now(moj.VN_TZ)
    state_dir.mkdir(parents=True, exist_ok=True)
    cache_file = state_dir / "moj_details.json"
    history = state_dir / APPRAISAL_HISTORY.name
    cache = {}
    if cache_file.is_file():
        try:
            saved = json.loads(cache_file.read_text(encoding="utf-8"))
            cutoff = (now - timedelta(hours=12)).timestamp()
            cache = {url: row for url, row in saved.items() if row["checked"] > cutoff}
        except (ValueError, AttributeError, KeyError, TypeError):
            logging.warning("Rebuilding the MOJ detail cache")

    # Initialize the seven-day baseline before switching to the first page.
    # main.py still scans the full window on its normal schedule.
    listings = moj.crawl_moj(
        prefixes=[moj.APPRAISAL_URL], days=moj.APPRAISAL_DAYS,
        max_pages_per_prefix=1 if history.exists() and cache_file.exists() else 20,
        max_articles=250, fetch_details=False, filter_relevant=False,
    )
    matches = []
    with requests.Session() as session:
        session.headers.update(moj.HEADERS)
        for listing in listings:
            url = listing["url"]
            cached = cache.get(url)
            if cached and cached.get("listing") == listing:
                article = moj.ParsedArticle(**cached["detail"])
            else:
                try:
                    html = moj.fetch_html(session, url)
                    article = moj.parse_article_detail(html, moj.ParsedArticle(**listing))
                except (requests.RequestException, ValueError) as exc:
                    logging.warning("Retry detail on next poll: %s (%s)", url, type(exc).__name__)
                    continue
                cache[url] = {
                    "checked": now.timestamp(), "listing": listing, "detail": moj.article_to_json_dict(article)
                }
                time.sleep(moj.POLITE_DELAY_SECONDS)
            if moj.is_relevant_article(article):
                matches.append(moj.article_to_json_dict(article))

    temp = cache_file.with_suffix(".tmp")
    temp.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
    temp.replace(cache_file)
    selected = filter_items_by_window(matches, "auto", now)
    # Use the same delivery history even on unchanged polls, to retry failed channels.
    send_appraisal_alerts(selected, history, now)
    logging.info("MOJ poll complete: %d recent listings, %d matches", len(listings), len(selected))


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
    poll_once()
