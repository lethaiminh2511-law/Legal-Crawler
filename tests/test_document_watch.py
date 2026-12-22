import io
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

import requests

import date_watch
import document_watch as worker
import moj_watch
import whatsapp_sender as sender
from crawlers import moj, vibonline
from crawlers.common.document_queue import enqueue_documents, open_queue
from crawlers.common.priority import PRIORITY

NOW = datetime(2026, 12, 22, 23, 59, tzinfo=moj.VN_TZ)
MOJ = "https://moj.gov.vn/portal/tin-tuc/chi-tiet/abc.html"
FILE = "https://portalmedia.moj.gov.vn/files/draft.zip"
CP = "https://vanban.chinhphu.vn/?pageid=27160&docid=2026"
LINK = "https://datafiles.chinhphu.vn/test.docx"


def pack(name, body):
    data = io.BytesIO()
    with ZipFile(data, "w") as archive:
        archive.writestr(name, body)
    return data.getvalue()


def docx(text):
    return pack("word/document.xml", '<w:document xmlns:w="urn:w"><w:p><w:t>' + text + '</w:t></w:p></w:document>')


def row(url=CP, file=LINK, posted="2026-12-22"):
    return {"title": "Dự thảo Nghị định", "summary_raw": "Đang lấy ý kiến", "url": url,
            "source": "Cổng thông tin", "published_at": posted, "attachment_urls": [file]}


