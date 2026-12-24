from __future__ import annotations

import argparse
import json
import logging
import re
import time
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Optional
from urllib.parse import urlencode, urljoin, urlparse, urlunparse
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup, Tag

from crawlers.common.dates import explicit_timestamp, html_publication_time
from crawlers.common.keywords import LEGAL_KEYWORDS, TOPIC_KEYWORDS, is_relevant_text, keyword_hits
from crawlers.common.models import ParsedArticle as BaseArticle, article_to_json_dict as base_fields

VN_TZ = ZoneInfo("Asia/Ho_Chi_Minh")

SOURCE_NAME = "Cổng thông tin điện tử Bộ Tư pháp"
BASE_SITE_URL = "https://moj.gov.vn/"
APPRAISAL_URL = "https://moj.gov.vn/portal/tin-tuc/chuyen-muc/tai-lieu-tham-dinh.html"
APPRAISAL_DAYS = 7
APPRAISAL_OUTPUT = "moj_appraisals.json"

DEFAULT_PREFIXES = [
    "https://moj.gov.vn/portal/tin-tuc/chuyen-muc/chi-dao-dieu-hanh-cua-lanh-dao-bo.html",
    "https://moj.gov.vn/portal/tin-tuc/chuyen-muc/van-ban-chinh-sach-moi.html",
    APPRAISAL_URL,
]

LOAD_NEWS_PREFIXES = {
    APPRAISAL_URL: {
        "chuyentrang": "portal",
        "categoryId": "tai-lieu-tham-dinh",
        "pageSize": "10",
    },
}

DATE_PATTERN = re.compile(
    r"\b(\d{2}/\d{2}/\d{4}|\d{2}-\d{2}-\d{4})(?:\s+(\d{2}:\d{2}(?::\d{2})?))?\b"
)

HEADERS = {
    "accept": (
        "text/html,application/xhtml+xml,application/xml;q=0.9,"
        "image/avif,image/webp,*/*;q=0.8"
    ),
    "accept-language": "en,vi;q=0.9,en-US;q=0.8",
    "user-agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/148.0.0.0 Safari/537.36"
    ),
}

REQUEST_TIMEOUT = 25
POLITE_DELAY_SECONDS = 0.8


@dataclass
class ParsedArticle(BaseArticle):
    category_url: str
    download_urls: list[str] = field(default_factory=list)


def clean_text(text: Optional[object]) -> str:
    if text is None:
        return ""
    text = str(text).replace("\xa0", " ")
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def canonicalize_url(url: str) -> str:
    parsed = urlparse(url)
    return urlunparse(parsed._replace(query="", fragment=""))


def is_appraisal_category(url: Optional[str]) -> bool:
    return bool(url) and canonicalize_url(url) == APPRAISAL_URL


def fetch_html(session: requests.Session, url: str) -> str:
    response = session.get(url, timeout=REQUEST_TIMEOUT)
    response.raise_for_status()

    if not response.encoding or response.encoding.lower() == "iso-8859-1":
        response.encoding = response.apparent_encoding

    return response.text


def get_listing_page_url(prefix: str, listing_url: str, page_no: int) -> str:
    ajax_params = LOAD_NEWS_PREFIXES.get(canonicalize_url(prefix))
    if not ajax_params:
        return listing_url

    query = urlencode(
        {
            "handler": "LoadNews",
            "pageNumber": page_no,
            **ajax_params,
        }
    )
    return urlunparse(urlparse(prefix)._replace(query=query, fragment=""))


def is_moj_article_url(url: str) -> bool:
    parsed = urlparse(url)
    return (
        parsed.netloc.endswith("moj.gov.vn")
        and "/portal/tin-tuc/chi-tiet/" in parsed.path
        and parsed.path.endswith(".html")
    )


