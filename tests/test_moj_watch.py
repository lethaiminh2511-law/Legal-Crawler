import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from threading import Event
from unittest.mock import patch

import requests

import moj_watch
from crawlers import moj
import whatsapp_sender as sender


NOW = datetime(2026, 12, 22, 23, 55, tzinfo=moj.VN_TZ)
FILE = "https://portalmedia.moj.gov.vn/files/document.zip"


def card(name, title, posted="22/12/2026"):
    return (f'<div class="tin-item"><a href="/portal/tin-tuc/chi-tiet/{name}.html">{title}</a>'
            f'<p class="text-muted">{posted}</p></div>')


class WatchTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        self.listing = card("one", "Dự thảo Thông tư về dữ liệu cá nhân")
        self.calls = []
        self.enterContext(patch.object(moj, "fetch_html", side_effect=self.fetch))
        self.enterContext(patch.object(moj.time, "sleep"))
        self.enterContext(patch.object(sender, "sleep"))
        self.enterContext(patch.object(sender, "CHANNELS", {"main": "A", "test": "B"}))
        self.send = self.enterContext(patch.object(sender, "send_whatsapp_text", return_value={"id": "ok"}))
        self.enterContext(patch.object(sender, "load_crawled_items", side_effect=AssertionError("Other feeds")))
        self.enterContext(patch.object(moj, "get_start_date", return_value=NOW.date() - timedelta(days=6)))

    def fetch(self, _session, url):
        self.calls.append(url)
        if "pageNumber=" in url:
            return self.listing if "pageNumber=1&" in url else ""
        return f'<div data-role="content">Hồ sơ.</div><div class="file-dinhkem"><a href="{FILE}">Tải</a></div>'

    def run_at(self, minutes):
        moj_watch.poll_once(state_dir=self.state, now=NOW + timedelta(minutes=minutes))

    def test_no_new_post_needs_one_listing_request_and_no_message(self):
        self.run_at(0)
        self.assertEqual(self.send.call_count, 2)
        self.calls.clear()
        self.run_at(5)
        self.assertEqual(len(self.calls), 1)
        self.assertIn("pageNumber=1&", self.calls[0])
        self.assertEqual(self.send.call_count, 2)

    def test_new_article_after_midnight_and_shared_history_with_regular_sender(self):
        self.run_at(0)
        self.calls.clear()
        self.listing += card("two", "Dự thảo về thương mại điện tử", "23/12/2026")
        self.run_at(5)
        self.assertEqual(len(self.calls), 2)
        self.assertTrue(self.calls[-1].endswith("/two.html"))
        self.assertEqual(self.send.call_count, 4)
        self.assertIn(FILE, self.send.call_args.args[0])
        item = moj.article_to_json_dict(moj.extract_listing_articles(self.listing, moj.APPRAISAL_URL)[-1])
        self.send.reset_mock()
        sender.send_crawled_info_to_whatsapp(
            [item], history_path=self.state / "moj_alerts.sqlite3", now=NOW + timedelta(minutes=6)
        )
        self.send.assert_called_once_with("Không có thông tin mới được crawl.", "B")

    def test_nonmatching_post_is_silent_even_for_test_channel(self):
        self.listing = card("nothing", "Lịch công tác")
        self.run_at(0)
        self.run_at(5)
        self.send.assert_not_called()

    def test_poll_sends_topic_only_and_both_once_even_with_cached_details(self):
        self.listing = card("generic", "Dự thảo Nghị định về hộ tịch") + card("topic", "Cạnh tranh")
        self.run_at(0)
        self.assertEqual(self.send.call_count, 2)
        self.run_at(5)
        self.assertEqual(self.send.call_count, 2)
        for call in self.send.call_args_list:
            self.assertIn("/topic.html", call.args[0])
            self.assertIn(FILE, call.args[0])
        self.listing += card("related", "Nghị định hướng dẫn Luật Cạnh tranh", "23/12/2026")
        self.run_at(10)
        self.assertEqual(self.send.call_count, 4)
        for call in self.send.call_args_list[2:]:
            self.assertIn("Luật Cạnh tranh", call.args[0])
            self.assertIn(FILE, call.args[0])

    def test_retry_only_failed_channel_on_next_unchanged_poll(self):
        self.send.side_effect = [requests.Timeout(), {"id": "ok"}, {"id": "retry"}]
        self.run_at(0)
        self.run_at(5)
        self.run_at(10)
        self.assertEqual([c.args[1] for c in self.send.call_args_list], ["A", "B", "A"])

    def test_retry_just_failed_channel_after_card_disappears_and_site_fails(self):
        self.send.side_effect = [requests.Timeout(), {"id": "ok"}, {"id": "retry"}]
        self.run_at(0)
        with patch.object(moj, "fetch_html", side_effect=requests.Timeout()):
            with self.assertRaises(requests.Timeout):
                self.run_at(5)
        self.listing = card("other", "Chương trình làm việc")
        self.run_at(10)
        self.assertEqual([c.args[1] for c in self.send.call_args_list], ["A", "B", "A"])

    def test_first_appearance_even_if_date_is_older_than_seven_days(self):
        self.listing = card("old", "R&D", "01/10/2026")
        self.run_at(0)
        self.send.assert_not_called()
        self.listing += card("new", "Công nghiệp bán dẫn", "02/10/2026")
        self.run_at(5)
        self.run_at(10)
        self.assertEqual(self.send.call_count, 2)
        self.assertIn("/new.html", self.send.call_args.args[0])

    def test_four_pinned_cards_and_ten_new_posts_do_not_hide_page_two(self):
        pinned = "".join(card(f"pin{i}", "Công tác") for i in range(4))
        self.listing = pinned + card("old", "Thông báo")
        self.run_at(0)
        self.listing = pinned + "".join(card(f"new{i}", "Tin mới") for i in range(10))
        def fetch(session, url):
            if "pageNumber=2&" in url:
                return card("extra", "R&D") + card("old", "Thông báo")
            return self.fetch(session, url)
        with patch.object(moj, "fetch_html", side_effect=fetch):
            self.run_at(5)
        self.assertEqual(self.send.call_count, 2)
        self.assertIn("/extra.html", self.send.call_args.args[0])

    def test_detail_failure_is_retried_before_marking_sent(self):
        def fail_detail(session, url):
            if "chi-tiet/" in url:
                raise requests.Timeout()
            return self.fetch(session, url)

        with patch.object(moj, "fetch_html", side_effect=fail_detail):
            self.run_at(0)
        self.send.assert_not_called()
        self.run_at(5)
        self.assertEqual(self.send.call_count, 2)

    def test_concurrent_digest_and_poll_send_once(self):
        entered, finish = Event(), Event()
        item = moj.article_to_json_dict(moj.extract_listing_articles(self.listing, moj.APPRAISAL_URL)[0])

        def hold_send(*args):
            entered.set()
            finish.wait(3)
            return {"id": "ok"}

        self.send.side_effect = hold_send
        with patch.object(sender, "CHANNELS", {"main": "A"}), ThreadPoolExecutor(2) as pool:
            first = pool.submit(self.run_at, 0)
            self.assertTrue(entered.wait(3))
            second = pool.submit(sender.send_appraisal_alerts, [item], self.state / "moj_alerts.sqlite3", NOW)
            try:
                second.result(timeout=0.25)
            except TimeoutError:
                pass
            finally:
                finish.set()
            first.result()
            second.result()
        self.assertEqual(self.send.call_count, 1)

    def test_schedule_keeps_the_digest_and_isolates_the_five_minute_job(self):
        jobs = Path("crontab_cmd.sh").read_text().splitlines()
        self.assertEqual(sum("python main.py" in line for line in jobs), 1)
        fast = [line for line in jobs if "python moj_watch.py" in line]
        self.assertEqual(len(fast), 1)
        self.assertTrue(fast[0].startswith("*/5 * * * * "))
        self.assertIn("flock -n /tmp/legal-crawler-moj.lock", fast[0])
        self.assertNotIn("whatsapp_sender.py", fast[0])
