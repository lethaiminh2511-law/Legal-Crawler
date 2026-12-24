import io
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import chdir, closing, redirect_stdout
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import requests

import legal_ai as ai
import main
import whatsapp_sender as sender
from crawlers.moj import APPRAISAL_URL

NOW = datetime(2026, 12, 24, 15, 0, tzinfo=sender.VN_TZ)
ARTICLE = dict(title="Tin về công nghiệp bán dẫn", url="https://example.org/news",
               source="Nguồn thử nghiệm", published_at="2026-12-24 11:30",
               summary_raw="Mô tả gốc về công nghiệp bán dẫn.")
APPRAISAL = dict(ARTICLE, category_url=APPRAISAL_URL, url="https://moj.gov.vn/two",
                 published_at="2026-12-24 00:00")
SUMMARY = "Kết quả đã xác minh"
RESULT = {"summary": SUMMARY, "impacts": []}


class MainAITest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(chdir(self.root))
        self.key = self.root / "key"
        self.key.write_text("private-test-value")
        self.key.chmod(0o600)
        self.enterContext(patch.dict(os.environ, LEGAL_AI_ENABLED="1", LEGAL_AI_WHATSAPP="1",
                                     LEGAL_AI_KEY_FILE=str(self.key), LEGAL_AI_DIR=str(self.root),
                                     LEGAL_AI_UNTIL="2099-01-01"))
        self.crawlers = self.enterContext(patch.object(main, "run_crawlers", return_value=True))
        self.digest = self.enterContext(patch.object(main, "run_whatsapp_sender", side_effect=lambda: sender.main([])))
        self.feed = self.enterContext(patch.object(sender, "load_crawled_items", return_value=[ARTICLE]))
        self.enterContext(patch.object(sender, "datetime", wraps=datetime)).now.return_value = NOW
        self.enterContext(patch.object(sender, "sleep"))
        self.enterContext(patch.object(sender, "CHANNELS", {"main": "one", "test": "two"}))
        self.send = self.enterContext(patch.object(sender, "try_send", return_value=True))
        self.analyze = self.enterContext(patch.object(ai, "analyze", return_value=RESULT))
        self.log = self.enterContext(redirect_stdout(io.StringIO()))

    def make_due(self, channel):
        with closing(sqlite3.connect(".state/date_alerts.sqlite3")) as db, db:
            db.execute("UPDATE deliveries SET retry_after=0 WHERE channel=?", (channel,))

    def test_one_message_per_article_and_channel_even_after_rerun(self):
        self.feed.return_value = [dict(ARTICLE, url=f"https://example.org/{i}") for i in range(9)]
        for _ in range(2):
            self.assertEqual(main.main(), 0)
        self.assertEqual(self.analyze.call_count, 9)
        self.assertEqual(self.send.call_count, 18)
        for call in self.send.call_args_list:
            text = call.args[0]
            for part in (ARTICLE["title"], ARTICLE["source"], "11:30 ngày 24/12/2026",
                         "📝 *Tóm tắt*", SUMMARY, "https://example.org/"):
                self.assertEqual(text.count(part), 1)
            for part in (ARTICLE["summary_raw"], "Phạm vi đọc", "Phân tích sơ bộ bằng AI"):
                self.assertNotIn(part, text)
        self.assertNotIn(self.key.read_text(), self.log.getvalue())

    def test_retry_on_failed_channel_only_uses_verified_result(self):
        self.send.side_effect = [True, False, True]
        self.assertEqual(main.main(), 1)
        self.make_due("two")
        self.assertEqual(main.main(), 0)
        self.assertEqual(main.main(), 0)
        self.analyze.assert_called_once()
        self.assertEqual([c.args[2] for c in self.send.call_args_list], ["one", "two", "two"])
        self.assertEqual(len({c.args[0] for c in self.send.call_args_list}), 1)
        self.assertIn(SUMMARY, self.send.call_args.args[0])
        self.assertIn("cached=1", self.log.getvalue())

    def test_starting_defers_both_channels_and_manual_retry_uses_cache(self):
        self.send.side_effect = [None, True, True]
        with patch.object(sender, "wait_for_waha", return_value=False) as wait:
            self.assertEqual(main.main(), 1)
        wait.assert_called_once()
        self.send.assert_called_once()
        self.assertIn("deferred=2", self.log.getvalue())
        for channel in ("one", "two"):
            self.make_due(channel)
        self.assertEqual(main.main(retry_pending=True), 0)
        self.assertEqual(self.send.call_count, 3)
        self.assertTrue(all(SUMMARY in c.args[0] for c in self.send.call_args_list))
        self.analyze.assert_called_once()
        self.digest.assert_called_once()

    def test_retry_pending_only_delivers_due_rows_without_crawl_or_openai(self):
        self.send.return_value = False
        self.feed.return_value = [ARTICLE, APPRAISAL]
        self.assertEqual(main.main(), 1)
        self.assertEqual(self.analyze.call_count, 2)
        self.assertEqual(self.send.call_count, 4)
        self.send.reset_mock()
        self.send.return_value = True
        self.crawlers.reset_mock()
        self.digest.reset_mock()
        self.analyze.reset_mock()
        ai.enqueue(dict(ARTICLE, url="https://example.org/unrelated"))
        self.make_due("one")
        self.assertEqual(main.main(retry_pending=True), 1)  # one channel still cooling down
        self.assertEqual([c.args[2] for c in self.send.call_args_list], ["one", "two", "one"])
        self.assertIn("Tin mới", self.send.call_args_list[0].args[0])
        self.make_due("two")
        self.assertEqual(main.main(retry_pending=True), 0)
        self.assertEqual(main.main(retry_pending=True), 0)
        self.assertEqual(self.send.call_count, 4)
        self.assertTrue(all(SUMMARY in c.args[0] for c in self.send.call_args_list))
        self.crawlers.assert_not_called()
        self.digest.assert_not_called()
        self.analyze.assert_not_called()

    def test_starting_retries_same_message_once(self):
        self.send.side_effect = [None, True, True]
        with patch.object(sender, "wait_for_waha", return_value=True) as wait:
            self.assertEqual(main.main(), 0)
        wait.assert_called_once()
        self.assertEqual(self.send.call_args_list[0], self.send.call_args_list[1])
        self.assertEqual(self.send.call_count, 3)
        self.analyze.assert_called_once()

    def test_daily_limit_prioritizes_current_items_and_does_not_delay_alerts(self):
        os.environ.pop("LEGAL_AI_UNTIL")
        ai.enqueue(dict(ARTICLE, url="https://example.org/old", title="Old", summary_raw=""))
        with patch.object(ai, "LIMIT", 2):
            for i in range(3):
                self.feed.return_value = [dict(ARTICLE, url=f"https://example.org/{i}")]
                self.assertEqual(main.main(), sender.AI_FALLBACK_EXIT if i == 2 else 0)
        self.assertEqual(self.analyze.call_count, 2)
        self.assertEqual(self.send.call_count, 6)
        self.assertTrue(all(SUMMARY in c.args[0] for c in self.send.call_args_list[:4]))
        self.assertTrue(all(ARTICLE["summary_raw"] in c.args[0] for c in self.send.call_args_list[4:]))
        with closing(ai.connect()) as db:
            self.assertEqual(db.execute("SELECT SUM(used) FROM quota").fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT attempts FROM jobs WHERE body='Old'").fetchone(), (0,))

    def test_overlapping_watch_and_digest_do_not_send_a_plain_copy_during_analysis(self):
        for item in (ARTICLE, APPRAISAL):
            def other_worker(*args):
                # Both the queue and the review database must be unlocked during OpenAI.
                report = sender.send_crawled_info_to_whatsapp([item], now=NOW)
                self.assertEqual((report.sent, report.deferred), (0, 2))
                return RESULT

            self.analyze.side_effect = other_worker
            self.feed.return_value = [item]
            self.assertEqual(main.main(), 0)
        self.assertEqual(self.analyze.call_count, 2)
        self.assertEqual(self.send.call_count, 4)
        self.assertTrue(all(SUMMARY in c.args[0] for c in self.send.call_args_list))

    def test_recheck_appraisal_when_source_changed_during_analysis(self):
        updated = dict(APPRAISAL, title="Dự thảo mới về cạnh tranh")

        def replace_pending(*args):
            with closing(sqlite3.connect(sender.APPRAISAL_HISTORY, timeout=0)) as db, db:
                db.execute("UPDATE pending_items SET payload=?", (json.dumps(updated),))
            return RESULT

        self.analyze.side_effect = replace_pending
        sender.send_appraisal_alerts([APPRAISAL], sender.APPRAISAL_HISTORY, NOW)
        self.send.assert_not_called()
        self.analyze.side_effect = None
        sender.send_appraisal_alerts([], sender.APPRAISAL_HISTORY, NOW, retry_missing=True)
        self.assertEqual(self.send.call_count, 2)
        self.assertTrue(all(updated["title"] in c.args[0] for c in self.send.call_args_list))

    def test_expired_cached_review_replaced_before_new_delivery(self):
        uid = ai.enqueue(ARTICLE)
        with closing(ai.connect()) as db, db:
            db.execute("UPDATE jobs SET created=0,status='ready',result=? WHERE id=?",
                       (json.dumps(dict(RESULT, summary="Expired")), uid))
        self.assertEqual(main.main(), 0)
        self.analyze.assert_called_once()
        self.assertEqual(self.send.call_count, 2)
        self.assertTrue(all(SUMMARY in c.args[0] for c in self.send.call_args_list))

    def test_check_has_no_network_or_state_changes(self):
        self.assertEqual(main.main(check_ai=True), 0)
        self.crawlers.assert_not_called()
        self.digest.assert_not_called()
        self.analyze.assert_not_called()
        self.send.assert_not_called()
        self.assertFalse((self.root / "review.db").exists())
        self.assertNotIn(self.key.read_text(), self.log.getvalue())

    def test_optional_expiry_works_in_check_and_regular_run(self):
        for i, value in enumerate((None, "", "   ")):
            with self.subTest(expiry=value):
                if value is None:
                    os.environ.pop("LEGAL_AI_UNTIL", None)
                else:
                    os.environ["LEGAL_AI_UNTIL"] = value
                self.assertEqual(main.main(check_ai=True), 0)
                self.feed.return_value = [dict(ARTICLE, url=f"https://example.org/{i}")]
                self.assertEqual(main.main(), 0)
                self.assertEqual(self.analyze.call_count, i + 1)
        self.assertIn("until=none", self.log.getvalue())
        self.assertEqual(sum(SUMMARY in c.args[0] for c in self.send.call_args_list), 6)

    def test_invalid_or_expired_date_does_not_stop_originals(self):
        for expiry in ("January", "2000-01-01"):
            with self.subTest(expiry=expiry):
                os.environ["LEGAL_AI_UNTIL"] = expiry
                self.feed.return_value = [dict(ARTICLE, url=f"https://example.org/{expiry}")]
                with self.assertLogs(level="ERROR") as logs:
                    self.assertNotEqual(main.main(), 0)
                self.assertIn("LEGAL_AI_UNTIL", str(logs.output))
        self.assertEqual(self.send.call_count, 4)
        self.analyze.assert_not_called()

    def test_unsafe_key_and_api_errors_fail_without_exposing_secrets_or_sending_later(self):
        self.key.chmod(0o644)
        with self.assertLogs(level="ERROR") as logs:
            self.assertNotEqual(main.main(check_ai=True), 0)
        self.assertIn("600", str(logs.output))
        self.key.chmod(0o600)
        self.analyze.side_effect = requests.Timeout(self.key.read_text())
        with self.assertLogs(level="WARNING") as logs:
            self.assertNotEqual(main.main(), 0)
        self.assertNotIn(self.key.read_text(), str(logs.output))
        self.analyze.side_effect = None
        with closing(ai.connect()) as db, db:
            db.execute("UPDATE jobs SET due=0")
        self.assertEqual(main.main(), 0)
        self.assertEqual(main.main(retry_pending=True), 0)
        self.analyze.assert_called_once()
        self.assertEqual(self.send.call_count, 2)
        self.assertTrue(all(ARTICLE["summary_raw"] in c.args[0] for c in self.send.call_args_list))

    def test_private_mode_analyzes_without_posting_and_disabled_mode_skips_ai(self):
        with patch.dict(os.environ, LEGAL_AI_WHATSAPP="0"):
            self.assertEqual(main.main(), 0)
        self.analyze.assert_called_once()
        self.assertEqual(self.send.call_count, 2)
        self.key.unlink()
        self.feed.return_value = [APPRAISAL]
        with patch.dict(os.environ, LEGAL_AI_ENABLED="0"):
            self.assertEqual(main.main(), 0)
        self.assertEqual(self.send.call_count, 4)
        self.assertTrue(all(SUMMARY not in c.args[0] for c in self.send.call_args_list))
        self.analyze.assert_called_once()

    def test_cron_needs_only_existing_main_job_for_ai(self):
        jobs = (Path(__file__).resolve().parents[1] / "crontab_cmd.sh").read_text()
        self.assertIn("python main.py", jobs)
        self.assertNotIn("python legal_ai.py", jobs)
