import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import requests

import date_watch as watch
import whatsapp_sender as sender
from crawlers import bocongan, vibonline, mof
from crawlers.common.dates import VN_TZ
from crawlers.common.tracking import document_key, is_calendar_item

NOW = datetime(2026, 12, 22, 19, 55, tzinfo=VN_TZ)
URL = "https://vanban.chinhphu.vn/?pageid=27160&docid="


def post(num, title="Quỹ R&D", date="2026-12-22 00:00"):
    return dict(title=title, summary_raw="", published_at=date, url=URL + str(num), source="VBCP")


class DateWatchTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        self.enterContext(patch.object(sender, "CHANNELS", {"main": "A", "test": "B"}))
        self.enterContext(patch.object(sender, "sleep"))
        self.enterContext(patch.object(watch.time, "sleep"))
        self.send = self.enterContext(patch.object(sender, "send_whatsapp_text", return_value={"id": "ok"}))

    def poll(self, rows, minutes=0, key="cp", enrich=None):
        return watch.process(key, rows, self.state, NOW + timedelta(minutes=minutes), enrich)

    def digest(self, rows, now=NOW):
        rows = sender.filter_items_by_window(rows, "auto", now)
        sender.send_crawled_info_to_whatsapp(rows, history_path=self.state / "moj_alerts.sqlite3", now=now)

    def test_late_day_topic_only_both_legal_only_and_neither(self):
        rows = [post(1), post(2, "Nghị định về nhãn hiệu"), post(3, "Dự thảo nghị định"), post(4, "Lịch họp")]
        self.poll(rows)
        self.poll(rows, 5)
        self.assertEqual(self.send.call_count, 4)
        self.assertTrue(all("00:00" not in call.args[0] for call in self.send.call_args_list))
        self.send.reset_mock()
        self.digest(rows)
        self.send.assert_called_once_with("Không có thông tin mới được crawl.", "B")

    def test_digest_and_watcher_share_state_across_both_government_lists(self):
        first = post(1)
        alt = dict(first, url=first["url"] + "&classid=1#page=2")
        self.digest([first])
        self.poll([alt, post(2)], key="cp-class1")
        self.assertEqual(self.send.call_count, 4)
        self.assertEqual(document_key(first), document_key(alt))
        for field in ["dtid", "vbid", "dDocName"]:
            values = [document_key({"url": f"https://example.org/page?{field}={n}"}) for n in (1, 2)]
            self.assertNotEqual(*values)

    def test_no_old_backlog_new_backdated_document_is_sent_after_midnight(self):
        old = post(1, date="2026-11-02 00:00")
        self.poll([old])
        self.send.assert_not_called()
        self.poll([old, post(2, date="2026-11-04 00:00")], 270)
        self.assertEqual(self.send.call_count, 2)
        self.assertTrue(all("docid=2" in c.args[0] for c in self.send.call_args_list))

    def test_unchanged_list_reuses_details_and_retries_failed_fetch(self):
        listing = post(2, title="Tin mới")
        calls = []
        def enrich(row):
            calls.append(row["url"])
            if len(calls)==1:
                raise requests.Timeout()
            return dict(row, summary_raw="Công nghiệp bán dẫn", download_urls=["https://datafiles.chinhphu.vn/file.pdf"])
        self.poll([listing], enrich=enrich)
        self.send.assert_not_called()
        self.poll([listing], 5, enrich=enrich)
        self.poll([listing], 10, enrich=enrich)
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.send.call_count, 2)
        self.assertIn("file.pdf", self.send.call_args.args[0])

    def test_retry_just_failed_channel_when_post_disappears(self):
        self.send.side_effect = [requests.Timeout(), {"id": "sent"}, {"id": "ok"}]
        self.poll([post(1)])
        self.poll([post(2, "Thông báo")], 5)
        self.poll([post(1)], 10)
        self.assertEqual([c.args[1] for c in self.send.call_args_list], ["A", "B", "A"])

    def test_genuine_midnight_stays_on_normal_schedule_and_day_without_time_does_not(self):
        timed = dict(post(1), url="https://mof.gov.vn/news/a", published_at="2026-12-22 00:00")
        day = dict(timed, published_at="2026-12-22")
        self.assertFalse(is_calendar_item(timed))
        self.assertTrue(is_calendar_item(day))
        self.assertEqual(sender.filter_items_by_window([timed,day], "auto", NOW), [day])
        self.assertEqual(mof.format_datetime("22/12/2026 00:00"), timed["published_at"])
        self.assertEqual(mof.format_datetime("22/12/2026"), day["published_at"])

    def test_calendar_day_on_mixed_feed_is_sent_only_once(self):
        day = dict(post(1), url="https://mof.gov.vn/news/a", published_at="2026-12-22")
        self.digest([day])
        self.digest([day], NOW+timedelta(minutes=5))
        self.assertEqual(self.send.call_count, 2)

    def test_regular_timestamp_does_not_use_fast_path(self):
        timed = dict(post(1), url="https://mof.gov.vn/news/a", published_at="2026-12-22 18:25")
        self.poll([timed])
        self.send.assert_not_called()
        self.digest([timed])
        self.assertEqual(self.send.call_count, 2)

    def test_cron_is_separate_five_minute_job(self):
        jobs = Path("crontab_cmd.sh").read_text().splitlines()
        [job] = [line for line in jobs if "python date_watch.py" in line]
        self.assertTrue(job.startswith("*/5 * * * * "))
        self.assertIn("flock -n /tmp/legal-crawler-dates.lock", job)
        self.assertNotIn("main.py",job)

    def test_check_all_twelve_without_state_or_delivery_and_keep_sibling_after_failure(self):
        visited = []
        def read(name, session):
            visited.append(name)
            if name == "ct-laws":
                raise requests.Timeout()
            return [post(1)]
        with patch.object(watch, "get_listing", side_effect=read):
            self.assertEqual(watch.poll_once(state_dir=self.state, now=NOW, check=True), ["ct-laws"])
        self.assertEqual(len(set(watch.PRIORITY.values())), 12)
        self.assertCountEqual(visited, watch.PRIORITY)
        self.assertEqual(list(self.state.iterdir()), [])
        self.send.assert_not_called()

    def test_mixed_source_discovered_even_without_a_topic_match(self):
        folder = self.state / "calendar_sources"
        with patch.dict(os.environ, {"LEGAL_CALENDAR_DISCOVERY": str(folder)}), patch.object(
            sys, "argv", ["crawlers/mof.py"]
        ):
            mof.format_datetime("22/12/2026 00:00")
            self.assertFalse(folder.exists())
            mof.format_datetime("22/12/2026")
        self.assertTrue((folder / "mof").is_file())
        day = dict(post(33), url="https://mof.gov.vn/33", published_at="2026-12-22")
        timed = dict(day, url="https://mof.gov.vn/34", published_at="2026-12-22 18:15")
        with patch.object(watch, "poll_page") as page, patch.object(watch, "poll_assembly"), patch.object(
            mof, "crawl_mof", return_value=[day, timed]
        ) as crawl:
            self.assertFalse(watch.poll_once(state_dir=self.state, now=NOW))
        self.assertNotIn("moj-appraisals", [c.args[0] for c in page.call_args_list])
        crawl.assert_called_once()
        self.assertEqual(self.send.call_count, 2)
        self.assertIn(day["url"], self.send.call_args.args[0])

    def test_detail_down_and_disappears_from_head(self):
        def temporarily_down(row):
            raise requests.Timeout()
        self.poll([post(5, "Thông báo")], enrich=temporarily_down)
        self.poll([post(6, "Thông báo")], 5, enrich=lambda row: dict(
            row, summary_raw="R&D" if row["url"].endswith("5") else ""
        ))
        self.assertEqual(self.send.call_count, 2)

    def test_full_page_burst_follows_next_page_until_known_item(self):
        first = [post(i) for i in range(10)]
        self.poll(first)
        self.send.reset_mock()
        current = [post(i) for i in range(23, 13, -1)]
        second = [post(i) for i in range(13, 3, -1)]
        with patch.object(watch, "get_listing", side_effect=[current,second]) as fetch:
            watch.poll_page("cp", self.state, NOW + timedelta(minutes=5))
        self.assertEqual(fetch.call_count, 2)
        self.assertEqual(self.send.call_count, 28)

    def test_broken_next_page_discovers_head_then_retries_the_gap(self):
        self.poll([post(i) for i in range(10)])
        self.send.reset_mock()
        current = [post(i) for i in range(21, 11, -1)]
        with patch.object(watch, "get_listing", side_effect=[current,requests.Timeout()]):
            with self.assertRaises(requests.Timeout):
                watch.poll_page("cp", self.state, NOW + timedelta(minutes=5))
        self.assertEqual(self.send.call_count, 20)
        with patch.object(watch, "get_listing", side_effect=[current,[post(11),post(10),post(9)]]):
            watch.poll_page("cp", self.state, NOW + timedelta(minutes=10))
        self.assertEqual(self.send.call_count, 24)