def try_parse_datetime(raw: Optional[object]) -> Optional[datetime]:
    raw_text = clean_text(raw)
    if not raw_text:
        return None

    match = DATE_PATTERN.search(raw_text)
    if match:
        raw_text = match.group(1)
        if match.group(2):
            raw_text = f"{raw_text} {match.group(2)}"

    if raw_text.endswith("Z"):
        raw_text = raw_text[:-1] + "+0000"

    candidates = [
        "%d/%m/%Y %H:%M:%S",
        "%d/%m/%Y %H:%M",
        "%d/%m/%Y",
        "%d-%m-%Y %H:%M:%S",
        "%d-%m-%Y %H:%M",
        "%d-%m-%Y",
        "%Y-%m-%dT%H:%M:%S%z",
        "%Y-%m-%dT%H:%M:%S.%f%z",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%dT%H:%M:%S.%f",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y-%m-%d",
    ]

    for fmt in candidates:
        try:
            dt = datetime.strptime(raw_text, fmt)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=VN_TZ)
            return dt.astimezone(VN_TZ)
        except ValueError:
            continue

    return None


def format_datetime(raw: Optional[object]) -> Optional[str]:
    parsed = try_parse_datetime(raw)
    if not parsed:
        return None
    return parsed.strftime("%Y-%m-%d %H:%M")


def extract_meta_content(soup: BeautifulSoup, *selectors: tuple[str, str]) -> str:
    for attr_name, attr_value in selectors:
        tag = soup.find("meta", attrs={attr_name: attr_value})
        if tag and tag.get("content"):
            return clean_text(tag.get("content"))
    return ""


def find_article_container(link: Tag) -> Tag:
    current = link
    for _ in range(6):
        parent = current.parent
        if not isinstance(parent, Tag):
            break
        if parent.name in {"body", "html"}:
            break
        text = clean_text(parent.get_text(" "))
        if DATE_PATTERN.search(text) and parent.find("a", href=True):
            return parent
        current = parent
    return link.parent if isinstance(link.parent, Tag) else link


def extract_listing_date(node: Tag) -> Optional[str]:
    match = DATE_PATTERN.search(clean_text(node.get_text(" ")))
    if not match:
        return None

    value = format_datetime(" ".join(part for part in match.groups() if part))
    return value[:10] if value and not match[2] else value


def appraisal_listing_date(link: Tag) -> tuple[Tag, Optional[str], bool]:
    # Document dates in the headline can precede the posting date by years.
    for card in link.find_parents(["article", "div", "li"], limit=4):
        # A thumbnail and its headline can link to the same article.
        if any(a["href"] != link["href"] for a in card.select("a[href*='/chi-tiet/']")):
            break
        for node in card.select(".text-muted, time, p, span"):
            if node.find("a") or node.find_parent("a"):
                continue
            text = clean_text(node.get_text(" "))
            if DATE_PATTERN.fullmatch(text):
                return card, format_datetime(text), bool(explicit_timestamp(text))
    return link, None, False


def extract_listing_summary(node: Tag, title: str) -> str:
    for selector in ["p", ".summary", ".sapo", ".description", ".desc"]:
        summary_node = node.select_one(selector)
        if not summary_node:
            continue
        summary = clean_text(summary_node.get_text(" "))
        if summary and summary != title and not DATE_PATTERN.fullmatch(summary):
            return summary
    return ""


def extract_listing_articles(html: str, category_url: str) -> list[ParsedArticle]:
    soup = BeautifulSoup(html, "html.parser")
    articles: list[ParsedArticle] = []
    seen_links: set[str] = set()

    for link in soup.find_all("a", href=True):
        href = clean_text(link.get("href"))
        url = canonicalize_url(urljoin(BASE_SITE_URL, href))
        if not is_moj_article_url(url) or url in seen_links:
            continue

        title = clean_text(link.get_text(" "))
        if not title:
            continue

        if is_appraisal_category(category_url):
            container, published_at, known = appraisal_listing_date(link)
        else:
            container = find_article_container(link)
            published_at = extract_listing_date(container)
            known = None
        if not published_at:
            continue

        seen_links.add(url)

        articles.append(
            ParsedArticle(
                title=title,
                url=url,
                source=SOURCE_NAME,
                published_at=published_at,
                publication_time_known=known,
                summary_raw=extract_listing_summary(container, title),
                category_url=category_url,
            )
        )

    return articles


