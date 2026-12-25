"""Poll calendar-only listings independently of the timed digest and MOJ appraisal job."""
from __future__ import annotations

import argparse
import json
import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from importlib import import_module
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import requests
from bs4 import BeautifulSoup

import whatsapp_sender as sender
from crawlers import bocongan as ca, bocongthuong as ct, bokhcn as mst, bvhttdl as vh
from crawlers import duthaoonline as assembly, moj, ubndhn as hn, vbcp, vibonline
from crawlers.common.dates import VN_TZ, format_datetime
from crawlers.common.document_download import attachment_links as downloads
from crawlers.common.document_queue import enqueue_documents
from crawlers.common.document_review import read_passages, review_links
from crawlers.common.priority import PRIORITY
from crawlers.common.http import fetch_html
from crawlers.common.text import clean_text
from crawlers.common.tracking import document_key, is_calendar_item

PAGES = {
    **PRIORITY,
    "moj-orders": moj.DEFAULT_PREFIXES[0], "moj-news": moj.DEFAULT_PREFIXES[1],
    "hn-laws": hn.DEFAULT_CATEGORY_URLS[1], "hn-orders": hn.DEFAULT_CATEGORY_URLS[2],
}
STATE = sender.APPRAISAL_HISTORY.parent


def mst_list(html: str) -> list[dict]:
    """Read visible document titles, not 'Xem chi tiết' or dates in headings."""
    soup = BeautifulSoup(html, "html.parser")
    found = {}
    for link in soup.select('.row a[href*="/van-ban-phap-luat/"]'):
        url = urljoin(mst.BASE_SITE_URL, link["href"]).split("?")[0].split("#")[0]
        if urlsplit(url).hostname != "mst.gov.vn" or not mst.LEGAL_DOCUMENT_URL_PATTERN.fullmatch(urlsplit(url).path):
            continue
        row = link.find_parent(class_="row")
        title_node = row.select_one(".nd .name") or row.select_one(".nd")
        if not title_node:
            continue
        title = clean_text(title_node.get_text(" ", strip=True)).removesuffix("Xem chi tiết").strip()
        date = row.select_one(".nbh, .nd .time")
        match = mst.DATE_PATTERN.search(date.get_text(" ", strip=True)) if date else None
        code = row.select_one(".sh")
        if title:
            found[url] = dict(url=url, title=title, summary_raw=title, source=mst.SOURCE_NAME,
                              code=clean_text(code.get_text(" ")) if code else "",
                              published_at=format_datetime(match[1]) if match else None,
                              publication_time_known=False)
    return list(found.values())


