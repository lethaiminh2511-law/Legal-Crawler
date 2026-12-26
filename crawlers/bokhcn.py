from __future__ import annotations

import argparse
import json
import logging
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

from crawlers.common.dates import VN_TZ, html_publication_time, try_parse_datetime
from crawlers.common.document_download import attachment_links
from crawlers.common.http import fetch_html
from crawlers.common.io import write_json
from crawlers.common.keywords import LEGAL_KEYWORDS, TOPIC_KEYWORDS, is_relevant_text
from crawlers.common.models import ParsedArticle, article_to_json_dict
from crawlers.common.text import clean_text, same_headline

SOURCE_NAME = "Cổng Thông tin điện tử Bộ Khoa học và Công nghệ"
BASE_SITE_URL = "https://mst.gov.vn/"
DATE_PAGE_TEMPLATE = "https://mst.gov.vn/tin-tuc-su-kien/xem-theo-ngay-{date}.htm"
TIMELINE_PAGE_TEMPLATE = "https://mst.gov.vn/timeline-van-ban/{category_id}/{page}.htm"
TIMELINE_LEGAL_DOCUMENT_CATEGORY_IDS = ("100", "101", "2", "3")
DEFAULT_TIMELINE_MAX_PAGES = 10

ARTICLE_URL_PATTERN = re.compile(
    r"/(?!tin-tuc-su-kien/xem-theo-ngay-)[^/?#]+-\d{6,}\.htm$",
    re.IGNORECASE,
)
LEGAL_DOCUMENT_URL_PATTERN = re.compile(
    r"^/van-ban-phap-luat/(?:du-thao/)?\d+\.htm$",
    re.IGNORECASE,
)
DATE_PATTERN = re.compile(
    r"\b(\d{2}/\d{2}/\d{4}|\d{2}-\d{2}-\d{4})(?:\s+(\d{2}:\d{2}(?::\d{2})?))?\b"
)
DRAFT_LEGAL_DOCUMENT_URL_PATTERN = re.compile(
    r"^/van-ban-phap-luat/du-thao/\d+\.htm$",
    re.IGNORECASE,
)
LABELED_VALUE_STOP_LABELS = (
    "Số hiệu",
    "Số / Ký hiệu",
    "Cơ quan ban hành",
    "Hình thức văn bản",
    "Lĩnh vực",
    "Trích yếu nội dung",
    "Trích yếu",
    "Trích dẫn",
    "Ngày ban hành",
    "Ngày có hiệu lực",
    "Ngày hết hiệu lực",
    "Ngày bắt đầu",
    "Ngày hết hạn",
    "Người ký duyệt",
    "Người ký",
    "Tài liệu đính kèm",
    "Download",
    "Văn bản khác liên quan",
    "Dự thảo khác liên quan",
    "Gửi góp ý",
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
FETCH_RETRIES = 2
POLITE_DELAY_SECONDS = 0.8


@dataclass
class ParsedLegalArticle(ParsedArticle):
    code: str = ""
    agency: str = ""
    document_type: str = ""
    field: str = ""
    issued_date: str = ""
    article_body: str | None = None


@dataclass
class TimelineArticleLinks:
    urls: list[str]
    has_document_links: bool = False


def normalize_target_date(raw_date: Optional[str]) -> str:
    if not raw_date:
        return datetime.now(VN_TZ).strftime("%d-%m-%Y")

    raw_date = clean_text(raw_date)
    for fmt in ("%d-%m-%Y", "%d/%m/%Y", "%Y-%m-%d", "%Y/%m/%d"):
        try:
            return datetime.strptime(raw_date, fmt).strftime("%d-%m-%Y")
        except ValueError:
            continue

    raise ValueError("Date must be dd-mm-yyyy, dd/mm/yyyy, yyyy-mm-dd, or yyyy/mm/dd")


def get_target_dates(
    days: Optional[int] = 1,
    target_date: Optional[str] = None,
    now: Optional[datetime] = None,
) -> list[str]:
    if target_date:
        return [normalize_target_date(target_date)]

    if days is None:
        days = 1

    current = now or datetime.now(VN_TZ)
    if current.tzinfo is None:
        current = current.replace(tzinfo=VN_TZ)

    day_count = max(days, 1)
    end_date = current.astimezone(VN_TZ).date()
    start_date = end_date - timedelta(days=day_count - 1)
    return [
        (start_date + timedelta(days=offset)).strftime("%d-%m-%Y")
        for offset in range(day_count)
    ]


def build_date_page_url(target_date: str) -> str:
    return DATE_PAGE_TEMPLATE.format(date=normalize_target_date(target_date))


def build_timeline_page_url(category_id: str, page: int) -> str:
    return TIMELINE_PAGE_TEMPLATE.format(category_id=category_id, page=page)


def is_bokhcn_url(url: str) -> bool:
    parsed = urlparse(url)
    return parsed.netloc.endswith("mst.gov.vn")


def is_article_url(url: str) -> bool:
    parsed = urlparse(url)
    if not is_bokhcn_url(url):
        return False
    return bool(
        ARTICLE_URL_PATTERN.search(parsed.path)
        or LEGAL_DOCUMENT_URL_PATTERN.match(parsed.path)
    )


def extract_article_links(html: str, page_url: str) -> list[str]:
    soup = BeautifulSoup(html, "html.parser")
    links: list[str] = []

    for tag in soup.find_all("a", href=True):
        href = clean_text(tag.get("href"))
        absolute_url = urljoin(page_url, href).split("#")[0].split("?")[0].strip()

        if is_article_url(absolute_url):
            links.append(absolute_url)

    seen = set()
    unique_links = []
    for link in links:
        if link not in seen:
            seen.add(link)
            unique_links.append(link)

    return unique_links


def find_nearest_date_text(node: BeautifulSoup) -> str:
    # The title may cite the date of the earlier instrument being amended.
    row = node.find_parent(class_="row")
    if row and (date := row.select_one(".nbh, .nd .time")):
        match = DATE_PATTERN.search(clean_text(date.get_text(" ")))
        if match:
            return match.group(1)

    for candidate in [node, *node.parents]:
        if getattr(candidate, "name", None) == "[document]":
            break

        text = clean_text(candidate.get_text(" "))
        match = DATE_PATTERN.search(text)
        if match:
            return f"{match.group(1)} {match.group(2) or '00:00'}"

    return ""


def extract_timeline_article_links(
    html: str,
    page_url: str,
    target_date: str,
) -> TimelineArticleLinks:
    soup = BeautifulSoup(html, "html.parser")
    links: list[str] = []
    has_document_links = False

    for tag in soup.find_all("a", href=True):
        href = clean_text(tag.get("href"))
        absolute_url = urljoin(page_url, href).split("#")[0].split("?")[0].strip()

        parsed = urlparse(absolute_url)
        if parsed.hostname != "mst.gov.vn" or not LEGAL_DOCUMENT_URL_PATTERN.match(parsed.path):
            continue

        has_document_links = True
        date_text = find_nearest_date_text(tag)
        if not date_text or not is_on_target_date(date_text, target_date):
            continue

        links.append(absolute_url)

    seen = set()
    unique_links = []
    for link in links:
        if link not in seen:
            seen.add(link)
            unique_links.append(link)

    return TimelineArticleLinks(
        urls=unique_links,
        has_document_links=has_document_links,
    )


def extract_meta_content(soup: BeautifulSoup, *selectors: tuple[str, str]) -> str:
    for attr_name, attr_value in selectors:
        tag = soup.find("meta", attrs={attr_name: attr_value})
        if tag and tag.get("content"):
            return clean_text(tag.get("content"))
    return ""


def extract_title(soup: BeautifulSoup) -> str:
    selectors = [
        "h1",
        ".detail-title",
        ".article-title",
        ".news-title",
        ".title-detail",
        ".detail__title",
    ]

    for selector in selectors:
        node = soup.select_one(selector)
        if node:
            title = clean_text(node.get_text(" "))
            if title:
                return title

    og_title = extract_meta_content(soup, ("property", "og:title"), ("name", "title"))
    if og_title:
        return og_title.replace(" - Bộ Khoa học và Công nghệ", "").strip()

    if soup.title:
        return clean_text(soup.title.get_text(" ")).replace(
            " - Bộ Khoa học và Công nghệ", ""
        ).strip()

    return ""


def extract_labeled_value(soup: BeautifulSoup, label: str) -> str:
    normalized_label = clean_text(label).lower()

    for node in soup.find_all(["dt", "td", "th", "label", "span", "div"]):
        node_text = clean_text(node.get_text(" "))
        if node_text.lower() != normalized_label:
            continue

        next_node = node.find_next_sibling(["dd", "td", "div", "span"])
        if next_node:
            value = clean_text(next_node.get_text(" "))
            if value:
                return value

    page_text = clean_text(soup.get_text(" "))
    stop_labels = "|".join(re.escape(stop_label) for stop_label in LABELED_VALUE_STOP_LABELS)
    pattern = re.compile(
        rf"{re.escape(label)}\s*:?\s*(.+?)(?=\s+(?:{stop_labels})\b|$)",
        re.IGNORECASE,
    )
    match = pattern.search(page_text)
    if match:
        return clean_text(match.group(1))

    return ""


def extract_published_at(soup: BeautifulSoup) -> Optional[str]:
    meta_date = extract_meta_content(
        soup,
        ("property", "article:published_time"),
        ("name", "pubdate"),
        ("name", "publishdate"),
        ("name", "date"),
    )
    parsed = try_parse_datetime(meta_date)
    if parsed:
        return parsed.strftime("%Y-%m-%d %H:%M")

    labeled_issued_date = extract_labeled_value(soup, "Ngày ban hành")
    match = DATE_PATTERN.search(labeled_issued_date)
    if match:
        raw = f"{match.group(1)} {match.group(2) or '00:00'}"
        parsed = try_parse_datetime(raw)
        if parsed:
            return parsed.strftime("%Y-%m-%d %H:%M")

    time_tag = soup.find("time")
    if time_tag:
        parsed = try_parse_datetime(time_tag.get("datetime") or time_tag.get_text(" "))
        if parsed:
            return parsed.strftime("%Y-%m-%d %H:%M")

    for selector in [
        ".date",
        ".time",
        ".detail-time",
        ".article-date",
        ".news-date",
        ".publish-date",
        ".detail__time",
    ]:
        node = soup.select_one(selector)
        if node:
            parsed = try_parse_datetime(node.get_text(" "))
            if parsed:
                return parsed.strftime("%Y-%m-%d %H:%M")

    page_text = clean_text(soup.get_text(" "))
    match = DATE_PATTERN.search(page_text)
    if match:
        raw = f"{match.group(1)} {match.group(2) or '00:00'}"
        parsed = try_parse_datetime(raw)
        if parsed:
            return parsed.strftime("%Y-%m-%d %H:%M")

    return None


def extract_news_lead(soup: BeautifulSoup, title: str) -> str:
    # MST sometimes uses the headline as its HTML description.
    for selector in (".detail-sapo", '[data-role="sapo"]', ".article-sapo", ".sapo", ".summary", ".lead"):
        for node in soup.select(selector):
            value = clean_text(node.get_text(" "))
            if value and not same_headline(title, value):
                return value
    for meta in (("property", "og:description"), ("name", "description")):
        value = extract_meta_content(soup, meta)
        if value and not same_headline(title, value):
            return value
    return ""


def extract_news_text(soup: BeautifulSoup, title: str) -> tuple[str, str]:
    """Keep a short WhatsApp fallback separate from the article text used by AI."""
    # Remove unrelated blocks before selecting lead/body nodes. A recommendation
    # may itself contain .summary or [data-role="content"] matching this article.
    for extra in soup.select(
        '[type="RelatedNewsBox"], .kbwscwl-relatedbox, [type="Photo"], .PhotoCMS_Caption, '
        '.VideoCMS_Caption, aside, figure, figcaption, script, style, nav, footer, template, [hidden]'
    ):
        extra.extract()
    lead = extract_news_lead(soup, title)
    # A generic content panel can precede the article on the same page.
    selectors = ('[itemprop="articleBody"]', ".detail-content", '[data-role="content"]')
    for container in (node for selector in selectors for node in soup.select(selector)):
        # Some templates repeat the headline inside the article itself.
        for heading in container.select("h1, h2, h3, .detail-title, p"):
            if same_headline(title, clean_text(heading.get_text(" "))):
                heading.extract()
        body = clean_text(container.get_text(" "))
        if not body or same_headline(title, body):
            continue
        if not lead:
            lead = next((text for p in container.select("p") if (text := clean_text(p.get_text(" ")))), body)
            if len(lead) > 700:
                lead = lead[:699].rsplit(" ", 1)[0] + "…"
        return lead, body[:16000]
    return lead, ""


def extract_summary(soup: BeautifulSoup, url: str = "") -> str:
    labels = ["Trích yếu nội dung", "Trích yếu", "Tóm tắt"]
    if DRAFT_LEGAL_DOCUMENT_URL_PATTERN.match(urlparse(url).path):
        labels = ["Trích dẫn", *labels]

    for label in labels:
        value = extract_labeled_value(soup, label)
        if value:
            return value

    meta_description = extract_meta_content(
        soup,
        ("name", "description"),
        ("property", "og:description"),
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


def parse_article(html: str, url: str) -> ParsedArticle:
    soup = BeautifulSoup(html, "html.parser")
    title = extract_title(soup)
    posted = html_publication_time(soup, ".detail-time, .article-date, .news-date, .publish-date, .detail__time")
    published_at = extract_published_at(soup)

    code = ""
    agency = ""
    document_type = ""
    field = ""
    issued_date = ""
    files = []
    path = urlparse(url).path
    if LEGAL_DOCUMENT_URL_PATTERN.match(path):
        summary, article_body = extract_summary(soup, url), None
        code = extract_labeled_value(soup, "Số hiệu") or extract_labeled_value(
            soup,
            "Số / Ký hiệu",
        )
        agency = extract_labeled_value(soup, "Cơ quan ban hành")
        document_type = extract_labeled_value(soup, "Hình thức văn bản")
        field = extract_labeled_value(soup, "Lĩnh vực")
        issued_date = extract_labeled_value(soup, "Ngày ban hành")
        # Orders and laws share the same numeric detail pages and download markup.
        section = "mst-drafts" if DRAFT_LEGAL_DOCUMENT_URL_PATTERN.match(path) else "mst-laws"
        files = attachment_links(section, html, url)
    else:
        summary, article_body = extract_news_text(soup, title)

    return ParsedLegalArticle(
        title=title,
        url=url,
        source=SOURCE_NAME,
        published_at=published_at,
        source_published_at=posted,
        publication_time_known=bool(posted),
        summary_raw=summary,
        article_body=article_body,
        code=code,
        agency=agency,
        document_type=document_type,
        field=field,
        issued_date=issued_date,
        download_urls=files,
    )


def legal_article_to_json_dict(article: ParsedArticle) -> dict[str, str | bool | list[str] | None]:
    output = article_to_json_dict(article)
    if getattr(article, "article_body", None) is not None:
        output["article_body"] = article.article_body
    output.update(
        {
            "code": getattr(article, "code", ""),
            "agency": getattr(article, "agency", ""),
            "document_type": getattr(article, "document_type", ""),
            "field": getattr(article, "field", ""),
            "issued_date": getattr(article, "issued_date", ""),
        }
    )
    return output


def is_relevant_article(
    article: ParsedArticle,
    require_legal_keyword: bool = False,
    require_topic_keyword: bool = True,
) -> bool:
    searchable_text = " ".join(
        [
            article.title,
            article.summary_raw
        ]
    )
    return is_relevant_text(
        searchable_text,
        legal_keywords=LEGAL_KEYWORDS,
        topic_keywords=TOPIC_KEYWORDS,
        require_legal_keyword=require_legal_keyword,
        require_topic_keyword=require_topic_keyword,
    )


def is_on_target_date(published_at: Optional[str], target_date: str) -> bool:
    if not published_at:
        # The listing page itself is date-scoped, so keep articles if detail parsing misses the date.
        return True

    parsed = try_parse_datetime(published_at)
    if not parsed:
        return True

    target = datetime.strptime(normalize_target_date(target_date), "%d-%m-%Y").date()
    return parsed.date() == target


def is_before_target_date(raw_date: Optional[str], target_date: str) -> bool:
    if not raw_date:
        return False

    parsed = try_parse_datetime(raw_date)
    if not parsed:
        return False

    target = datetime.strptime(normalize_target_date(target_date), "%d-%m-%Y").date()
    return parsed.date() < target


def fetch_listing_article_links(
    session: requests.Session,
    listing_url: str,
) -> list[str]:
    try:
        html = fetch_html(
            session,
            listing_url,
            timeout=REQUEST_TIMEOUT,
            retries=FETCH_RETRIES,
            delay_seconds=POLITE_DELAY_SECONDS,
        )
    except Exception as exc:
        logging.warning("Failed listing page %s: %s", listing_url, exc)
        return []

    return extract_article_links(html, listing_url)


def fetch_timeline_article_links(
    session: requests.Session,
    timeline_url: str,
    target_date: str,
) -> TimelineArticleLinks:
    try:
        html = fetch_html(
            session,
            timeline_url,
            timeout=REQUEST_TIMEOUT,
            retries=FETCH_RETRIES,
            delay_seconds=POLITE_DELAY_SECONDS,
        )
    except Exception as exc:
        logging.warning("Failed timeline page %s: %s", timeline_url, exc)
        return TimelineArticleLinks(urls=[])

    return extract_timeline_article_links(html, timeline_url, target_date)


def collect_candidate_article_urls(
    session: requests.Session,
    date_page_url: str,
    target_date: str,
    max_timeline_pages: int = DEFAULT_TIMELINE_MAX_PAGES,
) -> list[str]:
    article_urls = fetch_listing_article_links(session, date_page_url)

    for category_id in TIMELINE_LEGAL_DOCUMENT_CATEGORY_IDS:
        for page in range(1, max_timeline_pages + 1):
            timeline_url = build_timeline_page_url(category_id, page)
            timeline_articles = fetch_timeline_article_links(
                session,
                timeline_url,
                target_date,
            )
            if not timeline_articles.has_document_links:
                break

            article_urls.extend(timeline_articles.urls)

    seen = set()
    unique_article_urls = []
    for article_url in article_urls:
        if article_url not in seen:
            seen.add(article_url)
            unique_article_urls.append(article_url)

    return unique_article_urls


def crawl_bo_khoa_hoc_cong_nghe(
    target_date: Optional[str] = None,
    days: Optional[int] = 1,
    max_articles: int = 50,
    filter_relevant: bool = True,
    require_legal_keyword: bool = False,
    require_topic_keyword: bool = True,
    max_timeline_pages: int = DEFAULT_TIMELINE_MAX_PAGES,
) -> list[dict[str, str | bool | list[str] | None]]:
    """
    Crawl the MST date listing page.

    Change target_date, for example 26-06-2026, to get articles for that date only.
    """
    target_dates = get_target_dates(days=days, target_date=target_date)

    logging.info("Start crawling Bo Khoa hoc va Cong nghe dates=%s", ",".join(target_dates))

    session = requests.Session()
    session.headers.update(HEADERS)

    results: list[dict[str, str | bool | list[str] | None]] = []
    seen_urls: set[str] = set()

    for normalized_date in target_dates:
        if len(results) >= max_articles:
            break

        date_page_url = build_date_page_url(normalized_date)
        article_urls = collect_candidate_article_urls(
            session,
            date_page_url,
            normalized_date,
            max_timeline_pages=max_timeline_pages,
        )
        logging.info("Found %d candidate article links for date=%s", len(article_urls), normalized_date)

        for article_url in article_urls:
            if len(results) >= max_articles:
                break

            if article_url in seen_urls:
                continue
            seen_urls.add(article_url)

            try:
                logging.info("Fetching article: %s", article_url)
                article_html = fetch_html(
                    session,
                    article_url,
                    timeout=REQUEST_TIMEOUT,
                    retries=FETCH_RETRIES,
                    delay_seconds=POLITE_DELAY_SECONDS,
                )
                article = parse_article(article_html, article_url)

                if not article.title:
                    logging.info("Skip article without title: %s", article_url)
                    continue

                article_date = getattr(article, "issued_date", "") or article.published_at
                if is_before_target_date(article_date, normalized_date):
                    logging.info(
                        "Skip old article and stop crawling older timeline entries: %s",
                        article.title,
                    )
                    continue

                if not is_on_target_date(article.published_at, normalized_date):
                    logging.info("Skip article outside target date: %s", article.title)
                    continue

                if filter_relevant and not is_relevant_article(
                    article,
                    require_legal_keyword=require_legal_keyword,
                    require_topic_keyword=require_topic_keyword,
                ):
                    logging.info("Skip irrelevant article: %s", article.title)
                    continue

                results.append(legal_article_to_json_dict(article))
                time.sleep(POLITE_DELAY_SECONDS)
            except Exception as exc:
                logging.warning("Failed article %s: %s", article_url, exc)

    logging.info("Finished. Parsed %d articles.", len(results))
    return results


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Crawl Bo Khoa hoc va Cong nghe date page and export articles as JSON."
    )
    parser.add_argument(
        "--date",
        type=str,
        default=None,
        help="Ngày cần crawl, ví dụ 27-06-2026 hoặc 2026-06-27. Mặc định: hôm nay.",
    )
    parser.add_argument(
        "--days",
        type=int,
        default=1,
        help="Chỉ lấy bài trong N ngày theo lịch gần nhất. Mặc định: 1 là hôm nay.",
    )
    parser.add_argument(
        "--max-articles",
        type=int,
        default=50,
        help="Số bài tối đa trả về. Mặc định: 50.",
    )
    parser.add_argument(
        "--output",
        type=str,
        default="bokhcn_articles.json",
        help="File JSON output.",
    )
    parser.add_argument(
        "--pretty",
        action="store_true",
        help="In JSON đẹp ra màn hình.",
    )

    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(message)s",
    )

    articles = crawl_bo_khoa_hoc_cong_nghe(
        target_date=args.date,
        days=args.days,
        max_articles=args.max_articles,
        filter_relevant=True,
        require_legal_keyword=False,
        require_topic_keyword=True,
    )

    write_json(articles, args.output)

    if args.pretty:
        print(json.dumps(articles, ensure_ascii=False, indent=2))

    print(f"Saved {len(articles)} articles to {args.output}")


if __name__ == "__main__":
    main()