def extract_title(soup: BeautifulSoup) -> str:
    for selector in ["h1", ".detail-title", ".article-title", ".news-title", "h2"]:
        node = soup.select_one(selector)
        if node:
            title = clean_text(node.get_text(" "))
            if title:
                return title

    og_title = extract_meta_content(soup, ("property", "og:title"), ("name", "title"))
    if og_title:
        return og_title.replace(" - Cổng thông tin điện tử Bộ Tư pháp", "").strip()

    if soup.title:
        return clean_text(soup.title.get_text(" ")).replace(
            " - Cổng thông tin điện tử Bộ Tư pháp", ""
        ).strip()

    return ""


def extract_published_at(soup: BeautifulSoup) -> Optional[str]:
    meta_date = extract_meta_content(
        soup,
        ("property", "article:published_time"),
        ("name", "pubdate"),
        ("name", "publishdate"),
        ("name", "date"),
    )
    parsed = format_datetime(meta_date)
    if parsed:
        return parsed

    time_tag = soup.find("time")
    if time_tag:
        parsed = format_datetime(time_tag.get("datetime") or time_tag.get_text(" "))
        if parsed:
            return parsed

    for selector in [
        ".date",
        ".time",
        ".detail-time",
        ".article-date",
        ".news-date",
        ".publish-date",
    ]:
        node = soup.select_one(selector)
        if node:
            parsed = format_datetime(node.get_text(" "))
            if parsed:
                return parsed

    page_text = clean_text(soup.get_text(" "))
    match = DATE_PATTERN.search(page_text)
    if match:
        return format_datetime(match.group(0))

    return None


def extract_summary(soup: BeautifulSoup) -> str:
    meta_description = extract_meta_content(
        soup,
        ("name", "description"),
        ("property", "og:description"),
        ("name", "DC.Description"),
    )
    if meta_description:
        return meta_description

    for selector in [".sapo", ".summary", ".lead", ".article-sapo", ".detail-sapo"]:
        node = soup.select_one(selector)
        if node:
            summary = clean_text(node.get_text(" "))
            if summary:
                return summary

    return ""


def appraisal_description(soup: BeautifulSoup) -> str:
    # Separate visible lines, preserving words split across inline spans.
    for selector in ("#noi-dung-chi-tiet-tin, [data-role='content']", "[data-role='sapo']"):
        body = soup.select_one(selector)
        if not body:
            continue
        for block in body.select("p, div, li, br"):
            block.insert_before("\n")
            block.insert_after("\n")
        for raw in body.get_text().splitlines():
            line = clean_text(raw)
            if line.lower() in {"hồ sơ thẩm định:", "tài liệu thẩm định:"}:
                continue
            if line and not line.lower().startswith(("xem chi tiết", "file đính kèm")):
                return line
    return ""


def appraisal_downloads(soup: BeautifulSoup, article_url: str) -> list[str]:
    urls = []
    for link in soup.select(".file-dinhkem a[href], [data-role='content'] a[download][href]"):
        href = link["href"].strip()
        if not href or href.startswith("#"):
            continue
        # Preserve any query parameters needed by the download server.
        url = urljoin(article_url, href)
        parsed = urlparse(url)
        host = parsed.hostname or ""
        if parsed.scheme not in {"https", "http"} or parsed.username is not None:
            continue
        if (host == "moj.gov.vn" or host.endswith(".moj.gov.vn")) and url not in urls:
            urls.append(url)
    return urls


