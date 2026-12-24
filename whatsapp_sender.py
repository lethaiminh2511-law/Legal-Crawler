import argparse
import hashlib
import json
import logging
import os
import sqlite3
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from time import monotonic, sleep
from pathlib import Path
from typing import List, Dict, Optional, Tuple
from urllib.parse import quote
from zoneinfo import ZoneInfo

import requests
from dotenv import load_dotenv

import legal_ai
from crawlers.common.dates import explicit_timestamp
from crawlers.common.keywords import is_relevant_text
from crawlers.common.priority import file_topics, is_vib_draft
from crawlers.common.tracking import document_key, is_calendar_item
from crawlers.moj import (
    APPRAISAL_DAYS, APPRAISAL_OUTPUT, canonicalize_url, is_appraisal_category,
    matches_appraisal_keywords,
)

load_dotenv()

WAHA_API = "http://localhost:3000/api"
SESSION_STATES = ("WORKING", "STARTING", "STOPPED", "FAILED", "SCAN_QR_CODE",
                  "PASSKEY_REQUIRED", "PASSKEY_CONFIRMATION_REQUIRED")
CHANNELS = {
    "main": "120363409024011943@newsletter",
    "test": "120363428624809722@newsletter"
}
VN_TZ = ZoneInfo("Asia/Ho_Chi_Minh")
APPRAISAL_HISTORY = Path(".state/moj_alerts.sqlite3")
IDLE_BETWEEN_MESSAGES = 1
STARTUP_WAIT_SECONDS = 30
STARTUP_POLL_SECONDS = 3
AI_FALLBACK_EXIT = 3
FEED_ERROR_EXIT = 4

WINDOWS = {
    "morning": (time(22, 0), time(10, 0)),
    "midday": (time(10, 0), time(15, 0)),
    "afternoon": (time(15, 0), time(17, 0)),
    "evening": (time(17, 0), time(22, 0)),
}


def session_name() -> str:
    return os.getenv("SESSION_NAME", "").strip() or "default"


def waha_headers() -> dict[str, str]:
    # A sha512: value belongs to the server. The client needs the original key.
    for name in ("WAHA_API_KEY", "WHATSAPP_API_KEY"):
        key = os.getenv(name, "").strip()
        if key and not key.lower().startswith("sha512:"):
            return {"X-Api-Key": key}
    return {}


def waha_result(response: requests.Response) -> dict:
    if not 200 <= response.status_code < 300:
        raise requests.HTTPError(response=response)
    payload = response.json()
    if not isinstance(payload, dict) or payload.get("error") or payload.get("success") is False:
        raise ValueError("WAHA rejected the request")
    if isinstance(payload.get("statusCode"), int) and payload["statusCode"] >= 400:
        raise ValueError("WAHA reported an error")
    return payload


def response_state(response):
    try:
        payload = response.json()
    except ValueError:
        return None
    state = payload.get("status") if isinstance(payload, dict) else None
    return state if state in SESSION_STATES else None


def waha_error(exc: Exception) -> str:
    # WAHA error bodies may echo the request, including credentials and message text.
    response = getattr(exc, "response", None)
    if response is None:
        if isinstance(exc, requests.ConnectionError):
            return "ConnectionError - check the WAHA service on localhost:3000"
        if isinstance(exc, ValueError):
            return "invalid or unconfirmed WAHA response"
        return type(exc).__name__
    code = response.status_code
    hint = {
        400: "check the request and chat ID",
        401: "check WAHA_API_KEY or WHATSAPP_API_KEY (client key)",
        403: "check API permissions and channel role",
        404: "check the API route, SESSION_NAME and channel ID",
        422: "check session status and request parameters",
        429: "rate limited",
    }.get(code, "check WAHA logs")
    state = response_state(response)
    detail = f" session={state}" if state else ""
    return f"HTTP {code}{detail} - {hint}"


