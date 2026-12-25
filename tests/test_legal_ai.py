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
        self.enterContext(patch.dict(os.environ, LEGAL_AI_ENABLED="1", LEGAL_AI_WHATSAPP="1",
                                     LEGAL_AI_DIR=tmp.name))
        self.enterContext(patch.object(ai, "read_config", return_value=(None, "mock")))
        self.db = ai.connect()
        self.addCleanup(self.db.close)
        self.post = self.enterContext(patch("requests.Session.post"))
        self.respond(RESULT)

    def respond(self, result):
        self.post.return_value.json.return_value = dict(status="completed", output=[
            dict(type="message", content=[dict(type="output_text", text=json.dumps(result))])])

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

    def test_verified_review_replaces_raw_summary_and_is_reused(self):
        item = dict(ITEM, source="Báo Chính phủ")
        batch = sender.WhatsAppBatch()
        message = batch.prepare(item)
        self.assertEqual(message, batch.prepare(item))
        self.assertEqual(message, sender.WhatsAppBatch().prepare(item, cached_only=True))
        self.assertEqual(message, sender.WhatsAppBatch().prepare(item))
        self.assertEqual(self.post.call_count, 1)
        self.assertEqual(message.count("📝 *Tóm tắt*"), 1)
        self.assertEqual(message.count("🎯 *Tác động dự kiến*"), 1)
        self.assertEqual(message.count(ITEM["url"]), 1)
        for text in (item["title"], item["source"], RESULT["summary"], "Nhà cung cấp dịch vụ quảng cáo",
                     "Trực tiếp", RESULT["impacts"][0]["reason"]):
            self.assertIn(text, message)
        for text in ("ad_provider", "direct", QUOTE, "Phạm vi đọc", "Phân tích sơ bộ bằng AI"):
            self.assertNotIn(text, message)
        self.assertEqual(set(ai.ROLES), set(ai.ROLE_NAMES))

    def test_changed_body_cannot_reuse_review_for_same_url(self):
        batch = sender.WhatsAppBatch()
        self.assertIn(RESULT["summary"], batch.prepare(ITEM))
        changed = dict(ITEM, summary_raw="Nội dung mới của bản dự thảo.")
        self.assertEqual(batch.prepare(changed, cached_only=True), sender.article_text(changed))
        self.assertEqual(self.post.call_count, 1)

    def test_unverified_impact_falls_back_for_entire_message(self):
        bad = dict(RESULT["impacts"][0], quote="Trích dẫn này không có trong nguồn.")
        self.respond(dict(RESULT, impacts=[bad]))
        batch = sender.WhatsAppBatch()
        for _ in range(2):
            self.assertEqual(batch.prepare(ITEM), sender.article_text(ITEM))
        self.assertEqual(self.post.call_count, 1)
        report, = ai.reports(self.db, {})
        self.assertEqual(report["status"], "review")

    def test_temporary_failure_reuses_source_summary_across_channels(self):
        self.post.side_effect = requests.Timeout()
        batch = sender.WhatsAppBatch()
        for _ in range(2):
            self.assertEqual(batch.prepare(ITEM), sender.article_text(ITEM))
        self.assertEqual(self.post.call_count, 1)
        report, = ai.reports(self.db, {})
        self.assertEqual(report["status"], "pending")

    def test_private_mode_never_publishes_cached_analysis(self):
        ai.enqueue(ITEM)
        ai.process(self.db, "mock")
        with patch.dict(os.environ, LEGAL_AI_WHATSAPP="0"):
            self.assertEqual(sender.WhatsAppBatch().prepare(ITEM), sender.article_text(ITEM))
        self.assertEqual(self.post.call_count, 1)

    def test_attachment_review_keeps_topics_and_unique_downloads(self):
        file_url = "https://vibonline.com.vn/files/ho-so.zip"
        other = "https://vibonline.com.vn/files/phu-luc.pdf"
        item = dict(ITEM, url="https://vibonline.com.vn/du_thao/example",
                    summary_raw="Mô tả gốc " + file_url,
                    download_urls=[other, file_url, other],
                    attachment_match=dict(source="vib", url=file_url, file="ho-so.zip / draft.docx",
                                          topics=["dữ liệu cá nhân"]))
        item["_ai_excerpt_id"] = ai.enqueue(item, "dữ liệu cá nhân " + QUOTE)
        message = sender.WhatsAppBatch().prepare(item)
        self.assertIn(QUOTE, self.post.call_args.kwargs["json"]["input"])
        self.assertEqual(message.count("📝 *Tóm tắt*"), 1)
        self.assertIn(RESULT["summary"], message)
        self.assertIn("🔎 *Khớp trong tệp*\ndraft.docx\ndữ liệu cá nhân", message)
        self.assertIn("📎 *Tải xuống*\n" + file_url + "\n" + other, message)
        for link in (file_url, other, item["url"]):
            self.assertEqual(message.count(link), 1)
        for text in ("Phạm vi đọc", "Mô tả gốc", QUOTE):
            self.assertNotIn(text, message)

    def test_attachment_quote_in_listing_but_absent_from_excerpt_is_rejected(self):
        item = dict(ITEM, attachment_match={"file": "draft.docx"})
        item["_ai_excerpt_id"] = ai.enqueue(item, "Tệp đính kèm chỉ nêu ngày họp.")
        self.assertEqual(sender.WhatsAppBatch().prepare(item), sender.article_text(item))
        self.assertNotIn(QUOTE, self.post.call_args.kwargs["json"]["input"])
        report, = ai.reports(self.db, {})
        self.assertEqual(report["status"], "review")

    def test_missing_or_foreign_excerpt_id_cannot_publish_another_review(self):
        uid = ai.enqueue(dict(ITEM, attachment_match={"file": "draft.docx"}), QUOTE)
        ai.process(self.db, "mock")
        batch = sender.WhatsAppBatch()
        self.assertIn(RESULT["summary"], batch.prepare(dict(ITEM, _ai_excerpt_id=uid)))
        for wrong_id in (uid, "missing"):
            with self.subTest(excerpt=wrong_id):
                item = dict(ITEM, url="https://example.org/other", summary_raw="Mô tả khác.",
                            _ai_excerpt_id=wrong_id)
                self.assertEqual(batch.prepare(item), sender.article_text(item))
        self.assertEqual(self.post.call_count, 1)

    def test_no_impact_goes_straight_from_summary_to_details(self):
        self.respond(dict(RESULT, impacts=[]))
        message = sender.WhatsAppBatch().prepare(ITEM)
        self.assertEqual(message, sender.WhatsAppBatch().prepare(ITEM, cached_only=True))
        self.assertNotIn("🎯", message)
        self.assertNotIn("Chưa đủ căn cứ", message)
        self.assertIn(f"📝 *Tóm tắt*\n{RESULT['summary']}\n\n🔗 *Chi tiết*", message)
        self.assertEqual(message.count(RESULT["summary"]), 1)
        self.assertEqual(message.count(ITEM["url"]), 1)
        self.assertNotIn("Phạm vi đọc", message)
        self.assertNotIn(QUOTE, message)

    def test_legacy_pending_notices_never_trigger_a_followup(self):
        uid = ai.enqueue(ITEM)
        with self.db:
            self.db.execute("""CREATE TABLE IF NOT EXISTS notices(
                job TEXT REFERENCES jobs(id) ON DELETE CASCADE, channel TEXT,
                sent INTEGER DEFAULT 0, attempts INTEGER DEFAULT 0, due INTEGER DEFAULT 0,
                PRIMARY KEY(job,channel))""")
            self.db.execute("INSERT INTO notices(job,channel) VALUES (?,?)", (uid, "a"))
        with patch.object(sender, "try_send") as send:
            self.assertEqual(ai.run_pending(), 0)
            self.assertEqual(ai.run_pending(), 0)
            message = sender.WhatsAppBatch().prepare(ITEM, cached_only=True)
        send.assert_not_called()
        self.assertIn(RESULT["summary"], message)
        self.assertEqual(self.post.call_count, 1)
