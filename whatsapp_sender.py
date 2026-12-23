import os
import json
import requests
import argparse
import legal_ai
import weekly_digest
import logging
import sqlite3
from contextlib import closing
from datetime import datetime, time, timedelta
from time import sleep
from pathlib import Path
from typing import List, Dict, Optional, Tuple
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

from crawlers.common.keywords import is_relevant_text
from crawlers.common.priority import file_topics, is_vib_draft
from crawlers.common.tracking import document_key, is_calendar_item
from crawlers.moj import (
    APPRAISAL_DAYS, APPRAISAL_OUTPUT, canonicalize_url, is_appraisal_category,
    matches_appraisal_keywords,
)

load_dotenv()

SESSION_NAME = os.getenv("SESSION_NAME", "default")
WAHA_API_KEY = os.getenv("WAHA_API_KEY", os.getenv("WHATSAPP_API_KEY"))
CHANNELS = {
    "main": "120363409024011943@newsletter",
    "test": "120363428624809722@newsletter"
}
VN_TZ = ZoneInfo("Asia/Ho_Chi_Minh")
APPRAISAL_HISTORY = Path(".state/moj_alerts.sqlite3")
IDLE_BETWEEN_MESSAGES = 1

WINDOWS = {
    "morning": (time(22, 0), time(10, 0)),
    "midday": (time(10, 0), time(15, 0)),
    "afternoon": (time(15, 0), time(17, 0)),
    "evening": (time(17, 0), time(22, 0)),
}


def send_whatsapp_text(message: str, channel_id: str) -> dict:

    url = "http://localhost:3000/api/sendText"
    headers = {
        "X-Api-Key": WAHA_API_KEY,
        "Content-Type": "application/json",
    }
    data = {
        "session": SESSION_NAME,
        "chatId": channel_id,
        "text": message
    }

    response = requests.post(url, json=data, headers=headers, timeout=30)
    response.raise_for_status()
    result = response.json()
    if not isinstance(result, dict) or not result or result.get("error") or result.get("success") is False:
        raise ValueError("WhatsApp did not confirm the message")
    return result


def is_appraisal(item: Dict) -> bool:
    return is_appraisal_category(item.get("category_url"))


def try_send(message: str, channel_type: str, channel_id: str) -> bool:
    try:
        send_whatsapp_text(message, channel_id)
        return True
    except (requests.RequestException, ValueError) as exc:
        logging.warning("WhatsApp send failed for %s (%s)", channel_type, type(exc).__name__)
        return False


def load_crawled_items(folder: Path = Path(".")) -> List[Dict]:
    dedicated_feed = folder / APPRAISAL_OUTPUT
    has_feed = dedicated_feed.is_file()
    items = []
    for file in sorted(folder.glob("*.json")):
        with file.open(encoding="utf-8") as f:
            rows = json.load(f)
        if has_feed and file != dedicated_feed:
            # An older moj_articles.json can contain the same URLs without attachments.
            rows = [row for row in rows if not is_appraisal(row)]
        items.extend(rows)
    return items


def parse_published_at(raw: str) -> Optional[datetime]:
    raw = (raw or "").strip()
    if not raw:
        return None

    candidates = [
        "%Y-%m-%d %H:%M",
        "%Y-%m-%d %H:%M:%S",
        "%d/%m/%Y %H:%M",
        "%d/%m/%Y %H:%M:%S",
        "%Y-%m-%dT%H:%M:%S%z",
        "%Y-%m-%dT%H:%M:%S.%f%z",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%dT%H:%M:%S.%f",
        "%Y-%m-%d",
        "%d/%m/%Y",
    ]

    if raw.endswith("Z"):
        raw = raw[:-1] + "+0000"

    for fmt in candidates:
        try:
            parsed = datetime.strptime(raw, fmt)
        except ValueError:
            continue

        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=VN_TZ)
        return parsed.astimezone(VN_TZ)

    return None


def resolve_window(window: str, now: Optional[datetime] = None) -> str:
    if window != "auto":
        return window

    now = now or datetime.now(VN_TZ)
    if now.tzinfo is None:
        now = now.replace(tzinfo=VN_TZ)
    now = now.astimezone(VN_TZ)

    current_time = now.time()
    if current_time < time(13, 30):
        return "morning"
    if current_time < time(16, 30):
        return "midday"
    if current_time < time(19, 30):
        return "afternoon"
    return "evening"