def check_waha() -> bool:
    """Inspect the session and channel permissions without sending or touching queues."""
    session = quote(session_name(), safe="")

    def inspect(path, label, field, allowed):
        try:
            response = requests.get(f"{WAHA_API}/{path}", headers=waha_headers(),
                                    timeout=10, allow_redirects=False)
            value = waha_result(response).get(field)
        except (requests.RequestException, ValueError) as exc:
            logging.error("WAHA check %s failed (%s)", label, waha_error(exc))
            return None
        value = value if value in allowed else "UNKNOWN"
        print(f"WAHA {label} {field}={value}", flush=True)
        return value

    if inspect(f"sessions/{session}", "session", "status", SESSION_STATES) != "WORKING":
        return False
    ok = True
    for name, channel in CHANNELS.items():
        path = f"{session}/channels/{quote(channel, safe='')}"
        role = inspect(path, name, "role", ("OWNER", "ADMIN", "SUBSCRIBER"))
        if role not in ("OWNER", "ADMIN"):
            ok = False
    return ok


def send_whatsapp_text(message: str, channel_id: str) -> dict:
    data = {
        "session": session_name(),
        "chatId": channel_id,
        "text": message,
    }
    response = requests.post(f"{WAHA_API}/sendText", json=data, headers=waha_headers(),
                             timeout=30, allow_redirects=False)
    result = waha_result(response)
    if result.get("ack") == -1 or result.get("ackName") == "ERROR":
        raise ValueError("WAHA reported a failed message")
    if not result.get("id") and result.get("success") is not True:
        raise ValueError("WhatsApp did not confirm the message")
    return result


def is_appraisal(item: Dict) -> bool:
    return is_appraisal_category(item.get("category_url"))


def try_send(message: str, channel_type: str, channel_id: str) -> bool | None:
    """Return None only for a confirmed rejection while the session is starting."""
    try:
        send_whatsapp_text(message, channel_id)
        return True
    except (requests.RequestException, ValueError) as exc:
        response = getattr(exc, "response", None)
        if response is not None and response.status_code == 422 and response_state(response) == "STARTING":
            logging.warning("WhatsApp deferred for %s (HTTP 422 session=STARTING)", channel_type)
            return None
        logging.warning("WhatsApp send failed for %s (%s)", channel_type, waha_error(exc))
        return False