class PriorityPagesTest(unittest.TestCase):
    def test_ministry_public_security_draft_with_actual_field_names(self):
        row = bocongan.parse_article_record({
            "slug":"lay-y-kien-1234","id":"record","title":"Dự thảo về nhãn hiệu",
            "consultationStart":"2026-12-18T10:13:16.479+07:00",
            "attachedFiles":[{"url":"https://bocongan.gov.vn/media/doc.pdf"}]
        }, bocongan.DRAFT_DOCUMENT_CATEGORY_ID)
        self.assertEqual(row.published_at,"2026-12-18 10:13")
        self.assertEqual(row.url,"https://bocongan.gov.vn/chinh-sach-phap-luat/lay-y-kien-du-thao/lay-y-kien-1234")
        self.assertIn("https://bocongan.gov.vn/media/doc.pdf",bocongan.article_to_json_dict(row)["download_urls"])

    def test_mst_uses_document_row_not_a_date_in_its_title(self):
        html = """<div class="row"><div class="nd"><p class="name">Nhãn hiệu ngày 01/05/2020</p>
        <p class="time">Ngày bắt đầu 22/12/2026 - Ngày hết hạn 22/01/2027</p></div>
        <div><a href="/van-ban-phap-luat/du-thao/246.htm">Xem chi tiết</a></div></div>"""
        [doc] = watch.mst_list(html)
        self.assertEqual(doc["title"], "Nhãn hiệu ngày 01/05/2020")
        self.assertEqual(doc["published_at"][:10], "2026-12-22")

    def test_moit_never_picks_a_download_from_related_documents(self):
        html = """<div class="frame-vb"><iframe src="/upload/a.pdf#zoom=90"></iframe></div>
        <table><a href="/upload/b.pdf">other</a></table>"""
        self.assertEqual(watch.downloads("ct-laws",html,"https://moit.gov.vn/laws"),["https://moit.gov.vn/upload/a.pdf"])

    def test_vib_failed_refresh_preserves_previous_feed(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "vibonline_articles.json"
            out.write_text("previous")
            with patch("sys.argv",["vibonline","--output",str(out)]), patch.object(
                vibonline, "fetch_html",side_effect=requests.Timeout()
            ),patch.object(vibonline.time,"sleep"):
                with self.assertRaises(requests.RequestException):
                    vibonline.main()
            self.assertEqual(out.read_text(), "previous")

    def test_vib_fallback_honors_real_time(self):
        sample = """<article class="draf-item"><div class="information"><h3>
        <a href="/du_thao/a">R&amp;D</a></h3></div><div class="draf-tool">
        <span class="date">16:02 17-12-2026</span></div></article>"""
        with patch.object(vibonline, "fetch_html", side_effect=[requests.Timeout(),sample]), patch.object(
            vibonline.time, "sleep"
        ):
            [row] = watch.get_listing("vib", None)
        self.assertEqual(row["published_at"], "2026-12-17 16:02")
        self.assertFalse(is_calendar_item(row))