def get_article_window(window: str, today: datetime) -> Tuple[datetime, datetime]:
    start_time, end_time = WINDOWS[window]
    target_date = today.astimezone(VN_TZ).date()
    start_date = target_date - timedelta(days=1) if window == "morning" else target_date
    return (
        datetime.combine(start_date, start_time, tzinfo=VN_TZ),
        datetime.combine(target_date, end_time, tzinfo=VN_TZ),
    )


def is_in_window(published_at: Optional[datetime], start_at: datetime, end_at: datetime) -> bool:
    if not published_at:
        return True

    published_at = published_at.astimezone(VN_TZ)
    if end_at.time() in {time(17, 0), time(22, 0)}:
        return start_at <= published_at <= end_at
    return start_at <= published_at < end_at


def filter_items_by_window(items: List[Dict], window: str, now: Optional[datetime] = None) -> List[Dict]:
    now = now or datetime.now(VN_TZ)
    if now.tzinfo is None:
        now = now.replace(tzinfo=VN_TZ)
    now = now.astimezone(VN_TZ)

    resolved_window = resolve_window(window, now)
    start_at, end_at = get_article_window(resolved_window, now)

    selected = []
    first_day = now.date() - timedelta(days=APPRAISAL_DAYS - 1)
    for item in items:
        posted = parse_published_at(item.get("published_at", ""))
        if is_appraisal(item) or is_calendar_item(item):
            # No posting time was provided. Midnight is not a cutoff.
            if posted and first_day <= posted.date() <= now.date():
                selected.append(item)
        elif is_in_window(posted, start_at, end_at):
            selected.append(item)
    return selected


def format_crawled_item(item: Dict) -> str:
    """
    Format một bài đã crawl thành message ngắn để gửi WhatsApp.
    """
    queue_analysis(item)
    return article_text(item)


def queue_analysis(item):
    return item.get("_ai_excerpt_id") or legal_ai.enqueue(item)


def article_text(item):
    title = (item.get("title", "") or "").strip()
    source = (item.get("source", "") or "").strip()
    published_at = (item.get("published_at", "") or "").strip()
    summary = (item.get("summary_raw", "") or "").strip()
    url = (item.get("url", "") or "").strip()

    topics = file_topics(item)
    if is_appraisal(item) or is_calendar_item(item) or topics:
        posted = parse_published_at(published_at)
        fmt = "%d/%m/%Y" if is_appraisal(item) or is_calendar_item(item) else "%d/%m/%Y %H:%M"
        date_label = posted.strftime(fmt) if posted else published_at
        description = summary or title
        same = title.rstrip(".") == description.rstrip(".")
        heading = "Tài liệu thẩm định" if is_appraisal(item) and same else title
        sections = [
            f"📰 *{heading}*",
            f"🏛️ {source}" + (f"\n📅 {date_label}" if date_label else ""),
        ]
        if heading.rstrip(".") != description.rstrip("."):
            sections.append(description)
        if topics:
            evidence = item["attachment_match"]
            member = evidence["file"].rsplit(" / ", 1)[-1]
            filename = " ".join(member.split()).replace("*", "").replace("`", "")[-140:]
            label = ", ".join(topics[:6])
            if len(topics) > 6:
                label += f" (+{len(topics)-6})"
            sections.append(f"🔎 *Khớp trong tệp*\n{filename}\n{label}")
        downloads = item.get("download_urls") or item.get("attachment_urls")
        if topics:
            downloads = [evidence["url"], *(downloads or [])]
        if downloads:
            links = [link for link in dict.fromkeys(downloads) if link not in description]
            if links:
                sections.append("📎 *Tải xuống*\n" + "\n".join(links))
        sections.append(f"🔗 *Chi tiết*\n{url}")
        return "\n\n".join(sections)

    return (
        f"📰 *{title}*\n\n"
        f"🏛️ *Nguồn:* {source}\n"
        f"📅 *Thời gian:* {published_at}\n\n"
        f"📝 *Tóm tắt*\n"
        f"{summary}\n\n"
        f"🔗 *Chi tiết:*\n{url}"
    )


def format_crawled_items(items: List[Dict]) -> List[str]:
    """
    Trả về danh sách message, mỗi bài một message.
    """
    if not items:
        return []

    return [format_crawled_item(item) for item in items]