def parse_article_detail(html: str, fallback: ParsedArticle) -> ParsedArticle:
    soup = BeautifulSoup(html, "html.parser")

    source_time = html_publication_time(soup, ".otime, .detail-time, .article-date, .publish-date")
    if is_appraisal_category(fallback.category_url):
        if not soup.select_one("h1, #noi-dung-chi-tiet-tin, [data-role='content'], .file-dinhkem"):
            raise ValueError("Missing MOJ appraisal detail")
        source_time = source_time or fallback.posting_time()
        posted = soup.select_one(".otime")
        title = extract_title(soup) or fallback.title
        return ParsedArticle(
            title=title,
            url=fallback.url,
            source=SOURCE_NAME,
            published_at=(format_datetime(posted.get_text(" ")) if posted else None) or fallback.published_at,
            source_published_at=source_time,
            publication_time_known=bool(source_time),
            summary_raw=appraisal_description(soup) or fallback.summary_raw or title,
            category_url=fallback.category_url,
            download_urls=appraisal_downloads(soup, fallback.url),
        )

    source_time = source_time or explicit_timestamp(fallback.published_at)
    return ParsedArticle(
        title=extract_title(soup) or fallback.title,
        url=fallback.url,
        source=SOURCE_NAME,
        published_at=(fallback.published_at if len(fallback.published_at or "") == 10
                      else extract_published_at(soup) or fallback.published_at),
        source_published_at=source_time,
        publication_time_known=bool(source_time),
        summary_raw=extract_summary(soup) or fallback.summary_raw,
        category_url=fallback.category_url,
    )


def matches_appraisal_keywords(
    title: str,
    summary_raw: str,
    *,
    require_legal_keyword: bool = False,
    require_topic_keyword: bool = True,
) -> bool:
    """Look for a topic in the heading or description, including on retries."""
    text = unicodedata.normalize("NFC", f"{title or ''} {summary_raw or ''}")
    return is_relevant_text(
        text,
        legal_keywords=LEGAL_KEYWORDS,
        topic_keywords=TOPIC_KEYWORDS,
        require_legal_keyword=require_legal_keyword,
        require_topic_keyword=require_topic_keyword,
    )


def is_relevant_article(
    article: ParsedArticle,
    require_legal_keyword: bool = False,
    require_topic_keyword: bool = True,
) -> bool:
    if is_appraisal_category(article.category_url):
        return matches_appraisal_keywords(
            article.title,
            article.summary_raw,
            require_legal_keyword=require_legal_keyword,
            require_topic_keyword=require_topic_keyword,
        )

    searchable_text = " ".join([article.title, article.summary_raw])
    return is_relevant_text(
        searchable_text,
        legal_keywords=LEGAL_KEYWORDS,
        topic_keywords=TOPIC_KEYWORDS,
        require_legal_keyword=require_legal_keyword,
        require_topic_keyword=require_topic_keyword,
    )


def get_start_date(
    days: Optional[int],
    now: Optional[datetime] = None,
) -> Optional[datetime.date]:
    if days is None:
        return None

    current = now or datetime.now(VN_TZ)
    if current.tzinfo is None:
        current = current.replace(tzinfo=VN_TZ)

    day_count = max(days, 1)
    return (current.astimezone(VN_TZ) - timedelta(days=day_count - 1)).date()


def is_within_days(
    published_at: Optional[str],
    days: Optional[int],
    now: Optional[datetime] = None,
) -> bool:
    start_date = get_start_date(days, now=now)
    if start_date is None:
        return True

    if not published_at:
        return True

    parsed = try_parse_datetime(published_at)
    if not parsed:
        return True

    return parsed.date() >= start_date


def is_older_than_window(published_at: Optional[str], days: Optional[int]) -> bool:
    start_date = get_start_date(days)
    if start_date is None or not published_at:
        return False

    parsed = try_parse_datetime(published_at)
    if not parsed:
        return False

    return parsed.date() < start_date