def get_listing(name: str, session: requests.Session, page=1, paging=None) -> list[dict]:
    url = PAGES[name]
    if name == "ca-drafts":
        # Do not prefilter by consultation date: late uploads may start earlier.
        response = session.get(ca.API_DRAFT_DOCUMENT_URL, params={"page": page-1, "size": 50, "resType": 1}, timeout=20)
        response.raise_for_status()
        return [ca.article_to_json_dict(ca.parse_article_record(r, ca.DRAFT_DOCUMENT_CATEGORY_ID))
                for r in ca.extract_items(response.json())]
    if name == "vib":
        if page > 1:
            html = vibonline.fetch_html(session, vibonline.LISTING_URL_TEMPLATE.format(page=page), verify_ssl=True)
            return [vibonline.article_to_json_dict(a) for a in vibonline.extract_listing_articles(html)]
        return [vibonline.article_to_json_dict(a) for a in vibonline.first_page(session, verify_ssl=True)]
    if name.startswith("moj-"):
        if page > 1:
            url = paging["next"]
            if not url:
                return []
    if page > 1 and name.startswith(("cp", "hn-")):
        html = vbcp.fetch_postback_page(session, url, paging["html"], f"Page${page}")
    elif page > 1 and name.startswith("mst-"):
        ids = {"mst-orders": ("101",), "mst-laws": ("100",), "mst-drafts": ("3", "2")}[name]
        return [r for i in ids for r in mst_list(fetch_html(session, mst.build_timeline_page_url(i, page), timeout=15))]
    elif page > 1 and name == "ct-laws":
        html = ct.fetch_listing_page(session, page, 12, listing_source=ct.LEGAL_DOCUMENT_LISTING_SOURCE)
    else:
        if page > 1 and name.startswith("vh-"):
            url = vh.build_listing_page_url(url.rsplit("/", 1)[-1], page)
        if name == "ct-drafts":
            url = ct.build_draft_listing_page_url(page)
        if name.startswith("moj-"):
            url = moj.get_listing_page_url(PAGES[name], url, page)
        try:
            html = fetch_html(session, url, timeout=15)
        except requests.RequestException:
            if name != "ct-laws":
                raise
            html = ct.fetch_listing_page(session, 1, 12, listing_source=ct.LEGAL_DOCUMENT_LISTING_SOURCE)
    if paging is not None:
        if name.startswith(("cp", "hn-")):
            paging["html"] = html
        if name.startswith("moj-"):
            paging["next"] = moj.extract_next_listing_url(html, url, page)
    if name.startswith("mst-"):
        return mst_list(html)
    if name.startswith("cp"):
        return [vbcp.document_to_json_dict(a) for a in vbcp.parse_list_documents(html, url)]
    if name.startswith("vh-"):
        section = PAGES[name].rsplit("/", 1)[-1]
        return [vh.article_to_json_dict(a) for a in vh.extract_listing_articles(html, PAGES[name], section)]
    if name.startswith("ct-"):
        parse = ct.extract_draft_listing_articles if name == "ct-drafts" else ct.extract_listing_articles
        records = parse(html)
        if not records and name == "ct-laws" and page == 1:
            records = parse(ct.fetch_listing_page(session, 1, 12, listing_source=ct.LEGAL_DOCUMENT_LISTING_SOURCE))
        return [ct.article_to_json_dict(a) for a in records]
    if name.startswith("hn-"):
        return [hn.article_to_json_dict(a) for a in hn.extract_listing_articles(html, url)]
    if name.startswith("moj-"):
        return [moj.article_to_json_dict(a) for a in moj.extract_listing_articles(html, PAGES[name])]
    raise ValueError(name)


def enrich_row(name: str, session: requests.Session, row: dict) -> dict:
    url = row["url"]
    parsed = urlsplit(url)
    if (parsed.scheme not in {"http", "https"}
            or (parsed.hostname or "").removeprefix("www.") != urlsplit(PAGES[name]).hostname):
        raise ValueError("Unexpected detail host")
    if name.startswith("cp") and row.get("attachment_urls") != []:
        return row
    html = fetch_html(session, url, timeout=15)
    if name.startswith("cp"):
        fields = vbcp.enrich_listing_row(row, html)
    elif name.startswith("mst-"):
        fields = mst.legal_article_to_json_dict(mst.parse_article(html, url))
        fields["title"] = row["title"]
    elif name.startswith("vh-"):
        fields = vh.article_to_json_dict(vh.enrich_article_from_detail(vh.ParsedBvhttdlArticle(**row), html))
        if fields["summary_raw"].startswith("Cổng thông tin điện tử Bộ Văn"):
            fields["summary_raw"] = row["title"]
    elif name.startswith("ct-"):
        fields = ct.article_to_json_dict(ct.parse_article_detail(html, ct.ParsedArticle(**row)))
    elif name == "vib":
        detail = vibonline.parse_article_detail(html, vibonline.ParsedArticle(**row))
        detail.published_at = row["published_at"]  # Keep the listing date for discovery.
        fields = vibonline.article_to_json_dict(detail)
        if fields.get("attachment_count") and not fields.get("download_urls"):
            raise ValueError("VIB detail shows files but contains no readable download links")
    elif name.startswith("moj-"):
        fields = moj.article_to_json_dict(moj.parse_article_detail(html, moj.ParsedArticle(**row)))
    else:
        return row
    result = {**row, **{k: v for k, v in fields.items() if v}}
    if fields.get("published_at") or fields.get("source_published_at"):
        # Replace precision together with the date, including an explicit False.
        for key in ("publication_time_known", "source_published_at"):
            if key in fields:
                result[key] = fields[key]
            else:
                result.pop(key, None)
    # Never lose a topic already visible on the listing when a site returns
    # boilerplate, a shorter heading, or an unrelated meta description.
    if sender.matches_feed_topic(row) and not sender.matches_feed_topic(result):
        result.update(title=row["title"], summary_raw=row.get("summary_raw", ""))
    return result


