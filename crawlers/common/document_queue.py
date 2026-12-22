"""Durable hand-off between listing polls and the separate document reader."""
from contextlib import closing
from datetime import datetime
from hashlib import sha256
import json
from pathlib import Path
import sqlite3

from .keywords import TOPIC_KEYWORDS
from .priority import is_source_item
from .tracking import document_key


def open_queue(state_dir: Path) -> sqlite3.Connection:
    state_dir.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(state_dir / "document_jobs.sqlite3", timeout=30)
    db.row_factory = sqlite3.Row
    db.execute("""CREATE TABLE IF NOT EXISTS jobs (
        doc TEXT NOT NULL, link TEXT NOT NULL, source TEXT NOT NULL,
        item TEXT NOT NULL, rules TEXT NOT NULL, state TEXT NOT NULL,
        attempts INTEGER DEFAULT 0, due INTEGER NOT NULL, last_seen INTEGER NOT NULL,
        error TEXT, progress TEXT DEFAULT '{}', PRIMARY KEY(doc, link))""")
    db.execute("CREATE INDEX IF NOT EXISTS jobs_due ON jobs(state, due)")
    return db


def enqueue_documents(source: str, article: dict, state_dir: Path, now: datetime) -> None:
    if not is_source_item(source, article):
        return
    files = (article.get("download_urls") or []) + (article.get("attachment_urls") or [])
    links = list(dict.fromkeys(f for f in files if isinstance(f, str) and f))
    if not links:
        return
    doc = document_key(article)
    stamp = int(now.timestamp())
    payload = json.dumps(article, ensure_ascii=False)
    rules = sha256(json.dumps(sorted(TOPIC_KEYWORDS)).encode()).hexdigest()
    with closing(open_queue(state_dir)) as db, db:
        # A new URL on a known post is a new job. Repeated polls and overlapping
        # government grids must not reset failures or download the same PDF again.
        for link in links:
            db.execute("""INSERT INTO jobs(doc,link,source,item,rules,state,due,last_seen)
                        VALUES(?,?,?,?,?,'queued',?,?)
                        ON CONFLICT(doc,link) DO UPDATE SET
                        item=excluded.item, last_seen=excluded.last_seen, rules=excluded.rules,
                        progress=CASE WHEN jobs.rules<>excluded.rules THEN '{}' ELSE jobs.progress END,
                        state=CASE WHEN jobs.rules<>excluded.rules AND jobs.state='clear'
                                   THEN 'queued' ELSE jobs.state END,
                        due=CASE WHEN jobs.rules<>excluded.rules THEN excluded.due ELSE jobs.due END""",
                       (doc, link, source, payload, rules, stamp, stamp))