def get_oldest_article_date(articles: list[ParsedArticle]) -> Optional[datetime]:
    parsed_dates = [
        parsed
        for parsed in (try_parse_datetime(article.published_at) for article in articles)
        if parsed is not None
    ]

    if not parsed_dates:
        return None

    return min(parsed_dates)


def should_stop_after_page(articles: list[ParsedArticle], days: Optional[int]) -> bool:
    oldest_date = get_oldest_article_date(articles)
    if not oldest_date:
        return False

    return is_older_than_window(oldest_date.strftime("%Y-%m-%d %H:%M"), days)


def extract_next_listing_url(
    html: str,
    current_url: str,
    current_page_no: int,
) -> Optional[str]:
    soup = BeautifulSoup(html, "html.parser")
    wanted_page = str(current_page_no + 1)

    for link in soup.find_all("a", href=True):
        text = clean_text(link.get_text(" "))
        if text not in {wanted_page, "Tiếp", "Sau", "Next", ">"}:
            continue

        url = canonicalize_url(urljoin(current_url, clean_text(link.get("href"))))
        parsed = urlparse(url)
        if parsed.netloc.endswith("moj.gov.vn") and "/portal/tin-tuc/chuyen-muc/" in parsed.path:
            return url

    return None


def article_to_json_dict(article: ParsedArticle) -> dict:
    return {
        **base_fields(article),
        "category_url": article.category_url,
        **({"download_urls": article.download_urls} if article.download_urls else {}),
    }


def crawl_moj(
    prefixes: Optional[list[str]] = None,
    days: Optional[int] = 1,
    max_articles: int = 50,
    max_pages_per_prefix: int = 5,
    filter_relevant: bool = True,
    require_legal_keyword: bool = False,
    require_topic_keyword: bool = True,
    fetch_details: bool = True,
) -> list[dict]:
    """
    Main function de dua vao he thong.

    Returns:
        list[dict] theo format:
        {
          "title": "...",
          "url": "...",
          "source": "Cổng thông tin điện tử Bộ Tư pháp",
          "published_at": "2026-06-24 00:00",
          "summary_raw": "...",
          "category_url": "https://moj.gov.vn/..."
        }
    """
    logging.info("Start crawling MOJ listings")

    session = requests.Session()
    session.headers.update(HEADERS)

    results: list[dict] = []
    seen_links: set[str] = set()
    dedicated_appraisals = prefixes == [APPRAISAL_URL]

    for prefix in prefixes or DEFAULT_PREFIXES:
        logging.info("Start prefix=%s", prefix)
        appraisal = is_appraisal_category(prefix)
        listing_url: Optional[str] = prefix

        for page_no in range(1, max_pages_per_prefix + 1):
            if len(results) >= max_articles or not listing_url:
                break

            try:
                page_url = get_listing_page_url(prefix, listing_url, page_no)
                logging.info("Fetching MOJ prefix=%s page_no=%s", prefix, page_no)
                html = fetch_html(session, page_url)
                listing_articles = extract_listing_articles(html, category_url=prefix)

                if not listing_articles:
                    if dedicated_appraisals and page_no == 1:
                        raise ValueError("No MOJ appraisal cards found on the first page")
                    logging.info("No articles found for prefix=%s page_no=%s", prefix, page_no)
                    break

                page_articles: list[ParsedArticle] = []

                for listing_article in listing_articles:
                    if len(results) >= max_articles:
                        break

                    if listing_article.url in seen_links:
                        continue
                    seen_links.add(listing_article.url)

                    if appraisal and is_older_than_window(listing_article.published_at, days):
                        continue

                    article = listing_article

                    if fetch_details:
                        try:
                            detail_html = fetch_html(session, listing_article.url)
                            article = parse_article_detail(detail_html, fallback=listing_article)
                            time.sleep(POLITE_DELAY_SECONDS)
                        except Exception as exc:
                            logging.warning("Failed to fetch detail %s: %s", listing_article.url, exc)
                            if appraisal:
                                # Retry next run instead of recording an alert without its files.
                                continue

                    page_articles.append(article)

                    if not article.title:
                        logging.info("Skip article without title: %s", listing_article.url)
                        continue

                    if not is_within_days(article.published_at, days):
                        logging.info("Skip old article: %s", article.title)
                        continue

                    if filter_relevant and not is_relevant_article(
                        article,
                        require_legal_keyword=require_legal_keyword,
                        require_topic_keyword=require_topic_keyword,
                    ):
                        logging.info("Skip irrelevant article: %s", article.title)
                        continue

                    results.append(article_to_json_dict(article))

                if appraisal:
                    # Pinned posts can be older than the posts on the following page.
                    if all(is_older_than_window(a.published_at, days) for a in listing_articles):
                        break
                elif should_stop_after_page(page_articles, days):
                    oldest_date = get_oldest_article_date(page_articles)
                    logging.info(
                        "Skip next page because page_no=%s oldest date is %s",
                        page_no,
                        oldest_date.strftime("%Y-%m-%d %H:%M") if oldest_date else None,
                    )
                    break

                time.sleep(POLITE_DELAY_SECONDS)
                if canonicalize_url(prefix) in LOAD_NEWS_PREFIXES:
                    listing_url = prefix
                else:
                    listing_url = extract_next_listing_url(html, listing_url, page_no)

            except Exception as exc:
                logging.warning("Failed prefix=%s page_no=%s: %s", prefix, page_no, exc)
                if dedicated_appraisals and page_no == 1:
                    # Let the scheduled refresh fail without overwriting the last usable feed.
                    raise
                break

    logging.info("Finished. Parsed %d relevant articles.", len(results))
    return results


