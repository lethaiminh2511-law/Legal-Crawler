"""One scheduled check of the MOJ appraisal list, independent of the general digest."""
import json
import logging
import time
from datetime import datetime, timedelta
from pathlib import Path

import requests

from crawlers import moj
from crawlers.common.document_queue import enqueue_documents
from whatsapp_sender import APPRAISAL_HISTORY, parse_published_at, send_appraisal_alerts


def read_appraisals(session, previous, now):
    """Do not let the pinned cards at the top conceal a full page of new posts."""
    rows = {}
    first_day = now.date() - timedelta(days=moj.APPRAISAL_DAYS - 1)
    for page in range(1, 21):
        url = moj.get_listing_page_url(moj.APPRAISAL_URL, moj.APPRAISAL_URL, page)
        listings = moj.extract_listing_articles(moj.fetch_html(session, url), moj.APPRAISAL_URL)
        if not listings and page == 1:
            raise ValueError("No MOJ appraisal cards found on the first page")
        additions = [a for a in listings if a.url not in rows]
        if not additions:
            break
        rows.update((a.url, moj.article_to_json_dict(a)) for a in additions)
        if previous:
            # Four pinned documents plus ten ordinary results on the live site.
            if any(a.url in previous for a in additions[-10:]):
                break
            if len(additions) < 10:
                break
        elif all((parse_published_at(a.published_at) or now).date() < first_day for a in additions):
            break
        time.sleep(moj.POLITE_DELAY_SECONDS)
    return rows


def poll_once(*, state_dir: Path = APPRAISAL_HISTORY.parent, now: datetime | None = None) -> None:
    now = now or datetime.now(moj.VN_TZ)
    state_dir.mkdir(parents=True, exist_ok=True)
    cache_file = state_dir / "moj_details.json"
    history = state_dir / APPRAISAL_HISTORY.name
    snapshot = state_dir / "moj_list.json"
    previous = json.loads(snapshot.read_text(encoding="utf-8")) if snapshot.exists() else {}
    cache = {}
    if cache_file.is_file():
        try:
            saved = json.loads(cache_file.read_text(encoding="utf-8"))
            cutoff = (now - timedelta(hours=12)).timestamp()
            cache = {url: row for url, row in saved.items() if row["checked"] > cutoff}
        except (ValueError, AttributeError, KeyError, TypeError):
            logging.warning("Rebuilding the MOJ detail cache")

    matches = []
    stamp = int(now.timestamp())
    current = {url: row for url, row in previous.items() if stamp - row["seen"] < 30 * 86400}
    with requests.Session() as session:
        session.headers.update(moj.HEADERS)
        try:
            listings = read_appraisals(session, previous, now)
        except (requests.RequestException, ValueError):
            if history.exists():
                send_appraisal_alerts([], history, now, retry_missing=True)
            raise
        for url, listing in listings.items():
            prior = previous.get(url, {})
            posted = parse_published_at(listing.get("published_at"))
            baseline = not previous and (not posted or (now.date() - posted.date()).days >= moj.APPRAISAL_DAYS)
            # A new install must not blast last week's appraisal backlog when
            # the asynchronous reader runs after the first delivery baseline.
            scan_files = bool(previous) or bool(posted and posted.date() >= now.date())
            if prior:
                scan_files = prior.get("scan_files", bool(posted and posted.date() >= now.date()))
            current[url] = {"seen": stamp, "baseline": prior.get("baseline", baseline),
                            "scan_files": scan_files, "listing": listing}
        for url, record in current.items():
            if record["baseline"] or (url not in listings and not record.get("retry")):
                continue
            listing = record["listing"]
            cached = cache.get(url)
            if cached and not cached["detail"].get("download_urls") and stamp - cached["checked"] >= 300:
                cached = None
            if cached and cached.get("listing") == listing:
                article = moj.ParsedArticle(**cached["detail"])
            else:
                try:
                    html = moj.fetch_html(session, url)
                    article = moj.parse_article_detail(html, moj.ParsedArticle(**listing))
                except (requests.RequestException, ValueError) as exc:
                    record["retry"] = True
                    logging.warning("Retry detail on next poll: %s (%s)", url, type(exc).__name__)
                    continue
                cache[url] = {
                    "checked": now.timestamp(), "listing": listing, "detail": moj.article_to_json_dict(article)
                }
                time.sleep(moj.POLITE_DELAY_SECONDS)
            record.pop("retry", None)
            if moj.is_relevant_article(article):
                matches.append(moj.article_to_json_dict(article))
            elif record.get("scan_files"):
                enqueue_documents("moj-appraisals", moj.article_to_json_dict(article), state_dir, now)

    # The first successful scan establishes a baseline. Later arrivals can have
    # a posting date older than the date window used by the regular digest.
    send_appraisal_alerts(matches, history, now, retry_missing=True)
    for path, data in ((cache_file, cache), (snapshot, current)):
        temp = path.with_suffix(".tmp")
        temp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        temp.replace(path)
    logging.info("MOJ poll complete: %d listings, %d matches", len(listings), len(matches))


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
    poll_once()
