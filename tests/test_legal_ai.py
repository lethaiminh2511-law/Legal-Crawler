import json
import os
import tempfile
import unittest
from unittest.mock import patch, Mock
import requests

import legal_ai as ai
import whatsapp_sender as sender
from crawlers.common.document_text import scan_document
if __package__:
    from .test_document_text import word, archive
else:
    from test_document_text import word, archive

QUOTE = "Nền tảng quảng cáo phải xác minh danh tính."
ITEM = dict(url="https://moj.gov.vn/example", title="Dự thảo", summary_raw=QUOTE)
RESULT = dict(summary="Dự thảo yêu cầu xác minh.", quote=QUOTE, impacts=[
    dict(role="ad_provider", level="direct", reason="Phải xác minh", quote=QUOTE)])


class LegalAI(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, LEGAL_AI_ENABLED="1", LEGAL_AI_DIR=tmp.name)
        env.start()
        self.addCleanup(env.stop)
        self.db = ai.connect()
        self.addCleanup(self.db.close)
        post = patch("requests.Session.post")
        self.post = post.start()
        self.addCleanup(post.stop)
        self.post.return_value.json.return_value = dict(status="completed", output=[
            dict(type="message", content=[dict(type="output_text", text=json.dumps(RESULT))])])

    def test_private_roles_cached_across_channels(self):
        for _ in range(2):
            self.assertIn(QUOTE, sender.format_crawled_item(ITEM))
        self.post.assert_not_called()
        self.assertTrue(ai.process(self.db, "mock"))
        self.assertFalse(ai.process(self.db, "mock"))
        report, = ai.reports(self.db, {"private-A":["ad_provider"], "private-B":["advertiser"]})
        self.assertEqual(list(report["clients"]), ["private-A"])
        request = self.post.call_args.kwargs["json"]
        self.assertNotIn("private-", str(request))
        self.assertFalse(request["store"])
        self.assertEqual(self.post.call_count, 1)

    def test_bad_quote(self):
        ai.enqueue(dict(ITEM, summary_raw="Không có căn cứ trong bài"))
        ai.process(self.db, "mock")
        report, = ai.reports(self.db, {})
        self.assertEqual(report["status"], "review")
        self.assertFalse(report["analysis"])

    def test_disabled(self):
        with patch.dict(os.environ, LEGAL_AI_ENABLED="0"):
            sender.format_crawled_item(ITEM)
        self.assertFalse(list(ai.reports(self.db, {})))

    def test_db_error_does_not_block_sender(self):
        with patch.object(ai, "connect", side_effect=PermissionError):
            self.assertIn(ITEM["url"], sender.format_crawled_item(ITEM))

    def test_limit(self):
        ai.enqueue(ITEM)
        with patch.object(ai, "LIMIT", 0):
            self.assertFalse(ai.process(self.db, "mock"))
        self.post.assert_not_called()

    def test_rate_limit(self):
        ai.enqueue(ITEM)
        ai.enqueue(dict(ITEM, url=ITEM["url"] + "2"))
        self.post.side_effect = requests.HTTPError(response=Mock(status_code=429))
        self.assertFalse(ai.process(self.db, "mock"))
        self.assertFalse(ai.process(self.db, "mock"))
        self.assertEqual(self.post.call_count, 1)

    def test_attachment(self):
        body = word("<w:t>" + "x " * 5500 + "dữ liệu cá nhân " + QUOTE + "</w:t>")
        result = scan_document(archive(("draft.docx", body)), "package.zip")
        self.assertIn(QUOTE, result["excerpt"])
        ai.enqueue(dict(ITEM, attachment_match=result), result["excerpt"])
        ai.process(self.db, "mock")
        report, = ai.reports(self.db, {})
        self.assertIn("draft.docx", report["scope"])
        self.assertEqual(report["status"], "ready")

    @patch.dict(os.environ, LEGAL_AI_WHATSAPP="1")
    def test_followup_only_after_delivery_and_ready(self):
        channels = {"main": "a", "test": "b"}
        with patch.object(sender, "try_send", side_effect=[True, False, True]):
            for name, channel in [*channels.items(), ("main", "a")]:
                sender.send_article(ITEM, name, channel)
        send = Mock(return_value=True)
        ai.deliver_notices(self.db, channels, send)
        send.assert_not_called()
        ai.process(self.db, "mock")
        for _ in range(2):
            ai.deliver_notices(self.db, channels, send)
        send.assert_called_once()
        message, name, channel = send.call_args.args
        self.assertEqual((name, channel), ("main", "a"))
        for text in ("Nhà cung cấp dịch vụ quảng cáo", "Trực tiếp", RESULT["summary"], ITEM["url"]):
            self.assertIn(text, message)
        for text in ("ad_provider", "direct", QUOTE):
            self.assertNotIn(text, message)
        self.assertEqual(set(ai.ROLES), set(ai.ROLE_NAMES))

    @patch.dict(os.environ, LEGAL_AI_WHATSAPP="1")
    def test_file_retry_per_channel(self):
        item = dict(ITEM, attachment_match={"file": "a.docx"})
        item["_ai_excerpt_id"] = ai.enqueue(item, QUOTE)
        channels = {"main": "a", "test": "b"}
        with patch.object(sender, "try_send", return_value=True):
            for name, channel in channels.items():
                sender.send_article(item, name, channel)
        ai.process(self.db, "mock")
        self.assertFalse(ai.process(self.db, "mock"))
        send = Mock(side_effect=[False, True, True])
        ai.deliver_notices(self.db, channels, send)
        ai.deliver_notices(self.db, channels, send)
        self.assertEqual(send.call_count, 2)
        with self.db:
            self.db.execute("UPDATE notices SET due=0")
        ai.deliver_notices(self.db, channels, send)
        self.assertEqual([c.args[2] for c in send.call_args_list], ["a", "b", "a"])
        self.assertIn("trích đoạn tệp đính kèm", send.call_args.args[0])
        self.assertEqual(self.post.call_count, 1)

    def test_private_only_and_failed_evidence(self):
        send = Mock()
        with patch.dict(os.environ, LEGAL_AI_WHATSAPP="0"), patch.object(sender, "try_send", return_value=True):
            sender.send_article(ITEM, "main", "a")
            ai.process(self.db, "mock")
        with patch.dict(os.environ, LEGAL_AI_WHATSAPP="1"), patch.object(sender, "try_send", return_value=True):
            sender.send_article(dict(ITEM, summary_raw="Thiếu căn cứ"), "main", "a")
            ai.process(self.db, "mock")
            ai.deliver_notices(self.db, {"main": "a"}, send)
        send.assert_not_called()

    def test_model_notice_only_on_ai_updates(self):
        notice = "_Phần tóm tắt và đánh giá dưới đây được thực hiện bởi trợ lý pháp lý ChatGPT 5.4 mini_"
        self.assertNotIn(notice, sender.article_text(ITEM))
        for scope in ("listing", "attachment excerpt: draft.pdf"):
            for result in (RESULT, dict(RESULT, impacts=[])):
                with self.subTest(scope=scope, impacts=bool(result["impacts"])):
                    message = ai.vietnamese_notice(ITEM["url"], scope, result)
                    self.assertEqual(message.count(notice), 1)
                    self.assertLess(message.index(notice), message.index("Tóm tắt"))

    def test_unknown_impact(self):
        text = ai.vietnamese_notice(ITEM["url"], "listing", dict(RESULT, impacts=[]))
        self.assertIn("Chưa đủ căn cứ", text)