def send_article(item, name, channel):
    uid = queue_analysis(item)
    if not try_send(article_text(item), name, channel):
        return False
    weekly_digest.record(item, uid, name, channel)
    legal_ai.register_delivery(uid, item.get("url"), channel)
    return True


def matches_appraisal(item):
    return matches_appraisal_keywords(item.get("title", ""), item.get("summary_raw", "")) or bool(file_topics(item))


def send_appraisal_alerts(items: List[Dict], history_path: Path, now: datetime, *, retry_missing=False) -> None:
    if now.tzinfo is None:
        now = now.replace(tzinfo=VN_TZ)
    today = now.astimezone(VN_TZ).date()
    # Recheck old JSON feeds and pending retries against the current keyword lists.
    by_url = {
        canonicalize_url(item["url"]): item
        for item in items
        if item.get("url") and matches_appraisal(item)
    }
    history_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(history_path, timeout=60)) as db:
        db.execute("CREATE TABLE IF NOT EXISTS channels (channel TEXT PRIMARY KEY)")
        db.execute("CREATE TABLE IF NOT EXISTS pending_items (url TEXT PRIMARY KEY, payload TEXT NOT NULL)")
        db.execute("""
            CREATE TABLE IF NOT EXISTS alerts (
                channel TEXT NOT NULL, url TEXT NOT NULL, status TEXT NOT NULL,
                PRIMARY KEY (channel, url)
            )
        """)
        supplied = {canonicalize_url(item["url"]) for item in items if item.get("url")}
        if retry_missing:
            for url, payload in db.execute("SELECT url, payload FROM pending_items"):
                item = json.loads(payload)
                if url not in supplied and matches_appraisal(item):
                    by_url[url] = item
        for channel_type, channel_id in CHANNELS.items():
            # Save the first scan before any network calls. A failed delivery
            # must still be pending if the next run is tomorrow.
            with db:
                first_scan = db.execute(
                    "INSERT OR IGNORE INTO channels VALUES (?)", (channel_id,)
                ).rowcount == 1
                for url, item in by_url.items():
                    posted = parse_published_at(item.get("published_at", ""))
                    old = first_scan and posted and posted.date() < today and not file_topics(item)
                    status = "baseline" if old else "pending"
                    db.execute("INSERT OR IGNORE INTO alerts VALUES (?, ?, ?)", (channel_id, url, status))
                    db.execute(
                        "INSERT OR REPLACE INTO pending_items SELECT ?, ? WHERE EXISTS "
                        "(SELECT 1 FROM alerts WHERE channel=? AND url=? AND status='pending')",
                        (url, json.dumps(item, ensure_ascii=False), channel_id, url),
                    )

            pending = db.execute(
                "SELECT url FROM alerts WHERE channel = ? AND status = 'pending'", (channel_id,)
            ).fetchall()
            for (url,) in pending:
                if url not in by_url:
                    continue
                # The digest and the five-minute poll may run together. Recheck
                # under a write lock, released on success, failure or process exit.
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    if not db.execute(
                        "SELECT 1 FROM alerts WHERE channel = ? AND url = ? AND status = 'pending'",
                        (channel_id, url),
                    ).fetchone():
                        continue
                    if not send_article(by_url[url], channel_type, channel_id):
                        logging.warning("Retry MOJ alert on next scan: %s", url)
                        continue
                    db.execute("UPDATE alerts SET status = 'sent' WHERE channel = ? AND url = ?", (channel_id, url))
                sleep(IDLE_BETWEEN_MESSAGES)
        with db:
            db.execute("DELETE FROM pending_items WHERE NOT EXISTS (SELECT 1 FROM alerts "
                       "WHERE alerts.url=pending_items.url AND status='pending')")


def matches_feed_topic(item: Dict) -> bool:
    # Older JSON can predate the current filter. Keep the searchable document
    # metadata from each crawler, excluding site names, URLs and file names.
    fields = (
        "title", "summary_raw", "document_type", "status", "category",
        "issuing_agency", "document_number", "code", "agency",
    )
    return bool(file_topics(item)) or is_relevant_text(" ".join(str(item.get(field) or "") for field in fields))


def uses_delivery_history(item):
    # A timed VIB posting may also be discovered by the document reader.
    return is_calendar_item(item) or is_vib_draft(item) or bool(file_topics(item))


