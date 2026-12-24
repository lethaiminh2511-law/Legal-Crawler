import json
import sqlite3
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import requests

import legal_ai
import weekly_digest as weekly
import whatsapp_sender as sender
from crawlers.common.dates import VN_TZ
from crawlers.moj import APPRAISAL_URL


END = datetime(2026, 12, 27, 23, tzinfo=VN_TZ)
ARTICLE = dict(title="Góp ý dự thảo về quyền tác giả", url="https://example.org/bai/1",
               summary_raw="Cơ quan soạn thảo lấy ý kiến về cấp phép sử dụng tác phẩm.")
RESULT = dict(summary="Dự thảo đề xuất sửa điều kiện cấp phép.",
              impacts=[dict(role="streaming", level="possible",
                            reason="Cần rà soát quyền phát trực tuyến.", quote="Không gửi trích đoạn")],
              clients={"KH01": "bí mật"})


class WeeklyDigest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(weekly, "STATE", root / "weekly.db"))
        self.enterContext(patch.dict(os.environ, LEGAL_WEEKLY_CHANNEL="main", LEGAL_AI_DIR=str(root / "ai"),
                                    LEGAL_AI_ENABLED="1", LEGAL_AI_WHATSAPP="1"))
        self.root = root
        self.enterContext(patch.object(sender, "sleep"))
        self.enterContext(patch.object(sender, "CHANNELS", {"main": "a", "test": "b"}))
        self.enterContext(patch.object(weekly, "datetime", wraps=datetime)).now.return_value = END - timedelta(minutes=1)
        self.enterContext(patch.object(legal_ai, "read_config", return_value=(None, "offline")))
        self.db = weekly.connect()
        self.addCleanup(self.db.close)
        self.send = Mock(return_value={"success": True})

    def put(self, item=ARTICLE, when=END-timedelta(minutes=1), analysis=None, channel="a"):
        weekly.record(item, analysis, "main", channel, when)

    def run_at(self, now=END):
        return weekly.dispatch(self.db, "a", now, self.send)

    def deliver(self, articles, now=END-timedelta(minutes=1)):
        return sender.send_crawled_info_to_whatsapp(articles, now=now, history_path=self.root / "moj.db")

    def test_only_confirmed_alerts_in_chosen_channel(self):
        with patch.object(sender, "try_send", side_effect=[False, True, True]) as post, patch.dict(
                os.environ, LEGAL_AI_ENABLED="0"):
            report = self.deliver([ARTICLE], END-timedelta(minutes=10))
            self.assertEqual((report.sent, report.failed), (1, 1))
            self.assertEqual(self.db.execute("SELECT COUNT(*) FROM stories").fetchone()[0], 0)
            self.assertEqual(self.deliver([]).sent, 1)
            self.assertEqual([call.args[-1] for call in post.call_args_list], ["a", "b", "a"])
            row, = self.db.execute("SELECT * FROM stories")
            self.assertEqual(row["url"], ARTICLE["url"])
            self.assertIsNone(row["analysis"])

    def test_legacy_database_with_no_public_snapshot(self):
        path = self.root / "old"
        path.mkdir()
        db = sqlite3.connect(path / weekly.STATE.name)
        db.execute("""CREATE TABLE stories(channel,doc,delivered,title,url,summary,topics,job,
                     PRIMARY KEY(channel,doc,delivered))""")
        db.execute("INSERT INTO stories VALUES ('a','d',?,'t','url','legacy','[]','old-id')",
                   (int(END.timestamp()) - 1,))
        db.commit()
        db.close()
        db = weekly.connect(path)
        self.addCleanup(db.close)
        with patch.object(legal_ai, "connect", side_effect=AssertionError):
            story, = weekly.stories(db, "a", END)
        self.assertEqual(story["summary"], "legacy")
        self.assertIsNone(story["analysis"])

    def test_appraisal_and_regular_alert_have_distinct_public_analysis(self):
        app = dict(ARTICLE, category_url=APPRAISAL_URL, url="https://example.org/app",
                   published_at=(END-timedelta(minutes=2)).isoformat())
        regular = dict(ARTICLE, title="Trí tuệ nhân tạo")
        with patch.object(legal_ai, "analyze", side_effect=[RESULT, dict(RESULT, summary="Bản thứ hai")]) as ai, \
                patch.object(sender, "try_send", return_value=True) as post:
            self.assertEqual(self.deliver([app, regular]).sent, 4)
            self.assertEqual(self.deliver([app, regular]).sent, 0)
            self.run_at()
        self.assertEqual(ai.call_count, 2)
        self.assertEqual(post.call_count, 4)
        stories = {s["url"]: s["analysis"]["summary"] for s in weekly.stories(self.db, "a", END)}
        self.assertEqual(stories, {app["url"]: RESULT["summary"], ARTICLE["url"]: "Bản thứ hai"})
        for row in self.db.execute("SELECT analysis FROM stories"):
            data = json.loads(row[0])
            self.assertEqual(set(data), {"summary", "impacts"})
            self.assertEqual(set(data["impacts"][0]), {"role", "level", "reason"})

    def test_weekly_starting_retry_and_other_422_requires_check(self):
        response = requests.Response()
        response.status_code = 422
        response._content = b'{"status":"STARTING"}'
        self.send.side_effect = [requests.HTTPError(response=response), {"id": "ok"}]
        self.assertEqual(self.run_at(), "pending")
        self.assertIsNone(self.run_at(END + timedelta(minutes=4)))
        self.assertEqual(self.run_at(END + timedelta(minutes=5)), "sent")
        self.assertIsNone(self.run_at(END + timedelta(minutes=10)))
        self.assertEqual(self.send.call_count, 2)
        response._content = b'{"status":"SCAN_QR_CODE"}'
        self.send.side_effect = requests.HTTPError(response=response)
        self.assertEqual(self.run_at(END + weekly.WEEK), "check")
        self.assertIsNone(self.run_at(END + weekly.WEEK + timedelta(minutes=5)))

    def test_test_channel_empty_notice_never_in_digest(self):
        with patch.dict(os.environ, LEGAL_WEEKLY_CHANNEL="test"), patch.object(
                sender, "try_send", return_value=True):
            self.assertEqual(self.deliver([]).sent, 1)
        self.assertEqual(weekly.stories(self.db, "b", END), [])

    def test_vietnam_time_and_single_delivery_even_if_restarted(self):
        self.put()
        for offset in [-86400, -3600, -1, 3600, 86400]:
            self.run_at(END+timedelta(seconds=offset))
        self.send.assert_not_called()
        self.assertEqual(self.run_at(END.astimezone(timezone.utc)), "sent")
        db2 = weekly.connect()
        self.addCleanup(db2.close)
        weekly.dispatch(db2, "a", END+timedelta(minutes=5), self.send)
        self.send.assert_called_once()
        text, channel = self.send.call_args.args
        self.assertEqual(channel, "a")
        self.assertIn("23h 20/12/2026 – 23h 27/12/2026", text)
        self.assertIn(weekly.HEADING, text)

    def test_consecutive_windows_channel_and_duplicates(self):
        start = END-weekly.WEEK
        self.put(dict(ARTICLE, url="https://example.org/old"), start-timedelta(seconds=1))
        self.put(ARTICLE, start)
        self.put(dict(ARTICLE, url=ARTICLE["url"] + "?utm_source=news#ref"), start+timedelta(hours=1))
        self.put(dict(ARTICLE, url="https://example.org/other"), channel="b")
        self.put(dict(ARTICLE, url="https://example.org/next"), END)
        self.put(dict(ARTICLE, url="https://example.org/late"), END+timedelta(minutes=10))
        rows = weekly.stories(self.db, "a", END)
        self.assertEqual(len(rows), 1)
        self.assertIn("utm_source", rows[0]["url"])
        rows = weekly.stories(self.db, "a", END+weekly.WEEK)
        self.assertEqual(len(rows), 2)
        self.assertTrue(rows[-1]["url"].endswith("/next"))

    def seed_ai(self, status="ready", channel="a"):
        uid = legal_ai.enqueue(ARTICLE)
        db = legal_ai.connect()
        self.addCleanup(db.close)
        with db:
            db.execute("UPDATE jobs SET status=?, result=? WHERE id=?", (status, json.dumps(RESULT), uid))
        with patch.object(sender, "CHANNELS", {"main": channel}), patch.object(
                sender, "try_send", return_value=True):
            self.assertEqual(self.deliver([ARTICLE]).sent, 1)

    def test_summary_impact_numbering_no_profiles_no_new_ai_call(self):
        self.seed_ai()
        self.put(dict(ARTICLE, title="Tin về bản quyền", url="https://example.org/2"))
        self.put(dict(ARTICLE, title="Quản lý trí tuệ nhân tạo", url="https://example.org/3"))
        with patch.object(legal_ai, "analyze", side_effect=AssertionError):
            self.run_at()
        text = self.send.call_args.args[0]
        self.assertIn("· 3 tin\n\n*Lĩnh vực 1", text)
        self.assertIn("Lĩnh vực 1 · Trí tuệ nhân tạo", text)
        self.assertIn("Lĩnh vực 2 · Sở hữu trí tuệ", text)
        self.assertEqual(text.count("\n\n1. *"), 2)
        self.assertIn("2. *" + ARTICLE["title"], text)
        for expected in (ARTICLE["url"], RESULT["summary"], "Nhà cung cấp dịch vụ phát trực tuyến",
                         "Cần rà soát quyền phát trực tuyến.", "có thể chịu tác động"):
            self.assertIn(expected, text)
        for private in ("KH01", "bí mật", "streaming", "Không gửi trích đoạn"):
            self.assertNotIn(private, text)

    def test_no_private_or_unverified_results(self):
        for status, channel, enabled in (("ready", "b", "1"), ("review", "a", "1"), ("ready", "a", "0")):
            with self.subTest(status=status, channel=channel, enabled=enabled):
                with self.db:
                    self.db.execute("DELETE FROM stories")
                (self.root / "date_alerts.sqlite3").unlink(missing_ok=True)
                if channel != "a":
                    self.put()
                self.seed_ai(status, channel)
                with patch.dict(os.environ, LEGAL_AI_WHATSAPP=enabled):
                    text = weekly.render(weekly.stories(self.db, "a", END), END)
                self.assertIn(ARTICLE["summary_raw"], text)
                self.assertNotIn(RESULT["summary"], text)
                self.assertIn("Chưa có đánh giá tác động", text)

    def test_bad_analysis_falls_back_to_source(self):
        self.seed_ai()
        with self.db:
            self.db.execute("UPDATE stories SET analysis=?", (json.dumps(dict(RESULT, impacts=[{}])),))
        self.run_at()
        message = self.send.call_args.args[0]
        self.assertIn(ARTICLE["summary_raw"], message)
        self.assertNotIn(RESULT["summary"], message)

    def test_storage_failure_does_not_retry_original(self):
        with patch.object(weekly, "connect", side_effect=OSError), patch.object(
                sender, "try_send", return_value=True) as original, self.assertLogs(level="ERROR"):
            with patch.object(sender, "CHANNELS", {"main": "a"}), patch.dict(os.environ, LEGAL_AI_ENABLED="0"):
                self.assertEqual(self.deliver([ARTICLE]).sent, 1)
                self.assertEqual(self.deliver([ARTICLE]).sent, 0)
        original.assert_called_once()

    def test_empty_week(self):
        self.run_at()
        self.assertIn("Chưa ghi nhận tin mới", self.send.call_args.args[0])

    def test_overflow_one_message_no_broken_links(self):
        for i in range(35):
            self.put(dict(ARTICLE, url="https://example.org/" + str(i) + "/full",
                          title="Quảng cáo" if i == 0 else "Sở hữu trí tuệ"))
        weekly.dispatch(self.db, "a", END, self.send, budget=950)
        self.send.assert_called_once()
        text = self.send.call_args.args[0]
        self.assertLessEqual(len(text), 950)
        self.assertIn("Quảng cáo", text)
        self.assertIn("Sở hữu trí tuệ", text)
        self.assertIn("Còn ", text)
        for line in text.splitlines():
            if line.startswith("🔗"):
                self.assertTrue(line.endswith("/full"))

    def test_limited_retries_and_unknown_delivery(self):
        self.send.side_effect = requests.ConnectTimeout()
        for minute in (0, 1, 5, 10, 15, 55):
            self.run_at(END+timedelta(minutes=minute))
        self.assertEqual(self.send.call_count, 3)
        self.send.side_effect = requests.ReadTimeout()
        self.assertEqual(self.run_at(END+weekly.WEEK), "check")
        self.run_at(END+weekly.WEEK+timedelta(minutes=10))
        self.assertEqual(self.send.call_count, 4)

    def test_scheduled_cli_and_cron_gate(self):
        lines = Path("crontab_cmd.sh").read_text().splitlines()
        scheduled = [line for line in lines if "weekly_digest.py --scheduled" in line]
        self.assertEqual(len(scheduled), 1)
        self.assertTrue(scheduled[0].startswith("*/5 * * * * "))
        self.assertFalse(any("legal_ai.py" in line for line in lines))
        self.put()
        with patch("sys.argv", ["weekly_digest.py", "--scheduled"]), patch.object(
                sender, "send_whatsapp_text", return_value={"id": "ok"}) as post:
            for offset in (-1, 0, 300, 3600):
                weekly.datetime.now.return_value = END + timedelta(seconds=offset)
                weekly.main()
                self.assertEqual(post.call_count, int(offset >= 0))
        self.assertEqual(post.call_args.args[1], "a")
        self.assertIn(ARTICLE["url"], post.call_args.args[0])

    def test_preview_never_sends(self):
        with patch("sys.argv", ["weekly_digest.py", "--preview"]), patch("builtins.print") as output, \
                patch.object(sender, "send_whatsapp_text") as post:
            weekly.main()
        output.assert_called_once()
        post.assert_not_called()
        self.assertFalse(self.db.execute("SELECT 1 FROM editions").fetchone())
