"""Điểm tin theo tuần cho một kênh WhatsApp, tính theo giờ Việt Nam."""
import argparse
from contextlib import closing
from datetime import datetime, timedelta
from itertools import zip_longest
import json
import logging
import os
from pathlib import Path
import sqlite3
from urllib.parse import urlsplit

import requests
from dotenv import load_dotenv

import legal_ai
from crawlers.common.dates import VN_TZ
from crawlers.common.priority import file_topics
from crawlers.common.tracking import document_key
from weekly_topics import classify

HEADING = "*ĐIỂM TIN LEGAL UPDATES TUẦN VỪA QUA*"
WEEK = timedelta(days=7)
STATE = Path(".state/weekly.sqlite3")
DEFAULT_BUDGET = 12000  # Ngân sách biên tập cho một tin, có thể điều chỉnh.


def connect(state_dir=None):
    path = STATE if state_dir is None else Path(state_dir) / STATE.name
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=3)
    db.row_factory = sqlite3.Row
    db.executescript("""
        CREATE TABLE IF NOT EXISTS stories(
            channel TEXT, doc TEXT, delivered INTEGER, title TEXT, url TEXT,
            summary TEXT, topics TEXT, job TEXT, PRIMARY KEY(channel, doc, delivered)
        );
        CREATE INDEX IF NOT EXISTS by_time ON stories(channel, delivered);
        CREATE TABLE IF NOT EXISTS editions(
            channel TEXT, cutoff INTEGER, status TEXT, tries INTEGER, due INTEGER,
            PRIMARY KEY(channel, cutoff)
        );
    """)
    # Older weekly installations had a job ID pointing to a retired AI queue.
    # Keep old rows for summaries, never resolve an unverified result by URL.
    try:
        with db:
            db.execute("BEGIN IMMEDIATE")
            if "analysis" not in {r["name"] for r in db.execute("PRAGMA table_info(stories)")}:
                db.execute("ALTER TABLE stories ADD COLUMN analysis TEXT")
    except Exception:
        db.close()
        raise
    return db