def wait_for_waha() -> bool:
    path = f"{WAHA_API}/sessions/{quote(session_name(), safe='')}"
    deadline = monotonic() + STARTUP_WAIT_SECONDS
    for attempt in range(1 + STARTUP_WAIT_SECONDS // STARTUP_POLL_SECONDS):
        if attempt:
            sleep(min(STARTUP_POLL_SECONDS, max(0, deadline - monotonic())))
        remaining = deadline - monotonic()
        if remaining <= 0:
            break
        try:
            response = requests.get(path, headers=waha_headers(), timeout=min(3, remaining),
                                    allow_redirects=False)
            state = waha_result(response).get("status")
        except (requests.RequestException, ValueError) as exc:
            logging.warning("WAHA session check failed (%s)", waha_error(exc))
            return False
        if state == "WORKING":
            print("WAHA session=WORKING. Retrying the rejected message.", flush=True)
            return True
        if state != "STARTING":
            logging.warning("WAHA session=%s. Check whatsapp_sender.py --check",
                            state if state in SESSION_STATES else "UNKNOWN")
            return False
    logging.warning("WAHA still STARTING. Check whatsapp_sender.py --check and WAHA logs.")
    return False


@dataclass
class WhatsAppBatch:
    """Wait at most once per batch. A queue retry must recheck its row under lock."""
    waited: bool = False
    blocked: bool = False
    reviews: legal_ai.InlineReviews = field(default_factory=legal_ai.InlineReviews)

    def prepare(self, item, *, cached_only=False):
        return self.prepare_delivery(item, cached_only=cached_only)[0]

    def prepare_delivery(self, item, *, cached_only=False):
        # OpenAI must never hold up another worker's SQLite delivery transaction.
        review, analysis = self.reviews.for_delivery(item, cached_only=cached_only)
        return article_text(item, review), analysis

    def recover(self):
        if not self.waited:
            self.waited = True
            if wait_for_waha():
                return
        self.blocked = True
        logging.warning("WAHA unavailable. Deferring the remaining deliveries in this batch.")

    def send(self, message, name, channel):
        while not self.blocked:
            sent = try_send(message, name, channel)
            if sent is not None:
                return sent
            self.recover()
        return None


def valid_feed_row(row) -> bool:
    if not isinstance(row, dict) or not isinstance(row.get("title"), str):
        return False
    for field in ("url", "source", "summary_raw", "published_at", "source_published_at", "category_url",
                  "_ai_excerpt_id"):
        if row.get(field) is not None and not isinstance(row[field], str):
            return False
    for field in ("download_urls", "attachment_urls"):
        links = row.get(field) or []
        if not isinstance(links, list) or not all(isinstance(link, str) for link in links):
            return False
    evidence = row.get("attachment_match")
    if evidence is not None and (not isinstance(evidence, dict)
            or not isinstance(evidence.get("source"), str) or not isinstance(evidence.get("file"), str)
            or not isinstance(evidence.get("topics"), list)):
        return False
    try:
        is_appraisal(row)
        document_key(row)  # Invalid bracketed URLs can raise before a queue is opened.
        return True
    except ValueError:
        return False


def load_crawled_items(folder: Path = Path("."), *, errors=None) -> List[Dict]:
    dedicated_feed = folder / APPRAISAL_OUTPUT
    files = sorted(folder.glob("*_articles.json"))
    if dedicated_feed.is_file():
        files.append(dedicated_feed)
    items = []

    def problem(file, reason):
        logging.error("Incomplete feed %s (%s)", file.name, reason)
        if errors is not None:
            errors.append(file.name)

    if not files:
        problem(folder, "no JSON outputs")
    for file in files:
        try:
            with file.open(encoding="utf-8") as stream:
                rows = json.load(stream)
            if not isinstance(rows, list):
                raise ValueError("expected list")
        except (OSError, ValueError) as error:
            problem(file, type(error).__name__)
            continue
        for index, row in enumerate(rows):
            if not valid_feed_row(row):
                problem(file, f"invalid row {index + 1}")
                continue
            if dedicated_feed in files and file != dedicated_feed and is_appraisal(row):
                continue  # Skip legacy appraisal copies without attachments.
            items.append(row)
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
    if window == "auto":
        # Cron starts at :55. Recheck the last five minutes of the previous
        # interval. The per-channel delivery ledger suppresses duplicates.
        start_at -= timedelta(minutes=5)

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


def publication_label(item):
    """The date used for scheduling can be synthetic or a document issue date."""
    source_time = item.get("source_published_at")
    known = item.get("publication_time_known")
    if known is None and source_time:
        known = True
    unknown = "📅 *Tin mới*"
    if known is False or (known is None and item.get("date_only")):
        return unknown
    stamp = explicit_timestamp(source_time or item.get("published_at"))
    if not stamp:
        return unknown
    posted = datetime.strptime(stamp, "%Y-%m-%d %H:%M")
    # Old document feeds padded day-only values to midnight. Explicit midnight
    # from a timed feed, or an identified publication timestamp, is legitimate.
    if known is None and posted.time() == time.min and (is_appraisal(item) or is_calendar_item(item)):
        return unknown
    return posted.strftime("📅 *Thời gian đăng:* %H:%M ngày %d/%m/%Y")


def article_text(item, review=None):
    title = (item.get("title") or "").strip()
    source = (item.get("source") or "").strip()
    summary = (item.get("summary_raw") or "").strip()
    url = (item.get("url") or "").strip()
    topics = file_topics(item)
    document = is_appraisal(item) or is_calendar_item(item) or bool(topics)
    description = summary or title
    same = title.rstrip(".") == description.rstrip(".")
    heading = "Tài liệu thẩm định" if not review and is_appraisal(item) and same else title
    metadata = [f"🏛️ *Nguồn:* {source}"] if source else []
    metadata.append(publication_label(item))
    sections = [f"📰 *{heading}*", "\n".join(metadata)]
    if review:
        sections.append(review)
    elif not document and summary:
        sections.append("📝 *Tóm tắt*\n" + summary)
    elif document and heading.rstrip(".") != description.rstrip("."):
        sections.append(description)

    downloads = item.get("download_urls") or item.get("attachment_urls") or []
    if topics:
        evidence = item["attachment_match"]
        member = evidence["file"].rsplit(" / ", 1)[-1]
        filename = " ".join(member.split()).replace("*", "").replace("`", "")[-140:]
        label = ", ".join(topics[:6])
        if len(topics) > 6:
            label += f" (+{len(topics)-6})"
        sections.append(f"🔎 *Khớp trong tệp*\n{filename}\n{label}")
        downloads = [evidence["url"], *downloads]
    links = [link for link in dict.fromkeys(downloads) if link != url and (review or link not in description)]
    if links:
        sections.append("📎 *Tải xuống*\n" + "\n".join(links))
    if url:
        sections.append(f"🔗 *Chi tiết*\n{url}")
    return "\n\n".join(sections)


def format_crawled_item(item: Dict) -> str:
    """Preview one alert without calling OpenAI."""
    return WhatsAppBatch().prepare(item, cached_only=True)


def format_crawled_items(items: List[Dict]) -> List[str]:
    return [format_crawled_item(item) for item in items]


def record_weekly(item, analysis, name, channel, state_dir):
    # A digest failure must not cause the original alert to be repeated.
    try:
        from weekly_digest import record
        record(item, analysis, name, channel, state_dir=state_dir)
    except Exception:
        logging.exception("Không ghi được điểm tin tuần. Cảnh báo gốc đã gửi thành công.")


def matches_appraisal(item):
    return matches_appraisal_keywords(item.get("title", ""), item.get("summary_raw", "")) or bool(file_topics(item))


@dataclass
class DeliveryReport:
    sent: int = 0
    failed: int = 0
    deferred: int = 0

    def record(self, success: bool) -> None:
        if success:
            self.sent += 1
        else:
            self.failed += 1

    def exit_code(self):
        print(f"WhatsApp deliveries: sent={self.sent} failed={self.failed} deferred={self.deferred}", flush=True)
        return int(bool(self.failed or self.deferred))


def send_appraisal_alerts(items: List[Dict], history_path: Path, now: datetime, *,
                          retry_missing=False, retry_only=False, batch=None) -> DeliveryReport:
    report = DeliveryReport()
    batch = batch or WhatsAppBatch()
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
        if retry_missing or retry_only:
            for url, payload in db.execute("SELECT url, payload FROM pending_items"):
                item = json.loads(payload)
                if url not in supplied and matches_appraisal(item):
                    by_url[url] = item
        # Persist both channels before sending. A queue-only retry must not
        # initialize a new channel or create deliveries for it from old rows.
        if not retry_only:
            with db:
                for channel_id in CHANNELS.values():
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
        for channel_type, channel_id in CHANNELS.items():
            pending = db.execute(
                "SELECT url FROM alerts WHERE channel = ? AND status = 'pending'", (channel_id,)
            ).fetchall()
            for (url,) in pending:
                if url not in by_url:
                    continue
                if not batch.blocked:
                    try:
                        message, analysis = batch.prepare_delivery(by_url[url], cached_only=retry_only)
                    except legal_ai.ReviewInProgress:
                        report.deferred += 1
                        continue
                # The digest and the five-minute poll may run together. Recheck
                # under a write lock, released on success, failure or process exit.
                while not batch.blocked:
                    with db:
                        db.execute("BEGIN IMMEDIATE")
                        current = db.execute(
                            "SELECT payload FROM alerts JOIN pending_items USING (url) "
                            "WHERE channel=? AND url=? AND status='pending'",
                            (channel_id, url),
                        ).fetchone()
                        if not current or json.loads(current[0]) != by_url[url]:
                            break
                        sent = try_send(message, channel_type, channel_id)
                        if sent:
                            db.execute("UPDATE alerts SET status='sent' WHERE channel=? AND url=?", (channel_id, url))
                    if sent is not None:
                        if sent:
                            record_weekly(by_url[url], analysis, channel_type, channel_id, history_path.parent)
                        report.record(sent)
                        sleep(IDLE_BETWEEN_MESSAGES)
                        break
                    batch.recover()
                if batch.blocked:
                    report.deferred += 1
        with db:
            db.execute("DELETE FROM pending_items WHERE NOT EXISTS (SELECT 1 FROM alerts "
                       "WHERE alerts.url=pending_items.url AND status='pending')")
    return report


def matches_feed_topic(item: Dict) -> bool:
    # Older JSON can predate the current filter. Keep the searchable document
    # metadata from each crawler, excluding site names, URLs and file names.
    fields = (
        "title", "summary_raw", "document_type", "status", "category",
        "issuing_agency", "document_number", "code", "agency",
    )
    return bool(file_topics(item)) or is_relevant_text(" ".join(str(item.get(field) or "") for field in fields))


def eligible_for_early_delivery(item):
    # A timed VIB posting may also be discovered by the document reader.
    return is_calendar_item(item) or is_vib_draft(item) or bool(file_topics(item))


def delivery_key(item: dict) -> str:
    key = document_key(item)
    if key:
        return key
    # Legacy feed entries without URLs must not all share the empty primary key.
    fields = [item.get(field) for field in ("source", "title", "published_at", "summary_raw")]
    return "no-url:" + hashlib.sha256(json.dumps(fields).encode()).hexdigest()


def send_calendar_alerts(items: List[Dict], state_dir: Path, now: datetime, *,
                         discovered=False, batch=None, retry_only=False) -> DeliveryReport:
    """Only the scheduled digest can add regular timed news. Any poll can retry it."""
    report = DeliveryReport()
    batch = batch or WhatsAppBatch()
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
                if discovered and not eligible_for_early_delivery(item):
                    continue
                if is_appraisal(item) or not matches_feed_topic(item):
                    continue
                posted = parse_published_at(item.get("published_at") or "")
                # An issuance date can be weeks earlier than its first appearance.
                # Only the observer knows which older entries have just appeared.
                if not discovered and is_calendar_item(item) and (not posted or posted.date() != today):
                    continue
                payload = json.dumps(item, ensure_ascii=False)
                doc = delivery_key(item)
                for channel in CHANNELS.values():
                    db.execute("INSERT OR IGNORE INTO deliveries(channel,doc,payload) VALUES (?,?,?)",
                               (channel, doc, payload))
        for name, channel in CHANNELS.items():
            report.deferred += db.execute(
                "SELECT COUNT(*) FROM deliveries WHERE channel=? AND payload IS NOT NULL AND retry_after>?",
                (channel, now.timestamp()),
            ).fetchone()[0]
            due = db.execute("SELECT doc,payload FROM deliveries WHERE channel=? AND payload IS NOT NULL "
                             "AND retry_after<=? ORDER BY rowid", (channel, now.timestamp())).fetchall()
            for doc, payload in due:
                item = json.loads(payload)
                eligible = matches_feed_topic(item)
                if eligible and not batch.blocked:
                    try:
                        message, analysis = batch.prepare_delivery(item, cached_only=retry_only)
                    except legal_ai.ReviewInProgress:
                        report.deferred += 1
                        continue
                while not batch.blocked:
                    with db:
                        db.execute("BEGIN IMMEDIATE")
                        row = db.execute("SELECT payload FROM deliveries WHERE channel=? AND doc=? AND retry_after<=?",
                                         (channel, doc, now.timestamp())).fetchone()
                        if not row or row[0] != payload:
                            break
                        if not eligible:
                            db.execute("DELETE FROM deliveries WHERE channel=? AND doc=?", (channel, doc))
                            break
                        sent = try_send(message, name, channel)
                        if sent:
                            db.execute("UPDATE deliveries SET payload=NULL WHERE channel=? AND doc=?", (channel, doc))
                        elif sent is False:
                            db.execute("UPDATE deliveries SET retry_after=? WHERE channel=? AND doc=?",
                                       (int(now.timestamp()) + 240, channel, doc))
                    if sent is not None:
                        if sent:
                            record_weekly(item, analysis, name, channel, state_dir)
                        report.record(sent)
                        sleep(IDLE_BETWEEN_MESSAGES)
                        break
                    batch.recover()
                if batch.blocked:
                    with db:
                        report.deferred += db.execute(
                            "UPDATE deliveries SET retry_after=? WHERE channel=? AND doc=? "
                            "AND payload IS NOT NULL AND retry_after<=?",
                            (int(now.timestamp()) + 240, channel, doc, now.timestamp()),
                        ).rowcount
    return report


def finish_digest(report: DeliveryReport, batch: WhatsAppBatch, state_dir: Path,
                  now: datetime, window: str) -> None:
    """A scheduled window gets articles or a single test-only empty notice."""
    channel = CHANNELS.get("test")
    if not channel or channel == CHANNELS.get("main"):
        return
    if not report.sent and (report.failed or report.deferred):
        return
    if now.tzinfo is None:
        now = now.replace(tzinfo=VN_TZ)
    day = now.astimezone(VN_TZ).date().isoformat()
    window = resolve_window(window, now)
    state_dir.mkdir(parents=True, exist_ok=True)
    # Serialize concurrent digests separately from both article queues so a
    # slow WAHA session cannot block the fast watchers or late articles.
    with closing(sqlite3.connect(state_dir / "test_digests.sqlite3", timeout=90)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS completed (
            channel TEXT, day TEXT, window TEXT, PRIMARY KEY(channel, day, window))""")
        first = db.execute("INSERT OR IGNORE INTO completed VALUES (?,?,?)",
                           (channel, day, window)).rowcount
        if report.sent:
            return
        if not first:
            print(f"WhatsApp test empty notice: window={window} skipped=already_reported", flush=True)
            return
        sent = batch.send("Không có thông tin mới được crawl.", "test", channel)
        if not sent:
            db.rollback()  # A failed notice can be retried in this same window.
        report.record(bool(sent))
        print(f"WhatsApp test empty notice: window={window} sent={bool(sent)}", flush=True)


def send_crawled_info_to_whatsapp(
    items: List[Dict], *, history_path: Path = APPRAISAL_HISTORY, now: Optional[datetime] = None,
    retry_only=False, batch=None, window="auto", allow_empty=True,
) -> DeliveryReport:
    now = now or datetime.now(VN_TZ)
    report = DeliveryReport()
    batch = batch or WhatsAppBatch()
    appraisals = [item for item in items if is_appraisal(item)]
    if retry_only and items:
        raise ValueError("Queue-only recovery cannot take new articles")
    has_appraisal_feed = bool(appraisals) or (not retry_only and Path(APPRAISAL_OUTPUT).is_file())
    if has_appraisal_feed or history_path.is_file():
        report = send_appraisal_alerts(appraisals, history_path, now, retry_missing=True,
                                       retry_only=retry_only or not has_appraisal_feed, batch=batch)
    others = [item for item in items if not is_appraisal(item)]
    if others or history_path.with_name("date_alerts.sqlite3").exists():
        queued = send_calendar_alerts(others, history_path.parent, now, batch=batch, retry_only=retry_only)
        report.sent += queued.sent
        report.failed += queued.failed
        report.deferred += queued.deferred
    if not retry_only and (allow_empty or report.sent):
        finish_digest(report, batch, history_path.parent, now, window)
    return report


def main(argv=None) -> int:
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
    parser.add_argument("--incomplete", action="store_true", help="A crawl failed. Skip empty announcements.")
    parser.add_argument("--check", action="store_true", help="Check WAHA session and roles without sending")
    args = parser.parse_args(argv)
    if args.check:
        return 0 if check_waha() else 1

    errors = []
    crawled_items = load_crawled_items(errors=errors)
    incomplete = args.incomplete or bool(errors)
    now = datetime.now(VN_TZ)
    selected_window = resolve_window(args.window, now)
    crawled_items = filter_items_by_window(crawled_items, args.window, now)
    print(f"Selected {len(crawled_items)} item(s) for {selected_window} WhatsApp window.", flush=True)

    batch = WhatsAppBatch()
    report = send_crawled_info_to_whatsapp(crawled_items, now=now, batch=batch, window=selected_window,
                                            allow_empty=not incomplete)
    ai_code = batch.reviews.exit_code() if legal_ai.publishing() else 0
    if incomplete:
        logging.warning("Crawl incomplete. No empty notice for this run.")
    return report.exit_code() or (FEED_ERROR_EXIT if incomplete else 0) or (AI_FALLBACK_EXIT if ai_code else 0)


if __name__ == "__main__":
    raise SystemExit(main())