class DocumentAlerts(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        self.enterContext(patch.object(sender, "sleep"))
        self.enterContext(patch.object(date_watch.time, "sleep"))
        self.enterContext(patch.object(sender, "CHANNELS", {"main": "main", "second": "second"}))
        self.send = self.enterContext(patch.object(sender, "send_whatsapp_text", return_value={"id":1}))
        self.download = self.enterContext(patch.object(worker, "download_document", return_value=(
            pack("folder/Phụ lục.docx", docx("Công nghiệp bán dẫn")), "file.zip")))

    def drain(self, minutes=1):
        return worker.poll_once(state_dir=self.state, now=NOW + timedelta(minutes=minutes))

    def test_moj_through_real_listing_cache_queue_and_retries_after_midnight(self):
        listing = ('<div class="tin-item"><a href="/portal/tin-tuc/chi-tiet/abc.html">Dự thảo Nghị định</a>'
                   '<p class="text-muted">22/12/2026</p></div>')
        detail = ('<div data-role="content">Mô tả gốc</div>'
                  f'<div class="file-dinhkem"><a href="{FILE}">Tải</a></div>')
        def fetch(session, url):
            if "pageNumber" in url:
                return listing if "pageNumber=1&" in url else ""
            return detail
        with patch.object(moj, "fetch_html", side_effect=fetch):
            moj_watch.poll_once(state_dir=self.state, now=NOW)
            self.send.assert_not_called()
            self.download.assert_not_called()
            self.send.side_effect = [requests.Timeout(), {"id":1}, {"id":2}]
            self.assertEqual(self.drain()["matched"], 1)
            moj_watch.poll_once(state_dir=self.state, now=NOW+timedelta(minutes=5))
            self.drain(6)
        self.download.assert_called_once_with(FILE)
        self.assertEqual([c.args[1] for c in self.send.call_args_list], ["main","second","main"])
        message = self.send.call_args.args[0]
        for value in ("Phụ lục.docx","công nghiệp bán dẫn","Mô tả gốc",FILE,MOJ):
            self.assertIn(value, message)

    def test_all_twelve_sources_and_no_others(self):
        state = self.state
        self.assertEqual(len(PRIORITY), 12)
        for i,(name, base) in enumerate(PRIORITY.items()):
            item = row(base.split("?")[0].rstrip("/") + "/entry-" + str(i))
            if name == "moj-appraisals":
                item["category_url"] = base
            enqueue_documents(name, item, state, NOW)
        enqueue_documents("hn-laws", row(), state, NOW)
        enqueue_documents("cp", row(MOJ), state, NOW)
        enqueue_documents("moj-appraisals", row(MOJ), state, NOW)
        self.assertEqual(self.drain()["matched"], 12)
        self.assertEqual(self.send.call_count, 24)

    def test_same_government_document_file_only_hit_and_later_summary(self):
        date_watch.process("cp", [row()], self.state, NOW)
        date_watch.process("cp-class1", [row(CP+"&classid=1")], self.state, NOW)
        self.assertEqual(self.drain()["matched"], 1)
        self.download.assert_called_once()
        self.assertEqual(self.send.call_count, 2)
        sender.send_crawled_info_to_whatsapp([dict(row(), summary_raw="Chuyển đổi số")],
                                             history_path=self.state / "moj_alerts.sqlite3", now=NOW)
        self.assertEqual(self.send.call_count, 2)

    def test_timed_vib_detail_file_matches_then_digest_does_not_duplicate(self):
        url = "https://vibonline.com.vn/du_thao/nghi-dinh"
        item = vibonline.article_to_json_dict(vibonline.ParsedArticle(
            "Văn bản",url,"VIB","2026-12-22 16:02","Góp ý",attachment_count=1))
        with patch.object(date_watch, "get_listing", return_value=[item]), patch.object(
            date_watch,"fetch_html",return_value='<div class="file-item"><a href="/files/hs.zip">Tải</a></div>'
        ):
            date_watch.poll_page("vib", self.state, NOW)
        self.assertEqual(self.drain()["matched"], 1)
        self.download.assert_called_once_with("https://vibonline.com.vn/files/hs.zip")
        self.assertIn("16:02", self.send.call_args.args[0])
        sender.send_crawled_info_to_whatsapp([dict(item,title="R&D")],
                                             history_path=self.state/"moj_alerts.sqlite3",now=NOW)
        self.assertEqual(self.send.call_count, 2)

    def test_day_and_file_eligible_old_issue_only_after_first_appearance(self):
        date_watch.process("cp", [row(posted="2026-10-15")], self.state, NOW)
        self.assertFalse(self.drain()["matched"])
        date_watch.process("cp", [row(CP+"2",posted="2026-09-15")], self.state, NOW+timedelta(minutes=5))
        self.assertEqual(self.drain(6)["matched"],1)
        self.download.assert_called_once()

    def test_no_match_in_legal_only_file_or_filename_and_no_repeated_reads(self):
        self.download.return_value = (docx("Dự thảo Nghị định"), "R&D.docx")
        date_watch.process("cp",[row()], self.state, NOW)
        self.assertEqual(self.drain()["clear"],1)
        date_watch.process("cp",[row()], self.state, NOW+timedelta(minutes=4))
        self.drain(5)
        self.download.assert_called_once()
        self.send.assert_not_called()
        self.download.return_value = (docx("Chuyển đổi số"), "new.docx")
        date_watch.process("cp",[row(file=LINK+"2")], self.state, NOW+timedelta(minutes=8))
        self.assertEqual(self.drain(9)["matched"],1)

    def test_multiple_files_and_stale_failed_download_cannot_block_other_topic_hit(self):
        item = dict(row(), attachment_urls=[LINK,LINK+"2",LINK+"3",LINK+"4"])
        self.download.side_effect = [requests.Timeout(),(docx("Dự thảo"),"b.docx"),(docx("R&amp;D"),"c.docx")]
        date_watch.process("cp",[item],self.state,NOW)
        self.assertEqual(self.drain(), {"retry":1,"matched":1,"clear":1})
        self.drain(6)
        self.assertEqual(self.send.call_count,2)
        self.assertEqual(self.download.call_count,3)
        self.assertIn("R&D", self.send.call_args.args[0])
        self.assertIn("c.docx", self.send.call_args.args[0])

    def test_failed_read_retries_without_original_article_and_delivery_stays_pending(self):
        self.download.side_effect = [(b"broken","bad.pdf"),(docx("Cạnh tranh"),"ok.docx")]
        date_watch.process("cp",[row()],self.state,NOW)
        self.assertEqual(self.drain()["retry"],1)
        self.drain(5)
        self.send.assert_not_called()
        self.send.side_effect = [requests.Timeout(),{"id":1},{"id":2}]
        self.assertEqual(self.drain(6)["matched"],1)
        sender.send_calendar_alerts([],self.state,NOW+timedelta(minutes=11),discovered=True)
        self.assertEqual([c.args[1] for c in self.send.call_args_list],["main","second","main"])

    def test_no_network_on_headline_match_and_permission_scope(self):
        date_watch.process("cp",[dict(row(),title="R&D")],self.state,NOW)
        date_watch.process("hn-laws",[row("https://vanban.hanoi.gov.vn/item")],self.state,NOW)
        self.drain()
        self.download.assert_not_called()
        self.assertEqual(self.send.call_count,2)

    def test_topic_removed_before_retry_is_no_longer_eligible(self):
        date_watch.process("cp",[row()],self.state,NOW)
        self.send.side_effect = requests.Timeout()
        self.drain()
        with patch("crawlers.common.priority.TOPIC_KEYWORDS",["R&D"]):
            sender.send_calendar_alerts([],self.state,NOW+timedelta(minutes=10),discovered=True)
        self.assertEqual(self.send.call_count,2)
        with closing(open_queue(self.state)) as db:
            self.assertNotIn("Phụ lục",db.execute("SELECT item FROM jobs").fetchone()[0])

    def test_cron_isolated_from_five_minute_polls(self):
        rows = Path("crontab_cmd.sh").read_text().splitlines()
        [line] = [r for r in rows if "python document_watch.py" in r]
        self.assertTrue(line.startswith("* * * * * "))
        self.assertIn("flock -n /tmp/legal-crawler-documents.lock",line)

    def test_scan_can_resume_late_page_of_pdf_in_zip_after_time_limit(self):
        self.download.return_value = (pack("scan.pdf", b"%PDF-mock"), "archive.zip")
        calls = []
        def convert(command, data, **kwargs):
            if command[0] == "pdftotext":
                return b"\f\f"
            if command[0] == "pdftoppm":
                page = command[command.index("-f")+1]
                calls.append(page)
                if calls == ["1","2"]:
                    raise TimeoutError("deadline")
                return page.encode()
            return b"hello" if data == b"1" else b"R & D"
        with patch("crawlers.common.document_text._run", side_effect=convert):
            date_watch.process("cp",[row()],self.state,NOW)
            self.assertEqual(self.drain()["retry"], 1)
            self.assertEqual(self.drain(2)["matched"], 1)
        self.assertEqual(calls, ["1","2","2"])
        self.assertIn("scan.pdf", self.send.call_args.args[0])

    def test_moj_link_added_on_next_poll_without_title_change(self):
        listing = ('<div class="tin-item"><a href="/portal/tin-tuc/chi-tiet/abc.html">Văn bản</a>'
                   '<p class="text-muted">22/12/2026</p></div>')
        views = iter(['<div>Hồ sơ</div>',f'<div class="file-dinhkem"><a href="{FILE}">Tải</a></div>'])
        def fetch(session, url):
            if "pageNumber" in url:
                return listing if "pageNumber=1&" in url else ""
            return next(views)
        with patch.object(moj,"fetch_html",side_effect=fetch):
            moj_watch.poll_once(state_dir=self.state, now=NOW)
            self.assertFalse(self.drain()["matched"])
            moj_watch.poll_once(state_dir=self.state, now=NOW+timedelta(minutes=5))
            self.assertEqual(self.drain(6)["matched"], 1)
        self.download.assert_called_once_with(FILE)