def process(name, rows, state_dir, now, enrich=None, *, anchor=None):
    """The first successful listing is the baseline. Later new IDs win over issue dates."""
    folder = state_dir / "date_lists"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{name}.json"
    saved = {}
    if path.exists():
        saved = json.loads(path.read_text(encoding="utf-8"))
    previous = saved.get("records", {})
    stamp = int(now.timestamp())
    current = {k: v for k, v in previous.items() if stamp - v["seen"] < 30 * 86400}
    matches = []
    candidates = {document_key(r): r for r in rows if is_calendar_item(r) or name == "vib"}
    for key, old in current.items():
        if old.get("retry"):
            candidates.setdefault(key, old["listing"])
    for key, row in candidates.items():
        if not row.get("title") or sender.is_appraisal(row):
            continue
        old = previous.get(key, {})
        posted = sender.parse_published_at(row.get("published_at") or "")
        initial_old = not saved and (not posted or posted.date() < now.date())
        entry = {"listing": row, "seen": stamp, "baseline": old.get("baseline", initial_old)}
        current[key] = entry
        if entry["baseline"]:
            continue
        article = row
        if enrich and not (name.startswith("cp") and row.get("attachment_urls")):
            # Check back sooner if a ministry published the card before its files.
            detail = old.get("detail", {})
            waiting = name in PRIORITY and not (detail.get("download_urls") or detail.get("attachment_urls"))
            ttl = 900 if waiting else 43200
            if old.get("listing") == row and old.get("detail") and stamp - old["checked"] < ttl:
                article = old["detail"]
                entry.update(detail=article, checked=old["checked"])
            else:
                try:
                    article = enrich(row)
                    entry.update(detail=article, checked=stamp)
                except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
                    entry["retry"] = True
                    entry["seen"] = old.get("seen", stamp)
                    logging.warning("%s detail will retry: %s (%s)", name, row["url"], type(exc).__name__)
                time.sleep(0.4)
        # A brief detail outage must not use up the only delivery before the
        # files arrive. Give it one more poll, then preserve the ordinary fallback.
        if (name in PRIORITY and entry.get("retry") and not old.get("retry")
                and os.getenv("LEGAL_AI_ENABLED") == "1"
                and not (article.get("download_urls") or article.get("attachment_urls"))):
            continue
        if sender.matches_feed_topic(article):
            # Timed VIB posts keep their normal digest. File-only discoveries
            # go to the shared delivery history when extraction finishes.
            if is_calendar_item(article):
                matches.append(article)
        elif name in PRIORITY:
            enqueue_documents(name, article, state_dir, now)
    sender.send_calendar_alerts(matches, state_dir, now, discovered=True)
    temp = path.with_suffix(".tmp")
    data = {"updated": stamp, "records": current, "anchor": anchor}
    temp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    temp.replace(path)
    logging.info("%s: %d rows, %d topic matches", name, len(rows), len(matches))
    return len(matches)


