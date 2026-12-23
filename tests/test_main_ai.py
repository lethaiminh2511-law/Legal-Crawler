import io
import os
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import requests

import legal_ai as ai
import main
import whatsapp_sender as sender


class MainAITest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.key = self.root / "key"
        self.key.write_text("private-test-value")
        self.key.chmod(0o600)
        self.enterContext(patch.dict(os.environ, LEGAL_AI_ENABLED="1", LEGAL_AI_WHATSAPP="1",
                                     LEGAL_AI_KEY_FILE=str(self.key), LEGAL_AI_DIR=str(self.root),
                                     LEGAL_AI_UNTIL="2099-01-01"))
        self.crawlers = self.enterContext(patch.object(main, "run_crawlers", return_value=True))
        self.digest = self.enterContext(patch.object(main, "run_whatsapp_sender", return_value=0))
        self.enterContext(patch.object(sender, "CHANNELS", {"main": "one", "test": "two"}))
        self.send = self.enterContext(patch.object(sender, "try_send", return_value=True))
        self.analyze = self.enterContext(patch.object(ai, "analyze", return_value={
            "summary": "Kết quả đã xác minh", "impacts": []}))
        self.log = self.enterContext(redirect_stdout(io.StringIO()))

    def originals(self, count=1):
        for i in range(count):
            item = {"title": "Tin về công nghệ số", "url": f"https://example.org/{i}"}
            for name, channel in sender.CHANNELS.items():
                sender.send_article(item, name, channel)
        return 0

    def test_one_main_run_handles_more_than_one_old_worker_batch_and_no_duplicate_followups(self):
        self.digest.side_effect = lambda: self.originals(9)
        self.assertEqual(main.main(), 0)
        self.assertEqual(self.analyze.call_count, 9)
        calls = self.send.call_args_list
        self.assertEqual(len(calls), 36)
        self.assertTrue(all("Tin về công nghệ số" in c.args[0] for c in calls[:18]))
        self.assertTrue(all(c.args[0].startswith("📝 *Tóm tắt*\n") for c in calls[18:]))
        self.digest.side_effect = None
        self.assertEqual(main.main(), 0)
        self.assertEqual(self.analyze.call_count, 9)
        self.assertEqual(self.send.call_count, 36)
        self.assertNotIn(self.key.read_text(), self.log.getvalue())

    def test_partial_original_failure_preserves_exit_and_only_successful_channel_gets_ai(self):
        self.send.side_effect = [True, False, True]

        def partial():
            self.originals()
            return 7

        self.digest.side_effect = partial
        self.assertEqual(main.main(), 7)
        self.analyze.assert_called_once()
        self.assertEqual([c.args[2] for c in self.send.call_args_list], ["one", "two", "one"])

    def test_ai_send_failure_retries_saved_result_on_next_main(self):
        self.digest.side_effect = self.originals
        self.send.side_effect = [True, True, False, True, True]
        self.assertNotEqual(main.main(), 0)
        self.digest.side_effect = None
        with closing(ai.connect()) as db, db:
            db.execute("UPDATE notices SET due=0 WHERE sent=0")
        self.assertEqual(main.main(), 0)
        self.analyze.assert_called_once()
        self.assertEqual([c.args[2] for c in self.send.call_args_list], ["one", "two", "one", "two", "one"])

    def test_existing_queue_runs_without_expiry(self):
        os.environ.pop("LEGAL_AI_UNTIL")
        self.originals()
        self.send.reset_mock()
        self.assertEqual(main.main(), 0)
        self.analyze.assert_called_once()
        self.assertEqual(self.send.call_count, 2)
        self.assertTrue(all(c.args[0].startswith("📝 *Tóm tắt*\n") for c in self.send.call_args_list))

    def test_daily_limit_is_shared_across_runs(self):
        os.environ.pop("LEGAL_AI_UNTIL")
        self.originals(3)
        self.send.reset_mock()
        with patch.object(ai, "LIMIT", 2):
            main.main()
            self.assertNotEqual(main.main(), 0)
        self.assertEqual(self.analyze.call_count, 2)
        self.assertEqual(self.send.call_count, 4)
        with closing(ai.connect()) as db:
            self.assertEqual(db.execute("SELECT SUM(used) FROM quota").fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT count(*) FROM jobs WHERE status='pending'").fetchone()[0], 1)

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
                self.digest.side_effect = lambda: self.originals(i + 1)
                self.assertEqual(main.main(), 0)
                self.assertEqual(self.analyze.call_count, i + 1)
        self.assertIn("until=none", self.log.getvalue())
        self.assertEqual(sum(c.args[0].startswith("📝 *Tóm tắt*\n") for c in self.send.call_args_list), 6)

    def test_invalid_or_expired_date_does_not_stop_originals(self):
        self.digest.side_effect = self.originals
        for expiry in ("January", "2000-01-01"):
            with self.subTest(expiry=expiry):
                os.environ["LEGAL_AI_UNTIL"] = expiry
                with self.assertLogs(level="ERROR") as logs:
                    self.assertNotEqual(main.main(), 0)
                self.assertIn("LEGAL_AI_UNTIL", str(logs.output))
        self.assertEqual(self.send.call_count, 4)
        self.analyze.assert_not_called()

    def test_unsafe_key_and_api_errors_fail_without_exposing_secrets(self):
        self.key.chmod(0o644)
        with self.assertLogs(level="ERROR") as logs:
            self.assertNotEqual(main.main(check_ai=True), 0)
        self.assertIn("600", str(logs.output))
        self.key.chmod(0o600)
        self.analyze.side_effect = requests.Timeout(self.key.read_text())
        self.digest.side_effect = self.originals
        with self.assertLogs(level="WARNING") as logs:
            self.assertNotEqual(main.main(), 0)
        self.assertNotIn(self.key.read_text(), str(logs.output))
        self.assertEqual(self.send.call_count, 2)

    def test_private_mode_analyzes_without_posting_and_disabled_mode_skips_ai(self):
        self.digest.side_effect = self.originals
        with patch.dict(os.environ, LEGAL_AI_WHATSAPP="0"):
            self.assertEqual(main.main(), 0)
        self.analyze.assert_called_once()
        self.assertEqual(self.send.call_count, 2)
        self.key.unlink()
        with patch.dict(os.environ, LEGAL_AI_ENABLED="0"):
            self.assertEqual(main.main(), 0)
        self.assertEqual(self.send.call_count, 4)
        self.analyze.assert_called_once()

    def test_cron_needs_only_existing_main_job_for_ai(self):
        jobs = Path("crontab_cmd.sh").read_text()
        self.assertIn("python main.py", jobs)
        self.assertNotIn("python legal_ai.py", jobs)
