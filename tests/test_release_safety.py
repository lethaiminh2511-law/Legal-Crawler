"""Regression cases for the scheduled crawler and both WhatsApp queues."""
from contextlib import chdir
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import requests
import main
import whatsapp_sender as sender
from crawlers.moj import APPRAISAL_URL

NOW = datetime(2026, 12, 24, 14, 55, tzinfo=sender.VN_TZ)
ITEM = dict(title="Dự thảo về trí tuệ nhân tạo", url="https://example.org/demo")


class ScheduledDelivery(unittest.TestCase):
    def setUp(self):
        self.enterContext(chdir(self.enterContext(tempfile.TemporaryDirectory())))
        self.enterContext(patch.dict(os.environ, LEGAL_AI_ENABLED="0"))
        self.enterContext(patch.object(sender, "CHANNELS", {"main": "A", "test": "B"}))
        self.enterContext(patch.object(sender, "sleep"))
        self.send = self.enterContext(patch.object(sender, "send_whatsapp_text", return_value={"id": "ok"}))

    def test_scheduled_overlap_at_all_four_boundaries(self):
        for hour, next_hour in [(9, 14), (14, 16), (16, 21), (21, 9)]:
            with self.subTest(hour=hour):
                posted = NOW.replace(hour=hour, minute=59)
                run = NOW.replace(hour=next_hour) + timedelta(days=int(next_hour < hour))
                item = dict(ITEM, published_at=posted.isoformat())
                self.assertEqual(sender.filter_items_by_window([item], "auto", run), [item])
                self.assertEqual(sender.filter_items_by_window([item], sender.resolve_window("auto", run), run), [])

    def test_overlapping_runs_send_once_per_channel(self):
        Path("test_articles.json").write_text(json.dumps([dict(ITEM, published_at="2026-12-24 09:55")]))
        with patch.object(sender, "datetime", wraps=datetime) as clock:
            for hour in (9, 14, 14):
                clock.now.return_value = NOW.replace(hour=hour)
                self.assertEqual(sender.main([]), 0)
        self.assertEqual([c.args[1] for c in self.send.call_args_list if ITEM["url"] in c.args[0]], ["A", "B"])

    def test_late_item_enters_auto_sender(self):
        Path("test_articles.json").write_text(json.dumps([dict(ITEM, published_at="2026-12-24 09:59")]))
        with patch.object(sender, "datetime", wraps=datetime) as clock:
            clock.now.return_value = NOW
            self.assertEqual(sender.main([]), 0)
        self.assertEqual([c.args[1] for c in self.send.call_args_list if ITEM["url"] in c.args[0]], ["A", "B"])

    def test_source_failure_not_a_success_or_empty_digest(self):
        Path("test_articles.json").write_text("[]")
        for results in ([True, False], [False, True], [False, False]):
            with self.subTest(results=results), patch.object(main, "run_crawlers", side_effect=results), \
                    patch.object(main, "run_whatsapp_sender",
                                 side_effect=lambda incomplete=False: sender.main(["--incomplete"] if incomplete else [])):
                self.assertEqual(main.main(), 4)
                self.send.assert_not_called()
        self.assertEqual(sender.main([]), 0)
        self.send.assert_called_once_with("Không có thông tin mới được crawl.", "B")

    def test_missing_outputs_are_not_an_empty_digest(self):
        self.assertEqual(sender.main([]), 4)
        self.send.assert_not_called()

    def test_bad_json_and_rows_do_not_block_valid_items(self):
        Path("a_articles.json").write_text("[")
        Path("b_articles.json").write_text(json.dumps([None, {"title": {}}, dict(ITEM, url="http://[")]))
        Path("c_articles.json").write_text(json.dumps([dict(ITEM, download_urls=[{}]), ITEM]))
        self.assertEqual(sender.main([]), 4)
        self.assertEqual([c.args[1] for c in self.send.call_args_list], ["A", "B"])
        self.assertTrue(all(ITEM["url"] in c.args[0] for c in self.send.call_args_list))

    def test_damaged_empty_feed_never_announced_as_empty(self):
        Path("a_articles.json").write_bytes(b"\xff")
        Path("b_articles.json").write_text("{}")
        self.assertEqual(sender.main([]), 4)
        self.send.assert_not_called()

    def test_appraisal_vanished_from_feed_recovers_only_failed_channel(self):
        item = dict(ITEM, category_url=APPRAISAL_URL, published_at=NOW.isoformat())
        self.send.side_effect = [requests.ConnectTimeout(), {"id": "ok"}, {"id": "recovered"}]
        result = sender.send_crawled_info_to_whatsapp([item], now=NOW)
        self.assertEqual((result.sent, result.failed), (1, 1))
        result = sender.send_crawled_info_to_whatsapp([], now=NOW + timedelta(days=1))
        self.assertEqual((result.sent, result.failed), (1, 0))
        self.assertEqual(self.send.call_args.args[1], "A")
        self.assertIn(ITEM["url"], self.send.call_args.args[0])