def catch_up(name, rows, state_dir, now, enrich, fetch_next):
    """Follow a full page turnover back to the previous head, even after a failed attempt."""
    first = [document_key(r) for r in rows if is_calendar_item(r) or name == "vib"]
    path = state_dir / "date_lists" / f"{name}.json"
    saved = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    previous = set(saved.get("anchor") or saved.get("records", {}))
    # One of the two MST draft columns can turn over independently.
    batches = [first[:10], first[10:]] if name == "mst-drafts" else [first]
    missing = {i for i, b in enumerate(batches) if len(b) >= 5 and previous.isdisjoint(b)}
    if previous and missing:
        seen = set(first)
        try:
            for page in range(2, 11):
                time.sleep(0.5)
                more = fetch_next(page)
                parts = [more[:9], more[9:]] if name == "mst-drafts" else [more]
                before = len(seen)
                for i in list(missing):
                    for row in parts[i]:
                        key = document_key(row)
                        if key in previous:
                            missing.remove(i)
                            break
                        if key not in seen:
                            rows.append(row)
                            seen.add(key)
                if not missing:
                    break
                if len(seen) == before:
                    logging.warning("%s: no more documents at page %s", name, page)
                    break
            else:
                logging.warning("%s: pagination limit reached before finding previous first page", name)
        except Exception:
            # Deliver the reachable pages, but keep the old boundary for the next attempt.
            process(name, rows, state_dir, now, enrich, anchor=sorted(previous))
            raise
    process(name, rows, state_dir, now, enrich, anchor=first)


def check_document(name, session, rows):
    """Sample one attachment without touching AI, alert history or the delivery queues."""
    for row in rows[:3]:
        article = row if name == "ca-drafts" else enrich_row(name, session, row)
        links = review_links(article)
        if not links:
            continue
        passages = read_passages(links[:1])
        if not passages:
            raise ValueError("No readable text in sampled attachment")
        logging.info("CHECK %s: %d links, sampled 1 file, %d characters extracted",
                     name, len(links), sum(len(text) for _, text in passages))
        return
    raise ValueError("No attachment found in first three listings")


def poll_page(name, state_dir, now, check=False, *, check_documents=False):
    check = check or check_documents
    with requests.Session() as session:
        session.headers.update({"Accept-Language": "vi,en;q=0.7", "User-Agent": moj.HEADERS["user-agent"]})
        paging = {}
        rows = get_listing(name, session) if check else get_listing(name, session, paging=paging)
        if not rows or not any(r.get("url") and r.get("title") for r in rows):
            raise ValueError(f"No valid rows on {name}")
        if not any(r.get("published_at") for r in rows):
            logging.warning("%s: no readable dates on listing", name)
            if check:
                raise ValueError("No readable dates")
        if check:
            if check_documents:
                check_document(name, session, rows)
            logging.info("CHECK %s: %d rows, %d dated, %d topic matches", name, len(rows),
                         sum(bool(r.get("published_at")) for r in rows), sum(map(sender.matches_feed_topic, rows)))
            return
        enrich = None
        if name == "vib" or name.startswith(("cp", "mst-", "ct-", "vh-", "moj-")):
            def enrich(row):
                return enrich_row(name, session, row)
        catch_up(name, rows, state_dir, now, enrich, lambda p: get_listing(name, session, p, paging))


def poll_assembly(state_dir, now):
    errors = []
    with assembly.create_session() as session:
        for cfg in assembly.DEFAULT_SOURCES:
            try:
                assembly.bootstrap_d1n_cookie(session, cfg.page_url)
            except requests.RequestException:
                errors.append(cfg.key)
                continue
            for status in (0, 1):
                name = f"assembly-{cfg.key}-{status}"
                try:
                    html = assembly.fetch_listing_page(session, cfg, status, 1)
                    items = assembly.extract_listing_articles(html, cfg, status)
                    if not items and assembly.extract_total_count(html) != 0:
                        raise ValueError("No readable list")
                    def next_rows(page):
                        html = assembly.fetch_listing_page(session, cfg, status, page)
                        return [assembly.article_to_json_dict(a) for a in assembly.extract_listing_articles(html, cfg, status)]
                    catch_up(name, [assembly.article_to_json_dict(a) for a in items], state_dir, now, None, next_rows)
                except (requests.RequestException, ValueError, TypeError):
                    errors.append(name)
                time.sleep(0.4)
    if errors:
        raise ValueError("Missing Assembly lists: " + ", ".join(errors))


