import json
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import requests

import main
import whatsapp_sender as sender
from crawlers import moj


CATEGORY = "https://moj.gov.vn/portal/tin-tuc/chuyen-muc/tai-lieu-tham-dinh.html"
ARTICLE = "https://moj.gov.vn/portal/tin-tuc/chi-tiet/nghi-quyet.html"
TITLE = (
    "TLTĐ Dự thảo Nghị quyết về thí điểm triển khai dịch vụ công qua mạng bưu chính "
    "công cộng tại thành phố Hà Nội, thành phố Huế và tỉnh Gia Lai"
)
DOWNLOAD = "https://portalmedia.moj.gov.vn/api/v1/files/draft.zip?version=2"
DETAIL = f"""
<h1>{TITLE}</h1><span class="otime pe-2">21/12/2026</span>
<p data-role="sapo"><span></span></p>
<div id="noi-dung-chi-tiet-tin" data-role="content">
    <p><strong>TLTĐ</strong> {TITLE[5:]}.</p>
    <p>Xem chi tiết tại File đính kèm./.</p>
</div>
<div class="file-dinhkem">
    <a href="{DOWNLOAD}" download="Ho so.zip">Ho so.zip</a>
    <a href="{DOWNLOAD}">Tải</a>
    <a href="/files/other.pdf">Phụ lục</a>
    <a href="javascript:void(0)">Xem</a>
    <a href="https://moj.gov.vn.example.org/file.zip">Ngoài cổng</a>
</div>
<a href="/files/unrelated.pdf">Tin liên quan</a>
"""
NOW = datetime(2026, 12, 21, 16, 55, tzinfo=moj.VN_TZ)


def article(title=TITLE, summary="", category=CATEGORY):
    return moj.ParsedArticle(title, ARTICLE, moj.SOURCE_NAME, "2026-12-21 00:00", summary, category)