def parse_prefixes(raw: str) -> list[str]:
    return [item.strip() for item in raw.split(",") if item.strip()]


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Crawl MOJ and export legal/policy updates as JSON."
    )
    parser.add_argument(
        "--prefixes",
        type=str,
        default=",".join(DEFAULT_PREFIXES),
        help="Danh sach prefix URL, ngan cach bang dau phay. Mac dinh: 2 chuyen muc MOJ da yeu cau.",
    )
    parser.add_argument(
        "--days",
        type=int,
        default=1,
        help="Chi lay bai trong N ngay theo lich gan nhat. Mac dinh: 1 la hom nay. Dung --days 0 de bo loc ngay.",
    )
    parser.add_argument(
        "--max-articles",
        type=int,
        default=50,
        help="So bai toi da tra ve. Mac dinh: 50.",
    )
    parser.add_argument(
        "--max-pages-per-prefix",
        type=int,
        default=5,
        help="So page toi da cho moi prefix. Mac dinh: 5.",
    )
    parser.add_argument(
        "--no-detail",
        action="store_true",
        help="Khong fetch tung trang chi tiet; chi dung du lieu listing.",
    )
    parser.add_argument(
        "--output",
        type=str,
        default="moj_articles.json",
        help="File JSON output.",
    )
    parser.add_argument(
        "--pretty",
        action="store_true",
        help="In JSON dep ra man hinh.",
    )

    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(message)s",
    )

    articles = crawl_moj(
        prefixes=parse_prefixes(args.prefixes),
        days=None if args.days == 0 else args.days,
        max_articles=args.max_articles,
        max_pages_per_prefix=args.max_pages_per_prefix,
        filter_relevant=True,
        require_legal_keyword=False,
        require_topic_keyword=True,
        fetch_details=not args.no_detail,
    )

    with open(args.output, "w", encoding="utf-8") as f:
        json.dump(articles, f, ensure_ascii=False, indent=2)

    if args.pretty:
        print(json.dumps(articles, ensure_ascii=False, indent=2))

    print(f"Saved {len(articles)} articles to {args.output}")


if __name__ == "__main__":
    main()
