"""No outside requests: exercise listing matches through the real readers and AI queue."""
from contextlib import closing
from datetime import datetime
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urljoin

import requests

import date_watch
import document_watch
import legal_ai as ai
import whatsapp_sender as sender
from crawlers.common.dates import VN_TZ
from crawlers.common.priority import PRIORITY

if __package__:
    from .test_document_text import archive, word
else:
    from test_document_text import archive, word


NOW = datetime(2026, 12, 25, 10, tzinfo=VN_TZ)
QUOTE = "Đơn vị phải công bố thời hạn xử lý yêu cầu."
TITLE = "Dự thảo về bảo vệ dữ liệu cá nhân"
SUMMARY = "Bài đăng chỉ có thông báo mời góp ý."
CP = "https://vanban.chinhphu.vn/?pageid=27160&docid=12"
FILE = "https://datafiles.chinhphu.vn/du-thao.docx"


def item(url=CP, link=FILE):
    return dict(title=TITLE, published_at="2026-12-25", url=url, summary_raw=SUMMARY,
                attachment_urls=[link], source="Nguồn tin")


class AttachmentReviews(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, LEGAL_AI_ENABLED="1", LEGAL_AI_WHATSAPP="1",
                                     LEGAL_AI_DIR=str(self.root)))
        self.enterContext(patch.object(ai, "read_config", return_value=(None, "mock")))
        self.enterContext(patch.object(sender, "CHANNELS", {"main": "A", "test": "B"}))
        self.enterContext(patch.object(sender, "sleep"))
        self.send = self.enterContext(patch.object(sender, "try_send", return_value=True))
        self.download = self.enterContext(patch("crawlers.common.document_review.download_document",
            return_value=(word(f"<w:t>{QUOTE}</w:t>"), "main.docx")))
        self.post = self.enterContext(patch("requests.Session.post"))
        self.respond(QUOTE)

    def respond(self, quote):
        result = dict(summary="Tóm tắt đã kiểm tra.", impacts=[], quote=quote)
        self.post.return_value.json.return_value = dict(status="completed", output=[
            dict(type="message", content=[dict(type="output_text", text=json.dumps(result))])])

    def test_all_twelve_listing_matches_read_files_even_without_topic_in_body(self):
        urls = {
            "ca-drafts": "https://bocongan.gov.vn/chinh-sach-phap-luat/lay-y-kien-du-thao/a",
            "ct-laws": "https://moit.gov.vn/van-ban-phap-luat/a.html",
            "ct-drafts": "https://moit.gov.vn/du-thao-van-ban/b.html",
            "moj-appraisals": "https://moj.gov.vn/portal/tin-tuc/chi-tiet/c.html",
            "vh-drafts": "https://bvhttdl.gov.vn/y-kien-cho-van-ban-du-thao?dtid=42",
            "vh-laws": "https://bvhttdl.gov.vn/van-ban-quan-ly/1.htm",
            "mst-laws": "https://mst.gov.vn/van-ban-phap-luat/2.htm",
            "mst-drafts": "https://mst.gov.vn/van-ban-phap-luat/du-thao/3.htm",
            "mst-orders": "https://mst.gov.vn/van-ban-phap-luat/4.htm",
            "cp": CP, "cp-class1": "https://vanban.chinhphu.vn/he-thong-van-ban?docid=13",
            "vib": "https://vibonline.com.vn/du_thao/ghi-chu",
        }
        self.assertEqual(urls.keys(), PRIORITY.keys())
        for name, url in urls.items():
            with self.subTest(source=name):
                data = item(url, urljoin(url, "/draft.docx"))
                if not name.startswith("cp"):
                    data["download_urls"] = data.pop("attachment_urls")
                if name == "moj-appraisals":
                    data["category_url"] = PRIORITY[name]
                batch = sender.WhatsAppBatch()
                message = batch.prepare(data)
                self.assertIn("Tóm tắt đã kiểm tra.", message)
                self.assertEqual(batch.prepare(data), message)
                self.assertEqual(sender.WhatsAppBatch().prepare(data, cached_only=True), message)
                body = self.post.call_args.kwargs["json"]["input"]
                self.assertIn(QUOTE, body)
                self.assertNotIn(SUMMARY, body)
                self.assertIn(TITLE, body)
        self.assertEqual(self.download.call_count, 12)
        self.assertEqual(self.post.call_count, 12)

    def test_both_government_grids_digest_and_retry_reuse_one_analysis(self):
        self.send.side_effect = [True, False, True]
        date_watch.process("cp", [item()], self.root, NOW)
        date_watch.process("cp-class1", [item(CP + "&classid=1")], self.root, NOW)
        with closing(sqlite3.connect(self.root / "date_alerts.sqlite3")) as db, db:
            db.execute("UPDATE deliveries SET retry_after=0")
        sender.send_calendar_alerts([], self.root, NOW, retry_only=True)
        sender.send_calendar_alerts([item()], self.root, NOW)
        self.assertEqual(self.send.call_count, 3)
        self.assertEqual(len({call.args[0] for call in self.send.call_args_list}), 1)
        self.download.assert_called_once()
        self.post.assert_called_once()

    def test_sample_check_reads_one_attachment_without_ai_delivery_or_state(self):
        data = dict(item(), attachment_urls=[FILE, FILE + "?version=2"])
        with patch.dict(date_watch.PRIORITY, {"cp": PRIORITY["cp"]}, clear=True), \
                patch.object(date_watch, "get_listing", return_value=[data]):
            self.assertEqual(date_watch.poll_once(state_dir=self.root, now=NOW, check_documents=True), [])
            self.download.assert_called_once()
            self.download.return_value = (b"bad", "bad.pdf")
            self.assertEqual(date_watch.poll_once(state_dir=self.root, now=NOW, check_documents=True), ["cp"])
        self.assertFalse(list(self.root.iterdir()))
        self.post.assert_not_called()
        self.send.assert_not_called()

    def test_byte_limit_and_prohibition_on_evidence_across_two_files(self):
        data = dict(item(), attachment_urls=[FILE, FILE + "?version=2"])
        self.download.side_effect = [
            (word("<w:t>" + "Nội dung văn bản " * 1000 + "</w:t>"), "main.docx"),
            (word("<w:t>" + "Mẫu khai báo " * 1000 + "</w:t>"), "annex.docx"),
        ]
        self.assertIn(SUMMARY, sender.WhatsAppBatch().prepare(data))
        body = self.post.call_args.kwargs["json"]["input"]
        self.assertLessEqual(len(body.encode()), 16000)
        self.assertGreater(len(body.encode()), 15990)
        self.assertIn("Mẫu khai báo", body)
        self.assertIn("Nội dung văn bản", body)
        boundary = body.rindex("\n\n")
        self.respond(body[boundary - 18:boundary + 20])
        with self.assertRaisesRegex(ValueError, "Missing source evidence"):
            ai.analyze(body, "mock")

    def test_private_mode_keeps_original_and_queues_extracted_text(self):
        with patch.dict(os.environ, LEGAL_AI_WHATSAPP="0"):
            sender.send_calendar_alerts([item()], self.root, NOW)
            self.post.assert_not_called()
            self.assertIn(SUMMARY, self.send.call_args.args[0])
            ai.run_pending()
        self.download.assert_called_once()
        self.assertIn(QUOTE, self.post.call_args.kwargs["json"]["input"])

    def test_disabled_preview_other_news_and_unrelated_hosts_never_fetch(self):
        with patch.dict(os.environ, LEGAL_AI_ENABLED="0"):
            sender.WhatsAppBatch().prepare(item())
        sender.format_crawled_item(item())
        sender.WhatsAppBatch().prepare(item("https://moit.gov.vn/tin-tuc/article", "https://moit.gov.vn/f.pdf"))
        sender.WhatsAppBatch().prepare(item("https://moj.gov.vn/portal/tin-tuc/chi-tiet/d.html",
                                            "https://moj.gov.vn/file.pdf"))
        sender.WhatsAppBatch().prepare(item(link="https://moit.gov.vn/foreign.pdf"))
        self.download.assert_not_called()

    def test_bad_file_cannot_hide_main_text_or_other_documents(self):
        extra = FILE.replace("du-thao", "phu-luc")
        data = dict(item(), download_urls=[extra, FILE + "?bad", extra])
        self.download.side_effect = [
            requests.Timeout(),
            (archive(("1.docx", word("<w:t>Điều 1. Phạm vi điều chỉnh.</w:t>")),
                     ("2.docx", word("<w:t>" + "a " * 12000 + "Dữ liệu cá nhân " + QUOTE + "</w:t>"))), "draft.zip"),
            (word("<w:t>Thông tin tại phụ lục kèm theo.</w:t>"), "appendix.docx"),
        ]
        self.assertIn("Tóm tắt đã kiểm tra.", sender.WhatsAppBatch().prepare(data))
        body = self.post.call_args.kwargs["json"]["input"]
        self.assertLessEqual(len(body.encode()), 16000)
        for part in ("Phạm vi điều chỉnh", QUOTE, "phụ lục kèm theo"):
            self.assertIn(part, body)
        self.assertEqual(self.download.call_args_list[-1].args[0], extra)
        self.assertEqual(self.download.call_count, 3)
        self.post.assert_called_once()

    def test_title_alone_is_not_document_evidence(self):
        self.respond(TITLE)
        self.assertEqual(sender.WhatsAppBatch().prepare(item()), sender.article_text(item()))
        with closing(ai.connect()) as db:
            report, = ai.reports(db, {})
        self.assertEqual(report["status"], "review")

    def test_no_readable_document_falls_back_without_misleading_analysis(self):
        self.download.return_value = (b"bad", "bad.pdf")
        sender.send_calendar_alerts([item()], self.root, NOW)
        self.assertEqual(self.send.call_count, 2)
        self.assertIn(SUMMARY, self.send.call_args.args[0])
        self.post.assert_not_called()
        self.download.assert_called_once()

    def test_parallel_sender_waits_for_attachment_reader_without_holding_db_lock(self):
        def competing_sender(link, **kwargs):
            with self.assertRaises(ai.ReviewInProgress):
                sender.WhatsAppBatch().prepare(item())
            return word(f"<w:t>{QUOTE}</w:t>"), "main.docx"
        self.download.side_effect = competing_sender
        message = sender.WhatsAppBatch().prepare(item())
        self.assertIn("Tóm tắt đã kiểm tra.", message)
        self.assertEqual(sender.WhatsAppBatch().prepare(item()), message)
        self.download.assert_called_once()
        self.post.assert_called_once()

    def test_changed_files_and_expired_reader_can_be_retried(self):
        batch = sender.WhatsAppBatch()
        self.assertIn("Tóm tắt đã kiểm tra.", batch.prepare(item()))
        changed = item(link=FILE + "?version=2")
        self.assertEqual(batch.prepare(changed, cached_only=True), sender.article_text(changed))
        with closing(ai.connect()) as db, db:
            db.execute("UPDATE jobs SET status='reading', due=0, result=NULL")
        self.assertIn("Tóm tắt đã kiểm tra.", sender.WhatsAppBatch().prepare(item()))
        self.assertIn("Tóm tắt đã kiểm tra.", sender.WhatsAppBatch().prepare(changed))
        self.assertEqual(self.post.call_count, 3)

    def test_spreadsheets_do_not_consume_download_budget(self):
        data = dict(item(), attachment_urls=[FILE + str(i) + ".xlsx" for i in range(6)] + [FILE])
        self.assertIn("Tóm tắt đã kiểm tra.", sender.WhatsAppBatch().prepare(data))
        self.download.assert_called_once()
        self.assertEqual(self.download.call_args.args[0], FILE)

    def test_exhausted_quota_skips_new_download_but_keeps_cached_review(self):
        with patch.object(ai, "LIMIT", 1):
            self.assertIn("Tóm tắt đã kiểm tra.", sender.WhatsAppBatch().prepare(item()))
            batch = sender.WhatsAppBatch()
            new = item(link=FILE + "?version=2")
            self.assertEqual(batch.prepare(new), sender.article_text(new))
            self.assertTrue(batch.reviews.stats.quota_reached)
            self.assertIn("Tóm tắt đã kiểm tra.", batch.prepare(item()))
        self.download.assert_called_once()
        self.post.assert_called_once()

    def test_failed_detail_gets_another_poll_before_consuming_the_alert(self):
        listing = dict(item(), attachment_urls=[])
        with patch.object(date_watch.time, "sleep"):
            date_watch.process("cp", [listing], self.root, NOW, enrich=Mock(side_effect=requests.Timeout()))
            self.send.assert_not_called()
            date_watch.process("cp", [listing], self.root, NOW, enrich=lambda row: item())
        self.download.assert_called_once()
        self.assertEqual(self.send.call_count, 2)
        self.assertIn(QUOTE, self.post.call_args.kwargs["json"]["input"])

    def test_failed_vib_detail_with_declared_files_does_not_analyze_listing(self):
        row = dict(item("https://vibonline.com.vn/du_thao/test"), attachment_urls=[], attachment_count=2)
        self.assertEqual(sender.WhatsAppBatch().prepare(row), sender.article_text(row))
        self.post.assert_not_called()
        self.download.assert_not_called()

    def test_per_source_delivery_reads_appraisal_attachments_before_first_send(self):
        url = "https://moj.gov.vn/portal/tin-tuc/chi-tiet/test.html"
        data = dict(item(url, "https://portalmedia.moj.gov.vn/files/test.docx"),
                    category_url=PRIORITY["moj-appraisals"])
        history = self.root / "moj_alerts.sqlite3"
        sender.send_appraisal_alerts([data], history, NOW)
        sender.send_appraisal_alerts([data], history, NOW)
        self.assertEqual(self.send.call_count, 2)
        self.download.assert_called_once()
        self.post.assert_called_once()
        self.assertIn("Tóm tắt đã kiểm tra.", self.send.call_args.args[0])

    def test_file_only_match_keeps_the_existing_worker_evidence(self):
        data = dict(item(), title="Dự thảo Nghị định")
        date_watch.process("cp", [data], self.root, NOW)
        self.send.assert_not_called()
        with patch.object(document_watch, "download_document", return_value=(
                word(f"<w:t>Dữ liệu cá nhân. {QUOTE}</w:t>"), "draft.docx")) as download:
            document_watch.poll_once(state_dir=self.root, now=NOW)
        download.assert_called_once()
        self.download.assert_not_called()
        self.post.assert_called_once()
        self.assertIn(QUOTE, self.post.call_args.kwargs["json"]["input"])
        self.assertEqual(self.send.call_count, 2)