def send_calendar_alerts(items: List[Dict], state_dir: Path, now: datetime, *, discovered=False) -> None:
    """Share a durable per-document, per-channel queue with the regular digest."""
    if now.tzinfo is None:
        now = now.replace(tzinfo=VN_TZ)
    today = now.astimezone(VN_TZ).date()
    state_dir.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(state_dir / "date_alerts.sqlite3", timeout=60)) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS deliveries (
            channel TEXT, doc TEXT, payload TEXT, retry_after INTEGER DEFAULT 0,
            PRIMARY KEY (channel, doc))""")
        with db:
            for item in items:
                if not uses_delivery_history(item) or is_appraisal(item) or not matches_feed_topic(item):
                    continue
                posted = parse_published_at(item.get("published_at") or "")
                # An issuance date can be weeks earlier than its first appearance.
                # Only the observer knows which older entries have just appeared.
                if not discovered and is_calendar_item(item) and (not posted or posted.date() != today):
                    continue
                payload = json.dumps(item, ensure_ascii=False)
                for channel in CHANNELS.values():
                    db.execute("INSERT OR IGNORE INTO deliveries(channel,doc,payload) VALUES (?,?,?)",
                               (channel, document_key(item), payload))
        for name, channel in CHANNELS.items():
            due = db.execute("SELECT doc FROM deliveries WHERE channel=? AND payload IS NOT NULL "
                             "AND retry_after<=? ORDER BY rowid", (channel, now.timestamp())).fetchall()
            for (doc,) in due:
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    row = db.execute("SELECT payload FROM deliveries WHERE channel=? AND doc=? AND retry_after<=?",
                                     (channel, doc, now.timestamp())).fetchone()
                    if not row or not row[0]:
                        continue
                    item = json.loads(row[0])
                    if not matches_feed_topic(item):
                        db.execute("DELETE FROM deliveries WHERE channel=? AND doc=?", (channel, doc))
                        continue
                    if send_article(item, name, channel):
                        db.execute("UPDATE deliveries SET payload=NULL WHERE channel=? AND doc=?", (channel, doc))
                    else:
                        db.execute("UPDATE deliveries SET retry_after=? WHERE channel=? AND doc=?",
                                   (int(now.timestamp()) + 240, channel, doc))
                sleep(IDLE_BETWEEN_MESSAGES)


def send_crawled_info_to_whatsapp(
    items: List[Dict], *, history_path: Path = APPRAISAL_HISTORY, now: Optional[datetime] = None
) -> None:
    appraisals = [item for item in items if is_appraisal(item)]
    if appraisals or Path(APPRAISAL_OUTPUT).is_file():
        send_appraisal_alerts(appraisals, history_path, now or datetime.now(VN_TZ))
    others = [item for item in items if not is_appraisal(item)]
    calendar = [item for item in others if uses_delivery_history(item)]
    if calendar or history_path.with_name("date_alerts.sqlite3").exists():
        send_calendar_alerts(calendar, history_path.parent, now or datetime.now(VN_TZ))
    articles = [
        item for item in others if not uses_delivery_history(item) and matches_feed_topic(item)
    ]

    for channel_type, channel_id in CHANNELS.items():
        if articles:
            for article in articles:
                send_article(article, channel_type, channel_id)
                sleep(IDLE_BETWEEN_MESSAGES)
        elif not items and channel_type != "main":
            try_send("Không có thông tin mới được crawl.", channel_type, channel_id)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Send crawled legal articles to WhatsApp for the configured cron window."
    )
    parser.add_argument(
        "--window",
        choices=["auto", "morning", "midday", "afternoon", "evening"],
        default="auto",
        help=(
            "morning: previous day 22:00 through today before 10:00; "
            "midday: today from 10:00 through before 15:00; "
            "afternoon: today from 15:00 through 17:00; "
            "evening: today from 17:00 through 22:00. "
            "auto picks morning before 13:30, midday before 16:30, "
            "afternoon before 19:30, otherwise evening."
        ),
    )
    args = parser.parse_args()

    crawled_items = load_crawled_items()
    selected_window = resolve_window(args.window)
    crawled_items = filter_items_by_window(crawled_items, selected_window)
    print(f"Selected {len(crawled_items)} item(s) for {selected_window} WhatsApp window.")

    send_crawled_info_to_whatsapp(crawled_items)