class AppraisalTest(unittest.TestCase):
    def test_topic_is_required_even_on_appraisal_pages(self):
        for title in (
            "Nghị định", "Dự thảo Nghị định về thi đua, khen thưởng",
            "Tài liệu thẩm định dự thảo Thông tư hướng dẫn Luật Hộ tịch",
            "Thông báo nghỉ họp", TITLE,
        ):
            with self.subTest(title=title):
                self.assertFalse(moj.is_relevant_article(article(title)))
        self.assertFalse(moj.is_relevant_article(article(category=moj.DEFAULT_PREFIXES[1])))

    def test_topic_alone_in_heading_or_description_is_sufficient(self):
        self.assertTrue(moj.is_relevant_article(article("Cạnh tranh")))
        self.assertTrue(moj.is_relevant_article(article("Tin mới", "Nền tảng số")))

    def test_both_groups_can_match_in_the_title_or_across_fields(self):
        self.assertTrue(moj.is_relevant_article(article("Nghị định hướng dẫn Luật Cạnh tranh")))
        self.assertTrue(moj.is_relevant_article(article("Luật Cạnh tranh")))
        self.assertTrue(moj.is_relevant_article(article("Dự thảo", "Nền tảng số")))
        self.assertTrue(moj.is_relevant_article(article("Dữ liệu cá nhân", "Nghị định")))

    def test_first_description_and_direct_downloads(self):
        result = moj.article_to_json_dict(moj.parse_article_detail(DETAIL, article()))
        self.assertEqual(result["summary_raw"], TITLE + ".")
        message = sender.format_crawled_item(result)
        self.assertIn(TITLE + ".", message)
        self.assertEqual(message.count(TITLE), 1)
        self.assertIn(ARTICLE, message)
        self.assertEqual(message.count(DOWNLOAD), 1)
        self.assertIn("https://moj.gov.vn/files/other.pdf", message)
        self.assertNotIn("Xem chi tiết tại File", message)
        self.assertNotIn("unrelated", message)
        self.assertNotIn("javascript:", message)
        self.assertNotIn("example.org", message)
        self.assertNotIn("00:00", message)

    def test_inline_tags_and_line_breaks_preserve_the_description(self):
        detail = """<div data-role="content">Hồ sơ <span>d</span><b>ự</b> thảo.<br>
                    Xem chi tiết tại File đính kèm./.</div>"""
        result = moj.parse_article_detail(detail, article("Hồ sơ về thương mại điện tử"))
        self.assertEqual(result.summary_raw, "Hồ sơ dự thảo.")
        self.assertTrue(moj.is_relevant_article(result))
        self.assertNotIn("Tải xuống", sender.format_crawled_item(moj.article_to_json_dict(result)))

    def test_appraisal_files_in_body_and_download_block_share_trusted_urls(self):
        detail = f"""<div id="noi-dung-chi-tiet-tin">
            <p>Hồ sơ thẩm định về dịch vụ viễn thông</p>
            <a href="{DOWNLOAD}#view">Hồ sơ</a>
            <a href="/files/du-thao.docx?version=2">Dự thảo</a>
            <a href="/portal/tin-tuc/chi-tiet/other.html">Tin khác</a>
            <a href="https://moit.gov.vn/foreign.pdf">Ngoài cổng</a>
            </div>
            <div class="file-dinhkem">
            <a href="{DOWNLOAD}">Tải về</a>
            <a href="/api/download?id=123">Phụ lục</a>
            <a href="https://unlisted.moj.gov.vn/x.pdf">Khác</a>
            </div><a href="/files/related.pdf">Tin liên quan</a>"""
        parsed = moj.parse_article_detail(detail, article("Hồ sơ thẩm định"))
        self.assertTrue(moj.is_relevant_article(parsed))
        self.assertEqual(moj.article_to_json_dict(parsed)["download_urls"], [
            DOWNLOAD, "https://moj.gov.vn/files/du-thao.docx?version=2",
            "https://moj.gov.vn/api/download?id=123",
        ])
        other = moj.parse_article_detail(detail, article(category=moj.DEFAULT_PREFIXES[1]))
        self.assertNotIn("download_urls", moj.article_to_json_dict(other))

    def test_description_skips_an_empty_heading_before_a_list(self):
        detail = """<div data-role="content"><div>Hồ sơ thẩm định:</div>
                    <ul><li>(1) Dự thảo Quyết định.</li><li>(2) Dự thảo khác.</li></ul></div>"""
        result = moj.parse_article_detail(detail, article("Hồ sơ"))
        self.assertEqual(result.summary_raw, "(1) Dự thảo Quyết định.")

    def test_multiple_links_in_card_do_not_hide_publication_date(self):
        listing = f"""<div class="tin-item"><a href="{ARTICLE}"><img></a>
          <p><a href="{ARTICLE}">{TITLE}</a></p><p class="text-muted">21/12/2026</p></div>"""
        articles = moj.extract_listing_articles(listing, CATEGORY)
        self.assertEqual([a.published_at for a in articles], ["2026-12-21 00:00"])

    def test_detail_error_does_not_consume_the_alert_without_its_download(self):
        listing = f'<div><a href="{ARTICLE}">Dự thảo về nền tảng số</a><p>21/12/2026</p></div>'
        for error in [requests.Timeout(), "<html>Service unavailable</html>"]:
            with patch.object(moj, "fetch_html", side_effect=[listing, error]), patch.object(moj.time, "sleep"):
                self.assertEqual(moj.crawl_moj([CATEGORY], days=None, max_pages_per_prefix=1), [])

    def test_first_page_outage_cannot_replace_the_previous_feed_with_empty_data(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / "moj_appraisals.json"
            output.write_text("previous")
            argv = ["moj", "--prefixes", CATEGORY, "--output", str(output)]
            with patch.object(sys, "argv", argv), patch.object(moj, "fetch_html", side_effect=requests.Timeout()):
                with self.assertRaises(requests.Timeout):
                    moj.main()
            self.assertEqual(output.read_text(), "previous")

    def test_date_in_heading_is_never_the_posting_date(self):
        title = "Hồ sơ sửa Nghị định số 163/2024/NĐ-CP ngày 24/12/2024"
        listing = f"""
          <div class="tin-item"><p><a href="{ARTICLE}">{title}</a></p>
          <p class="text-muted small">07/12/2026</p></div>"""
        a = moj.extract_listing_articles(listing, CATEGORY)[0]
        self.assertEqual(a.published_at, "2026-12-07 00:00")
        for mark in ['<span class="otime pe-2">07/12/2026</span>', '']:
            b = moj.parse_article_detail(f"<h1>{title}</h1>{mark}", a)
            self.assertEqual(b.published_at, "2026-12-07 00:00")

    def test_one_old_pinned_post_does_not_hide_next_page(self):
        old = '<div><a href="/portal/tin-tuc/chi-tiet/old.html">Nghị quyết cũ</a><p>01/12/2026</p></div>'
        new = f'<div><a href="{ARTICLE}">Nghị định về cạnh tranh</a><p>21/12/2026</p></div>'
        later = new.replace("nghi-quyet.html", "another.html")

        def fetch(_session, url):
            if "pageNumber=1" in url:
                return old + new
            if "pageNumber=2" in url:
                return later
            return DETAIL.replace(TITLE, "Nghị định về cạnh tranh")

        with patch.object(moj, "fetch_html", side_effect=fetch), patch.object(moj.time, "sleep"), \
                patch.object(moj, "get_start_date", return_value=datetime(2026, 12, 15).date()):
            found = moj.crawl_moj([CATEGORY], days=7, max_pages_per_prefix=2)
        self.assertEqual([a["url"] for a in found], [ARTICLE, ARTICLE.replace("nghi-quyet", "another")])

    def test_night_timestamp_can_pass_when_discovered_after_morning(self):
        item = moj.article_to_json_dict(article())
        other = moj.article_to_json_dict(article(category=moj.DEFAULT_PREFIXES[1]))
        stale = dict(item, published_at="2026-12-14 00:00")
        self.assertEqual(sender.filter_items_by_window([item, other, stale], "auto", NOW), [item])

    def test_schedule_refreshes_all_sources_and_one_dedicated_appraisal_feed_before_whatsapp(self):
        with patch.object(main.subprocess, "run") as run, patch.object(main.legal_ai, "run_pending"):
            main.main()
        calls = [call.args[0] for call in run.call_args_list]
        regular = [f"crawlers.{p.stem}" for p in Path("crawlers").glob("*.py") if p.stem != "__init__"]
        self.assertCountEqual([cmd[2] for cmd in calls[:-1]], regular + ["crawlers.moj"])
        normal, appraisal = [cmd for cmd in calls[:-1] if cmd[2] == "crawlers.moj"]
        self.assertEqual(normal[normal.index("--prefixes") + 1].split(","),
                         [prefix for prefix in moj.DEFAULT_PREFIXES if prefix != CATEGORY])
        self.assertEqual(appraisal[appraisal.index("--prefixes") + 1], CATEGORY)
        self.assertEqual(appraisal[appraisal.index("--days") + 1], "7")
        self.assertEqual(appraisal[appraisal.index("--output") + 1], moj.APPRAISAL_OUTPUT)
        self.assertIn("whatsapp_sender.py", calls[-1])

    def test_fresh_appraisals_replace_only_legacy_appraisal_rows(self):
        old = moj.article_to_json_dict(article())
        fresh = moj.article_to_json_dict(moj.parse_article_detail(DETAIL, article()))
        other = {"title": "Nguồn khác"}
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "moj_articles.json").write_text(json.dumps([old, other]))
            (folder / "moj_appraisals.json").write_text(json.dumps([fresh]))
            self.assertCountEqual(sender.load_crawled_items(folder), [fresh, other])


class DeliveryTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.history = Path(folder.name) / "state" / "alerts.sqlite3"
        self.item = moj.article_to_json_dict(moj.parse_article_detail(DETAIL, article()))
        self.item["title"] = "Nghị định hướng dẫn Luật Cạnh tranh"
        self.item["summary_raw"] = self.item["title"] + "."
        self.enterContext(patch.object(sender, "CHANNELS", {"main": "ONE", "test": "TWO"}))
        self.enterContext(patch.object(sender, "sleep"))
        self.attempts = []
        self.post = self.enterContext(patch.object(sender.requests, "post", side_effect=self.post_message))

    def post_message(self, url, *, json, **kwargs):
        self.attempts.append((json["chatId"], json["text"]))
        response = requests.Response()
        response.status_code = 200
        response._content = b'{"id":"message"}'
        return response

    def deliver(self, items, now=NOW):
        sender.send_crawled_info_to_whatsapp(items, history_path=self.history, now=now)

    def test_sender_rechecks_legacy_feed_and_pending_retries(self):
        self.post.side_effect = requests.Timeout()
        self.deliver([self.item])
        self.assertEqual(self.post.call_count, 2)
        self.post.side_effect = self.post_message
        old_rule = dict(self.item, title="Dự thảo Nghị định", summary_raw="Luật Hộ tịch")
        topic_only = dict(self.item, url=ARTICLE + "-topic", title="Cạnh tranh", summary_raw="")
        self.deliver([old_rule, topic_only])
        self.assertEqual(len(self.attempts), 2)
        self.assertTrue(all(topic_only["url"] in message for _, message in self.attempts))
        self.deliver([self.item, topic_only])
        self.assertEqual(len(self.attempts), 4)
        self.assertTrue(all(self.item["title"] in message for _, message in self.attempts[2:]))

    def test_other_feeds_recheck_topic_before_whatsapp(self):
        self.deliver([
            {"title": "Đầu tư cho R&D"},
            {"title": "Nghị định về cạnh tranh"},
            {"title": "Tin mới", "summary_raw": "Công nghiệp bán dẫn"},
            {"title": "Dự thảo Nghị định", "source": "Cục Sở hữu trí tuệ"},
            {"title": "Lịch công tác"},
        ])
        for channel in ("ONE", "TWO"):
            sent = [message for dest, message in self.attempts if dest == channel]
            self.assertEqual(len(sent), 3)
            self.assertIn("Đầu tư cho R&D", sent[0])
            self.assertIn("Nghị định về cạnh tranh", sent[1])
            self.assertIn("Công nghiệp bán dẫn", sent[2])

    def test_no_backlog_and_no_repeat_across_runs_but_keep_late_arrivals(self):
        older = dict(self.item, published_at="2026-12-20 00:00", url=ARTICLE + "-old")
        self.deliver([older, self.item, self.item])
        self.deliver([older, self.item])
        self.assertEqual([dest for dest, _ in self.attempts], ["ONE", "TWO"])
        self.assertTrue(all(DOWNLOAD in msg for _, msg in self.attempts))
        late = dict(older, url=ARTICLE + "-late")
        self.deliver([older, late, self.item])
        self.assertEqual([dest for dest, _ in self.attempts], ["ONE", "TWO", "ONE", "TWO"])

    def test_late_post_after_an_empty_first_scan(self):
        sender.send_appraisal_alerts([], self.history, NOW)
        self.deliver([self.item], NOW.replace(day=22))
        self.assertEqual([dest for dest, _ in self.attempts], ["ONE", "TWO"])

    def test_tracking_query_does_not_make_a_second_post(self):
        self.deliver([self.item])
        self.deliver([dict(self.item, url=ARTICLE + "?utm_source=portal#top")])
        self.assertEqual([dest for dest, _ in self.attempts], ["ONE", "TWO"])

    def test_failed_non_appraisal_message_does_not_block_other_channels(self):
        def fail_once(url, **kwargs):
            response = self.post_message(url, **kwargs)
            if len(self.attempts) == 1:
                response.status_code = 503
            return response

        self.post.side_effect = fail_once
        self.deliver([{"title": "Tin từ nguồn khác về R&D"}])
        self.assertEqual([dest for dest, _ in self.attempts], ["ONE", "TWO"])

    def test_failed_channel_retries_after_restart_without_resending_successful_one(self):
        def fail_once(url, **kwargs):
            response = self.post_message(url, **kwargs)
            if len(self.attempts) == 1:
                response.status_code = 503
            return response

        self.post.side_effect = fail_once
        self.deliver([self.item])
        self.deliver([self.item], NOW.replace(day=22))
        self.deliver([self.item], NOW.replace(day=22))
        self.assertEqual([dest for dest, _ in self.attempts], ["ONE", "TWO", "ONE"])

    def test_error_payload_is_not_a_successful_delivery(self):
        def fail_once(url, **kwargs):
            response = self.post_message(url, **kwargs)
            if len(self.attempts) == 1:
                response._content = b'{"error":"not ready"}'
            return response

        self.post.side_effect = fail_once
        self.deliver([self.item])
        self.deliver([self.item])
        self.assertEqual([dest for dest, _ in self.attempts], ["ONE", "TWO", "ONE"])
