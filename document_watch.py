"""Drain priority attachment jobs independently of listing polls, under the cron lock."""
from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime
import json
import logging
from pathlib import Path
import shutil
import subprocess
from time import monotonic

from crawlers.common.dates import VN_TZ
from crawlers.common.document_download import download_document
from crawlers.common.document_queue import open_queue
from crawlers.common.document_text import scan_document
from crawlers.common.priority import file_topics, is_source_item
import whatsapp_sender as sender
import legal_ai


def check_dependencies():
    required = ("pdftotext", "pdftoppm", "antiword", "bsdtar", "prlimit", "tesseract")
    missing = [name for name in required if not shutil.which(name)]
    if "tesseract" not in missing:
        result = subprocess.run(["tesseract", "--list-langs"], capture_output=True, text=True, timeout=10)
        missing.extend("tesseract-ocr-" + lang for lang in ("vie", "eng") if lang not in result.stdout.splitlines())
    if missing:
        logging.error("Missing attachment tools: %s", ", ".join(missing))
        return False
    logging.info("Word, PDF, OCR and archive tools available")
    return True


def read_one(row, progress):
    article = json.loads(row["item"])
    if not is_source_item(row["source"], article):
        raise ValueError("Unrecognized article source")
    data, filename = download_document(row["link"])
    result = scan_document(data, filename, progress=progress)
    if not result["topics"]:
        if result["errors"]:
            raise ValueError("Partial read: " + result["errors"][0])
        return None
    article["attachment_match"] = dict(source=row["source"], url=row["link"],
                                       topics=result["topics"], file=result["file"])
    if not file_topics(article):
        raise ValueError("Invalid attachment match")
    if result.get('excerpt'):
        article["_ai_excerpt_id"] = legal_ai.enqueue(article, result['excerpt'])
    return article


def poll_once(*, state_dir: Path = sender.APPRAISAL_HISTORY.parent, now=None,
              max_jobs=30, start_budget=50):
    """Only start new work within the time budget. No database lock while parsing.

    Until a result has been committed, a restart simply repeats the job. Transfers
    to the existing delivery queues are idempotent even after a process crash.
    """
    start = monotonic()
    current = now or datetime.now(VN_TZ)
    stamp = int(current.timestamp())
    counts = {"matched": 0, "clear": 0, "retry": 0}
    with closing(open_queue(state_dir)) as db:
        with db:
            db.execute("DELETE FROM jobs WHERE last_seen<? AND state IN ('clear','matched')",
                       (stamp - 30 * 86400,))
        for _ in range(max_jobs):
            if monotonic() - start >= start_budget:
                break
            row = db.execute("""SELECT * FROM jobs WHERE state IN ('queued','retry') AND due<=?
                                ORDER BY due, rowid LIMIT 1""", (stamp,)).fetchone()
            if not row:
                break
            doc, link = row["doc"], row["link"]
            progress = json.loads(row["progress"])
            before = progress.copy()
            try:
                match = read_one(row, progress)
                if match:
                    sent_at = now or datetime.now(VN_TZ)
                    if row["source"] == "moj-appraisals":
                        sender.send_appraisal_alerts([match], state_dir / sender.APPRAISAL_HISTORY.name, sent_at)
                    else:
                        sender.send_calendar_alerts([match], state_dir, sent_at, discovered=True)
                    with db:
                        # One alert per post, even if multiple attachments match.
                        db.execute("UPDATE jobs SET state='matched',error=NULL,progress='{}' WHERE doc=?", (doc,))
                    counts["matched"] += 1
                else:
                    with db:
                        db.execute("UPDATE jobs SET state='clear',error=NULL,progress='{}' WHERE doc=? AND link=? AND rules=?",
                                   (doc, link, row["rules"]))
                    counts["clear"] += 1
            except Exception as exc:
                # Never treat broken/encrypted downloads or partial OCR as a negative.
                advancing = progress != before
                delay = 60 if advancing else min(86400, 300 * 2 ** min(9, row["attempts"]))
                error = type(exc).__name__
                if isinstance(exc, ValueError):
                    error += " " + " ".join(str(exc).split())[:230]
                logging.warning("Will retry %s %s in %ds (%s)", row["source"], doc, delay, error)
                with db:
                    db.execute("""UPDATE jobs SET state='retry', attempts=?, due=?, error=?, progress=?
                                  WHERE doc=? AND link=? AND rules=?""",
                               (0 if advancing else row["attempts"]+1, stamp+delay, error,
                                json.dumps(progress), doc, link, row["rules"]))
                counts["retry"] += 1
        pending = db.execute("SELECT COUNT(*) FROM jobs WHERE state IN ('queued','retry')").fetchone()[0]
    logging.info("Document poll complete: %s, pending=%d", counts, pending)
    return counts


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Check local readers without sending or updating state")
    if parser.parse_args().check:
        raise SystemExit(0 if check_dependencies() else 1)
    poll_once()