def record(item, analysis, name, channel, now=None, *, state_dir=None):
    """Chỉ gọi sau khi tin gốc đã gửi thành công. Không làm gián đoạn cảnh báo."""
    if name != os.getenv("LEGAL_WEEKLY_CHANNEL", "main"):
        return
    try:
        url = (item.get("url") or "").strip()
        parsed = urlsplit(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname or any(c.isspace() for c in url):
            logging.warning("Bỏ qua tin tuần thiếu liên kết hợp lệ")
            return
        stamp = int((now or datetime.now(VN_TZ)).timestamp())
        public = public_analysis(analysis) if analysis and legal_ai.publishing() else None
        with closing(connect(state_dir)) as db, db:
            db.execute("""INSERT OR REPLACE INTO stories
                         (channel,doc,delivered,title,url,summary,topics,analysis)
                         VALUES (?,?,?,?,?,?,?,?)""",
                       (channel, document_key({"url": url}), stamp, item.get("title") or "",
                        url, (item.get("summary_raw") or "")[:2000], json.dumps(file_topics(item)),
                        json.dumps(public, ensure_ascii=False) if public else None))
            db.execute("DELETE FROM stories WHERE delivered<?", (stamp - 30*86400,))
    except Exception:
        logging.exception("Không lưu được tin tuần, cảnh báo gốc đã gửi thành công")


def public_analysis(raw):
    try:
        data = json.loads(raw) if isinstance(raw, str) else raw
        if not isinstance(data["summary"], str) or not data["summary"].strip():
            return
        if not isinstance(data["impacts"], list):
            return
        for impact in data["impacts"]:
            if (impact["role"] not in legal_ai.ROLE_NAMES or impact["level"] not in legal_ai.LEVEL_NAMES
                    or not isinstance(impact["reason"], str) or not impact["reason"].strip()):
                return
        # Store only fields used in the public WhatsApp message.
        selected = sorted(data["impacts"], key=lambda i: i["level"] != "direct")[:4]
        return {"summary": legal_ai.short(data["summary"], 750),
                "impacts": [dict(role=i["role"], level=i["level"], reason=legal_ai.short(i["reason"], 300))
                            for i in selected]}
    except (ValueError, TypeError, KeyError):
        logging.warning("Kết quả phân tích bị lỗi, dùng mô tả gốc cho bài này")


def stories(db, channel, end):
    rows = db.execute("""SELECT * FROM stories WHERE channel=? AND delivered>=? AND delivered<?
                         ORDER BY delivered DESC, rowid DESC""",
                      (channel, int((end-WEEK).timestamp()), int(end.timestamp())))
    unique = {}
    for row in rows:
        unique.setdefault(row["doc"], dict(row))
    for story in unique.values():
        raw = story["analysis"]
        story["analysis"] = public_analysis(raw) if raw and legal_ai.publishing() else None
    return list(unique.values())


def clean(text, limit):
    return legal_ai.short(text.replace("*", "").replace("`", ""), limit)


def entry(story, limits):
    title_limit, summary_limit, impact_limit = limits
    title = clean(story["title"], title_limit) or "Thông tin pháp lý"
    analysis = story.get("analysis") or {}
    lines = [f"*{title}*"]
    summary = analysis.get("summary") or story["summary"]
    if summary and summary.strip().rstrip(".") != story["title"].strip().rstrip("."):
        lines.append(clean(summary, summary_limit))
    impacts = sorted(analysis.get("impacts", []), key=lambda x: x["level"] != "direct")
    if impacts:
        for impact in impacts[:2 if impact_limit >= 100 else 1]:
            role = {"streaming": "Nhà cung cấp dịch vụ phát trực tuyến",
                    "payment": "Đơn vị cung ứng dịch vụ thanh toán"}.get(
                        impact["role"], legal_ai.ROLE_NAMES[impact["role"]])
            reason = clean(impact["reason"], impact_limit)
            label = "có thể chịu tác động" if impact["level"] == "possible" else "tác động trực tiếp"
            lines.append(f"• {role} ({label}) — {reason}")
    else:
        lines.append("Chưa đủ căn cứ đánh giá tác động." if analysis else "Chưa có đánh giá tác động.")
    lines.append("🔗 " + story["url"])
    return "\n".join(lines)


def render(items, end, budget=DEFAULT_BUDGET):
    start = end - WEEK
    header = f"{HEADING}\n{start:%Hh %d/%m/%Y} – {end:%Hh %d/%m/%Y} · {len(items)} tin"
    if not items:
        return header + "\n\nChưa ghi nhận tin mới trên kênh trong kỳ này."
    groups = {}
    for story in items:
        summary = (story.get("analysis") or {}).get("summary") or story["summary"]
        field = classify(story["title"], json.loads(story["topics"]), summary)
        groups.setdefault(field, []).append(story)

    def assemble(selected, omitted=0):
        sections = [header]
        for number, (field, entries) in enumerate(selected.items(), 1):
            sections.append(f"*Lĩnh vực {number} · {field}*")
            sections.extend(f"{i}. {text}" for i, text in enumerate(entries, 1))
        if omitted:
            sections.append(f"Còn {omitted} tin đã đăng trên kênh ngoài bản điểm tin này.")
        return "\n\n".join(sections)

    # Giữ nguyên liên kết và ưu tiên giữ đủ các bài trước khi chọn tin xen kẽ theo lĩnh vực.
    for limits in [(175, 240, 130), (125, 145, 90), (85, 85, 65)]:
        blocks = {field: [entry(item, limits) for item in rows] for field, rows in groups.items()}
        text = assemble(blocks)
        if len(text) <= budget:
            return text
    picked = {}
    remaining = len(items)
    for batch in zip_longest(*blocks.values()):
        for field, block in zip(blocks, batch):
            if block is None:
                continue
            picked.setdefault(field, []).append(block)
            if len(assemble(picked, remaining-1)) > budget:
                picked[field].pop()
                if not picked[field]:
                    del picked[field]
            else:
                remaining -= 1
    return assemble(picked, remaining)


def cutoff(now):
    local = now.astimezone(VN_TZ)
    return (local + timedelta(days=6-local.weekday())).replace(hour=23, minute=0, second=0, microsecond=0)


def dispatch(db, channel, now, send, budget=DEFAULT_BUDGET):
    end = cutoff(now)
    if not end <= now < end + timedelta(hours=1):
        return
    stamp, week = int(now.timestamp()), int(end.timestamp())
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("INSERT OR IGNORE INTO editions VALUES (?,?,'pending',0,0)", (channel, week))
        state = db.execute("SELECT * FROM editions WHERE channel=? AND cutoff=?", (channel, week)).fetchone()
        if state["status"] != "pending" or state["due"] > stamp or state["tries"] >= 3:
            return
        message = render(stories(db, channel, end), end, budget)
        db.execute("UPDATE editions SET status='sending', tries=tries+1 WHERE channel=? AND cutoff=?",
                   (channel, week))
    # Không tự gửi lại khi chưa biết WhatsApp đã nhận hay chưa.
    logging.info("Bắt đầu gửi bản tin tuần %s", end.date())
    try:
        send(message, channel)
        status = "sent"
    except (requests.RequestException, ValueError) as error:
        code = getattr(getattr(error, "response", None), "status_code", None)
        from whatsapp_sender import response_state
        startup = code == 422 and response_state(error.response) == "STARTING"
        retry = isinstance(error, requests.ConnectTimeout) or code == 429 or startup
        status = "pending" if retry and state["tries"] < 2 else "check"
        logging.error("Bản tin tuần %s, trạng thái %s (%s)", end.date(), status, type(error).__name__)
    with db:
        db.execute("UPDATE editions SET status=?, due=? WHERE channel=? AND cutoff=?",
                   (status, stamp+300, channel, week))
    logging.info("Bản tin tuần %s, trạng thái %s", end.date(), status)
    return status


def main():
    load_dotenv()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--preview", action="store_true", help="Xem trước bản tin, không gửi")
    mode.add_argument("--scheduled", action="store_true", help="Gửi theo lịch Chủ nhật")
    args = parser.parse_args()
    name = os.getenv("LEGAL_WEEKLY_CHANNEL", "main")
    if name == "off":
        return
    now = datetime.now(VN_TZ)
    if args.scheduled and (now.weekday() != 6 or now.hour != 23):
        return
    from whatsapp_sender import CHANNELS, send_whatsapp_text
    channel = CHANNELS[name]
    budget = max(500, int(os.getenv("LEGAL_WEEKLY_CHARS", DEFAULT_BUDGET)))
    with closing(connect()) as db:
        if args.preview:
            end = cutoff(now)
            print(render(stories(db, channel, end), end, budget))
        else:
            status = dispatch(db, channel, now, send_whatsapp_text, budget)
            return int(status in ("check", "pending"))


if __name__ == "__main__":
    raise SystemExit(main())
