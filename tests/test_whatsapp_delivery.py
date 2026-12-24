import io
import json
import os
import sqlite3
import subprocess
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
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
        self.assertEqual(self.post.call_count, 12)
        self.post.reset_mock()
        self.digest(ARTICLES, NOW + timedelta(minutes=10))
        self.post.assert_called_once()
        self.assertEqual(self.post.call_args.kwargs["json"]["chatId"], "b@newsletter")
        self.assertEqual(self.post.call_args.kwargs["json"]["text"], "Không có thông tin mới được crawl.")
        with closing(sqlite3.connect(self.history.parent / "date_alerts.sqlite3")) as db:
            self.assertEqual(db.execute("SELECT COUNT(*), COUNT(payload) FROM deliveries").fetchone(), (6, 0))

    def test_partial_failure_retries_only_failed_channel_with_the_same_message(self):
        self.post.side_effect = [response(id="ok"), response(503), response(id="ok")]
        item = dict(ARTICLES[0], summary_raw="Quỹ hỗ trợ nghiên cứu.")
        report = self.digest([item])
        self.assertEqual((report.sent, report.failed), (1, 1))
        recovered = self.digest([], NOW + timedelta(minutes=5))
        self.assertEqual((recovered.sent, recovered.failed), (1, 0))
        self.assertEqual(self.digest([item], NOW + timedelta(minutes=10)).sent, 0)
        self.assertEqual([c.kwargs["json"]["chatId"] for c in self.post.call_args_list],
                         ["a@newsletter", "b@newsletter", "b@newsletter"])
        self.assertEqual(self.post.call_args_list[1], self.post.call_args_list[2])
        self.assertIn(item["summary_raw"], self.post.call_args.kwargs["json"]["text"])

    def test_article_text_uses_source_time_in_vietnam_even_if_scheduled_by_date(self):
        expected = "📅 *Thời gian đăng:* 16:02 ngày 24/12/2026"
        for fields, label in [
            (dict(published_at="2026-12-24 16:02"), expected),
            (dict(published_at="2026-12-24T09:02:00Z"), expected),
            (dict(published_at="16:02 24-12-2026"), expected),
            (dict(published_at="2026-12-24T09:02Z"), expected),
            (dict(published_at="2026-12-23T18:02:00+00:00"), "📅 *Thời gian đăng:* 01:02 ngày 24/12/2026"),
            (dict(published_at="2026-12-24 00:00", publication_time_known=True),
             "📅 *Thời gian đăng:* 00:00 ngày 24/12/2026"),
            (dict(published_at="2026-12-23", date_only=True, publication_time_known=True,
                  source_published_at="2026-12-24 16:02"), expected),
        ]:
            with self.subTest(fields=fields):
                item = dict(ARTICLES[0], source="Báo thử nghiệm", summary_raw="Quỹ phát triển R&D.", **fields)
                text = sender.article_text(item)
                self.assertIn(label, text.splitlines())
                self.assertNotIn("Tin mới", text)
                self.assertNotIn("Phạm vi đọc", text)
                for field in ("title", "source", "summary_raw", "url"):
                    self.assertIn(item[field], text)

    def test_article_text_uses_tin_moi_when_source_does_not_give_a_time(self):
        for fields in [
            dict(published_at="2026-12-24"),
            dict(published_at="2026-12-24 00:00", date_only=True),
            dict(published_at="2026-12-24 16:02", publication_time_known=False),
            dict(published_at=None),
            dict(published_at="invalid"),
        ]:
            with self.subTest(fields=fields):
                text = sender.article_text(dict(ARTICLES[0], **fields))
                self.assertIn("📅 *Tin mới*", text.splitlines())
                self.assertNotIn("Thời gian đăng", text)
                self.assertNotIn("00:00", text)
                self.assertNotIn("Phạm vi đọc", text)

    def test_starting_waits_outside_sqlite_then_retries_only_the_rejected_post(self):
        self.post.side_effect = [response(422, status="STARTING"), response(id="a"), response(id="b")]
        states = iter(["STARTING", "WORKING"])

        def probe(url, **options):
            self.assertTrue(url.endswith("/sessions/demo%20session"))
            self.assertFalse(options["allow_redirects"])
            with closing(sqlite3.connect(self.history.parent / "date_alerts.sqlite3", timeout=0)) as db:
                db.execute("BEGIN IMMEDIATE")
                self.assertEqual(db.execute("SELECT COUNT(payload) FROM deliveries").fetchone()[0], 2)
            return response(status=next(states))

        self.get.side_effect = probe
        with patch.dict(os.environ, SESSION_NAME="demo session"):
            report = self.digest(ARTICLES[:1])
        self.assertEqual((report.sent, report.failed, report.deferred), (2, 0, 0))
        self.assertEqual([c.kwargs["json"]["chatId"] for c in self.post.call_args_list],
                         ["a@newsletter", "a@newsletter", "b@newsletter"])
        self.assertEqual(self.get.call_count, 2)
        self.assertEqual(self.post.call_args_list[0], self.post.call_args_list[1])
        self.digest(ARTICLES[:1])
        self.assertEqual(self.post.call_count, 3)

    def test_starting_stays_bounded_and_defers_entire_batch_until_next_scan(self):
        self.post.return_value = response(422, status="STARTING")
        self.get.return_value = response(status="STARTING")
        report = self.digest(ARTICLES)
        self.assertEqual((report.sent, report.failed, report.deferred), (0, 0, 6))
        self.assertEqual(self.post.call_count, 1)
        self.assertTrue(1 <= self.get.call_count <= 11)
        self.post.return_value = response(id="recovered")
        self.assertEqual(self.digest([], NOW + timedelta(minutes=1)).deferred, 6)
        recovered = sender.send_calendar_alerts([], self.history.parent, NOW + timedelta(minutes=5), discovered=True)
        self.assertEqual(recovered.sent, 6)
        self.assertEqual(self.post.call_count, 7)

    def test_does_not_repost_after_qr_status_or_an_unconfirmed_post(self):
        for failure in [response(status="SCAN_QR_CODE"), response(401), requests.Timeout()]:
            with self.subTest(failure=failure):
                self.post.return_value = response(422, status="STARTING")
                self.get.side_effect = [failure]
                report = self.digest([dict(ARTICLES[0], url=f"https://example.org/{self.post.call_count}")])
                self.assertEqual(report.sent, 0)
                self.assertEqual(self.get.call_count, 1)
                self.get.reset_mock()
        self.assertEqual(self.post.call_count, 3)
        self.post.side_effect = [requests.Timeout(), response(422, status="WORKING")]
        self.assertEqual(self.digest(ARTICLES[1:2]).failed, 2)
        self.get.assert_not_called()

    def test_rechecks_row_after_another_worker_recovers_during_wait(self):
        self.post.side_effect = [response(422, status="STARTING"), response(id="b")]

        def recover(*args, **kwargs):
            with closing(sqlite3.connect(self.history.parent / "date_alerts.sqlite3", timeout=0)) as db, db:
                db.execute("UPDATE deliveries SET payload=NULL WHERE channel='a@newsletter'")
            return response(status="WORKING")

        self.get.side_effect = recover
        report = self.digest(ARTICLES[:1])
        self.assertEqual((report.sent, report.failed, report.deferred), (1, 0, 0))
        self.assertEqual([c.kwargs["json"]["chatId"] for c in self.post.call_args_list],
                         ["a@newsletter", "b@newsletter"])

    def test_second_starting_rejection_stops_and_keeps_moj_and_regular_queues(self):
        from crawlers.moj import APPRAISAL_URL

        self.post.return_value = response(422, status="STARTING")
        self.get.return_value = response(status="WORKING")
        appraisal = dict(ARTICLES[0], category_url=APPRAISAL_URL, title="Nghị định về cạnh tranh")
        report = self.digest([appraisal, ARTICLES[1]])
        self.assertEqual((report.sent, report.failed, report.deferred), (0, 0, 4))
        self.assertEqual(self.post.call_count, 2)
        self.assertEqual(self.get.call_count, 1)
        self.post.return_value = response(id="ok")
        self.assertEqual(sender.send_appraisal_alerts([], self.history, NOW, retry_missing=True).sent, 2)
        self.assertEqual(self.digest([], NOW + timedelta(minutes=5)).sent, 2)

    def test_no_url_articles_are_distinct_and_deduplicated(self):
        rows = [dict(a, url="") for a in ARTICLES]
        self.digest(rows)
        self.digest(rows)
        self.assertEqual(self.post.call_count, 6)

    def test_retry_only_does_not_subscribe_new_channels_to_past_appraisals(self):
        from crawlers.moj import APPRAISAL_URL

        appraisal = dict(ARTICLES[0], category_url=APPRAISAL_URL, title="Nghị định về cạnh tranh")
        self.post.side_effect = [response(503), response(id="ok")]
        with patch.object(sender, "CHANNELS", {"main": "a@newsletter"}):
            self.assertEqual(self.digest([appraisal]).failed, 1)
        recovered = sender.send_crawled_info_to_whatsapp([], history_path=self.history, now=NOW, retry_only=True)
        self.assertEqual(recovered.sent, 1)
        self.assertEqual([c.kwargs["json"]["chatId"] for c in self.post.call_args_list],
                         ["a@newsletter", "a@newsletter"])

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

    def test_only_test_gets_one_empty_notice_per_window_after_filtering_or_dedup(self):
        from crawlers.moj import APPRAISAL_URL

        old = dict(ARTICLES[0], category_url=APPRAISAL_URL, published_at="2026-12-22 00:00")
        day = dict(ARTICLES[1], published_at="2026-12-23")
        irrelevant = dict(ARTICLES[2], title="Lịch họp", published_at="2026-12-23 16:00")
        with chdir(self.folder), patch.object(sender, "load_crawled_items") as load, \
                patch.object(sender, "datetime", wraps=datetime) as clock:
            clock.now.return_value = NOW
            load.return_value = [day, old]
            self.assertEqual(sender.main(["--window", "morning"]), 0)
            self.assertEqual(self.post.call_count, 2)
            self.post.reset_mock()
            # Same window, no repeat of the article or a misleading empty status.
            self.assertEqual(sender.main(["--window", "morning"]), 0)
            self.post.assert_not_called()
            for window, rows in (("midday", [day, old]), ("afternoon", [irrelevant]), ("evening", [])):
                load.return_value = rows
                for _ in range(2):
                    self.assertEqual(sender.main(["--window", window]), 0)
                self.post.assert_called_once()
                payload = self.post.call_args.kwargs["json"]
                self.assertEqual(payload["chatId"], "b@newsletter")
                self.assertEqual(payload["text"], "Không có thông tin mới được crawl.")
                self.post.reset_mock()
            clock.now.return_value = NOW + timedelta(days=1)
            self.assertEqual(sender.main(["--window", "evening"]), 0)
            self.post.assert_called_once()

    def test_overlapping_empty_digests_share_one_test_notification(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(self.digest, [[], []]))
        self.assertEqual(sum(report.sent for report in results), 1)
        self.post.assert_called_once()
        self.assertEqual(self.post.call_args.kwargs["json"]["chatId"], "b@newsletter")

    def test_starting_does_not_consume_the_empty_notice_for_this_window(self):
        self.post.side_effect = [response(422, status="STARTING"), response(id="ok")]
        with patch.object(sender, "wait_for_waha", return_value=False):
            self.assertEqual(self.digest([]).exit_code(), 1)
        self.assertEqual(self.digest([]).sent, 1)
        self.assertEqual(self.digest([]).sent, 0)
        self.assertEqual(self.post.call_count, 2)
        self.assertEqual(self.post.call_args_list[0], self.post.call_args_list[1])
        self.assertEqual(self.post.call_args.kwargs["json"]["chatId"], "b@newsletter")

    def test_no_empty_status_on_recovery_or_when_test_is_missing(self):
        with chdir(self.folder):
            self.assertEqual(main.main(retry_pending=True), 0)
        for channels in ({"main": "M", "archive": "A"}, {"main": "M", "test": "M"}):
            with patch.object(sender, "CHANNELS", channels):
                self.digest([])
        self.post.assert_not_called()

    def test_empty_status_does_not_suppress_late_articles_or_hide_failures(self):
        self.post.side_effect = [response(503), response(id="ok"), response(id="a"), response(id="b")]
        self.assertEqual(self.digest([]).failed, 1)
        self.assertEqual(self.digest([]).sent, 1)
        self.assertEqual(self.digest([]).sent, 0)
        self.assertEqual(self.digest(ARTICLES[:1]).sent, 2)
        self.assertEqual([call.kwargs["json"]["chatId"] for call in self.post.call_args_list],
                         ["b@newsletter", "b@newsletter", "a@newsletter", "b@newsletter"])

    def test_successful_cli_run_and_failed_empty_feed_notification(self):
        with chdir(self.folder), patch.object(sender, "load_crawled_items", return_value=ARTICLES) as load, \
                patch.object(sender, "datetime", wraps=datetime) as clock, redirect_stdout(io.StringIO()) as log:
            clock.now.return_value = NOW
            self.assertEqual(sender.main([]), 0)
            self.assertIn("sent=6 failed=0 deferred=0", log.getvalue())
            clock.now.return_value = NOW + timedelta(hours=2)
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

    def test_main_reports_ai_only_errors_separately_from_delivery_failures(self):
        error = subprocess.CalledProcessError(sender.AI_FALLBACK_EXIT, ["whatsapp_sender.py"])
        with patch.object(main.subprocess, "run", side_effect=error), redirect_stdout(io.StringIO()) as output:
            self.assertEqual(main.run_whatsapp_sender(), sender.AI_FALLBACK_EXIT)
        self.assertIn("delivery completed with AI errors", output.getvalue())
        self.assertNotIn("sender failed", output.getvalue())

    def test_main_propagates_failed_sender_exit(self):
        output = io.StringIO()
        with patch.object(main, "run_crawlers", return_value=True), patch.object(
                main.subprocess, "run", side_effect=subprocess.CalledProcessError(1, ["whatsapp_sender.py"])
        ), redirect_stdout(output):
            self.assertEqual(main.main(), 1)
        self.assertNotIn("sender completed", output.getvalue())
        self.assertIn("sender failed", output.getvalue())