# A crawler is enabled here only after it actually encounters a bare calendar
# date. Never run its CLI or overwrite the digest's output on five-minute polls.
MIXED = {
    "baochinhphu": ("crawl_bao_chinh_phu", {}),
    "bocongan": ("crawl_bo_cong_an", {"max_pages_per_category": 1, "cookie": None}),
    "canhsatpccc": ("crawl_canh_sat_pccc", {}),
    "cov": ("crawl_cov", {"max_pages": 1}),
    "dms": ("crawl_dms", {"max_pages_per_prefix": 1}),
    "hcmcity": ("crawl_hcmcity", {"max_pages_per_prefix": 1}),
    "ipvn": ("crawl_ipvn", {"max_pages_per_prefix": 1}),
    "mof": ("crawl_mof", {"max_pages_per_category": 1}),
    "ubndhn": ("crawl_ubndhn", {"max_pages": 1, "category_urls": [hn.DEFAULT_CATEGORY_URL]}),
    "vbdt_hcm": ("crawl_vbdt_hcm", {"max_pages": 1}),
}


def poll_mixed(name, state_dir, now):
    function, options = MIXED[name]
    crawl = getattr(import_module("crawlers." + name), function)
    rows = crawl(days=7, max_articles=150, filter_relevant=False, **options)
    if not rows:
        logging.warning("No recent rows returned by %s", name)
        return
    # BCA consultations have their own unfiltered watcher above.
    if name == "bocongan":
        rows = [r for r in rows if "/lay-y-kien-du-thao/" not in r.get("url", "")]
    process("mixed-" + name, rows, state_dir, now)


def poll_once(*, state_dir=STATE, now=None, check=False, check_documents=False):
    """Poll unrelated hosts independently. One bad list must not cancel its siblings."""
    check = check or check_documents
    now = now or datetime.now(VN_TZ)
    groups = {}
    for name, url in (PRIORITY if check else PAGES).items():
        if name == "moj-appraisals" and not check:
            continue  # moj_watch.py already owns this feed
        groups.setdefault(urlsplit(url).hostname, []).append(name)
    if not check:
        sender.send_calendar_alerts([], state_dir, now, discovered=True)
        groups["assembly"] = ["assembly"]
        for name in MIXED:
            if (state_dir / "calendar_sources" / name).is_file():
                groups[name] = [name]

    def run_group(names):
        failures = []
        for index, name in enumerate(names):
            if index:
                time.sleep(0.5)
            try:
                if name == "assembly":
                    poll_assembly(state_dir, now)
                elif name in MIXED:
                    poll_mixed(name, state_dir, now)
                else:
                    poll_page(name, state_dir, now, check, check_documents=check_documents)
            except Exception as exc:
                failures.append(name)
                logging.error("FAILED %s (%s): %s", name, type(exc).__name__, exc)
        return failures

    failed = []
    with ThreadPoolExecutor(max_workers=8) as pool:
        tasks = [pool.submit(run_group, names) for names in groups.values()]
        for task in as_completed(tasks):
            failed.extend(task.result())
    logging.info("Calendar poll complete. Failed: %s", ", ".join(sorted(failed)) or "none")
    return sorted(failed)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Read the 12 priority listings without sending or saving")
    parser.add_argument("--check-documents", action="store_true",
                        help="Sample one file per priority listing without AI calls, messages or state changes")
    args = parser.parse_args()
    raise SystemExit(int(bool(poll_once(check=args.check, check_documents=args.check_documents))))
