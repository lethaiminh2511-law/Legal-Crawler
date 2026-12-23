import io
import json
import os
import sqlite3
import subprocess
import tempfile
import unittest
from contextlib import chdir, closing, redirect_stdout
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import requests

import main
import whatsapp_sender as sender

NOW = datetime(2026, 12, 23, 15, 0, tzinfo=sender.VN_TZ)
ARTICLES = [
    dict(title=f"Tin R&D {n}", url=f"https://example.org/news/{n}", published_at="2026-12-23 13:00")
    for n in range(3)
]


def response(http_status=200, **payload):
    result = requests.Response()
    result.status_code = http_status
    result._content = json.dumps(payload).encode()
    return result


class WhatsAppDeliveryTest(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.history = self.folder / ".state" / "moj_alerts.sqlite3"
        self.enterContext(patch.object(sender, "CHANNELS", {"main": "a@newsletter", "test": "b@newsletter"}))
        self.enterContext(patch.object(sender, "sleep"))
        self.enterContext(patch.dict(os.environ, LEGAL_AI_ENABLED="0"))
        self.post = self.enterContext(patch.object(sender.requests, "post", return_value=response(id="ok")))
        self.get = self.enterContext(patch.object(sender.requests, "get"))

    def digest(self, items, now=NOW):
        return sender.send_crawled_info_to_whatsapp(items, history_path=self.history, now=now)

    def test_midday_outage_logs_status_exits_nonzero_and_preserves_all_six_deliveries(self):
        self.post.return_value = response(422, status="SCAN_QR_CODE", message="private message and secret key")
        output = io.StringIO()
        with chdir(self.folder), patch.object(sender, "load_crawled_items", return_value=ARTICLES), \
                patch.object(sender, "datetime", wraps=datetime) as clock, redirect_stdout(output), \
                self.assertLogs(level="WARNING") as logs:
            clock.now.return_value = NOW
            self.assertEqual(sender.main(["--window", "midday"]), 1)
        self.assertIn("sent=0 failed=6", output.getvalue())
        self.assertEqual(self.post.call_count, 6)
        for name in ("main", "test"):
            self.assertTrue(any(name in line and "HTTP 422" in line and "SCAN_QR_CODE" in line for line in logs.output))
        self.assertNotIn("secret", str(logs.output))
        self.assertNotIn("@newsletter", str(logs.output))
        self.post.return_value = response(id="ok")
        self.assertEqual(self.digest(ARTICLES, NOW + timedelta(minutes=1)).deferred, 6)
        self.assertEqual(self.post.call_count, 6)
        # date_watch can recover even when the JSON was overwritten and the window closed.
        recovered = sender.send_calendar_alerts([], self.history.parent, NOW + timedelta(minutes=5), discovered=True)
        self.assertEqual(recovered.sent, 6)
        self.digest(ARTICLES, NOW + timedelta(minutes=10))
        self.assertEqual(self.post.call_count, 12)
        with closing(sqlite3.connect(self.history.parent / "date_alerts.sqlite3")) as db:
            self.assertEqual(db.execute("SELECT COUNT(*), COUNT(payload) FROM deliveries").fetchone(), (6, 0))

    def test_partial_failure_retries_only_failed_channel_then_registers_ai(self):
        self.post.side_effect = [response(id="ok"), response(503), response(id="ok")]
        item = dict(ARTICLES[0], _ai_excerpt_id="job")
        with patch.object(sender.legal_ai, "register_delivery") as register:
            report = self.digest([item])
            self.assertEqual((report.sent, report.failed), (1, 1))
            register.assert_called_once_with("job", item["url"], "a@newsletter")
            self.digest([], NOW + timedelta(minutes=5))
            self.digest([item], NOW + timedelta(minutes=10))
        self.assertEqual([c.args[2] for c in register.call_args_list], ["a@newsletter", "b@newsletter"])
        self.assertEqual([c.kwargs["json"]["chatId"] for c in self.post.call_args_list],
                         ["a@newsletter", "b@newsletter", "b@newsletter"])

    def test_no_url_articles_are_distinct_and_deduplicated(self):
        rows = [dict(a, url="") for a in ARTICLES]
        self.digest(rows)
        self.digest(rows)
        self.assertEqual(self.post.call_count, 6)

    def test_watcher_does_not_enqueue_timed_news_before_digest(self):
        sender.send_calendar_alerts(ARTICLES, self.history.parent, NOW, discovered=True)
        self.post.assert_not_called()

    def test_http_auth_failure_safe_hint_and_no_false_success_on_invalid_response(self):
        self.post.return_value = response(401, message="sensitive")
        with self.assertLogs(level="WARNING") as logs:
            self.assertFalse(sender.try_send("secret", "test", "private"))
        self.assertIn("HTTP 401", logs.output[0])
        self.assertIn("API_KEY", logs.output[0])
        self.assertNotIn("sensitive", logs.output[0])
        for invalid in (response(302), response(error="bad"), response(success=False),
                        response(statusCode=500, id="m"), response(id="m", ack=-1),
                        response(id="m", ackName="ERROR"), response()):
            with self.subTest(body=invalid.content):
                self.post.return_value = invalid
                self.assertFalse(sender.try_send("secret", "test", "private"))
        self.post.return_value = response(id="m", ack=0, ackName="PENDING")
        self.assertTrue(sender.try_send("secret", "test", "private"))

    def test_successful_cli_run_and_failed_empty_feed_notification(self):
        with chdir(self.folder), patch.object(sender, "load_crawled_items", return_value=ARTICLES) as load, \
                patch.object(sender, "datetime", wraps=datetime) as clock, redirect_stdout(io.StringIO()) as log:
            clock.now.return_value = NOW
            self.assertEqual(sender.main([]), 0)
            self.assertIn("sent=6 failed=0 deferred=0", log.getvalue())
            load.return_value = []
            self.post.side_effect = requests.Timeout()
            self.assertEqual(sender.main([]), 1)
            self.assertEqual(self.post.call_count, 7)
            self.assertEqual(self.post.call_args.kwargs["json"]["chatId"], "b@newsletter")

    def test_appraisal_failure_counts_with_regular_delivery(self):
        from crawlers.moj import APPRAISAL_URL

        appraisal = dict(ARTICLES[0], category_url=APPRAISAL_URL, title="Nghị định về cạnh tranh")
        self.post.side_effect = [response(503), response(id="ok"), response(id="ok"), response(id="ok")]
        report = self.digest([appraisal, ARTICLES[1]])
        self.assertEqual((report.sent, report.failed), (3, 1))

    def test_blank_or_server_hash_uses_client_key_and_keeps_default_session(self):
        for key in ("  ", "sha512:" + "a"*128):
            with patch.dict(os.environ, WAHA_API_KEY=key, WHATSAPP_API_KEY=" client ", SESSION_NAME=" "):
                sender.send_whatsapp_text("abc", "destination")
                params = self.post.call_args.kwargs
                self.assertEqual(params["headers"]["X-Api-Key"], "client")
                self.assertEqual(params["json"], {"session": "default", "chatId": "destination", "text": "abc"})
                self.assertFalse(params["allow_redirects"])

    def test_check_is_read_only_and_verifies_both_channel_roles(self):
        with chdir(self.folder), patch.dict(os.environ, SESSION_NAME="default"):
            for role, expected in (("ADMIN", 0), ("SUBSCRIBER", 1)):
                self.get.side_effect = [response(status="WORKING"), response(role="OWNER"), response(role=role)]
                self.assertEqual(sender.main(["--check"]), expected)
                self.assertTrue(self.get.call_args.args[0].endswith("/default/channels/b%40newsletter"))
            self.get.side_effect = [response(status="STOPPED")]
            self.assertEqual(sender.main(["--check"]), 1)
            self.get.side_effect = [response(401, message="key")]
            self.assertEqual(sender.main(["--check"]), 1)
        self.assertEqual(list(self.folder.iterdir()), [])
        self.post.assert_not_called()

    def test_main_propagates_failed_sender_exit(self):
        output = io.StringIO()
        with patch.object(main, "run_crawlers", return_value=True), patch.object(
                main.subprocess, "run", side_effect=subprocess.CalledProcessError(1, ["whatsapp_sender.py"])
        ), redirect_stdout(output):
            self.assertEqual(main.main(), 1)
        self.assertNotIn("sender completed", output.getvalue())
        self.assertIn("sender failed", output.getvalue())
