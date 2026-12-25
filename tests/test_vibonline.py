import unittest
from unittest.mock import patch

from crawlers import vibonline


class VibDraftTest(unittest.TestCase):
    def test_http_draft_uses_secure_file_links_and_rejects_non_vib_origin(self):
        html = '<div class="file-item"><a href="/draft.docx">Hồ sơ</a></div>'
        for origin, expected in [
                ("http://vibonline.com.vn", ["https://vibonline.com.vn/draft.docx"]),
                ("https://moj.gov.vn", []),
                ("https://vibonline.com.vn.example.org", []),
        ]:
            listing = vibonline.ParsedArticle("Dự thảo", origin + "/du_thao/test", "VIB", None, "")
            detail = vibonline.parse_article_detail(html, listing)
            self.assertEqual(detail.download_urls, expected)

    def test_timed_digest_includes_only_this_drafts_downloads(self):
        listing = """
        <article class="draf-item">
            <div class="information"><h3><a href="/du_thao/test">Dự thảo Luật Cạnh tranh</a></h3></div>
            <div class="draf-tool"><span class="date">12:52 21-12-2026</span>
            <span class="download">2 File đính kèm</span></div>
        </article>"""
        detail = """
        <div class="file-item"><a href="/wp-content/uploads/test.docx?version=2">Dự thảo</a>
            <a href="/wp-content/uploads/test.docx?version=2#preview">Xem</a></div>
        <div class="file-item"><button data-file="/download?id=123">Phụ lục</button></div>
        <div class="related"><a href="/wp-content/uploads/unrelated.pdf">Tin khác</a></div>
        <a href="https://moj.gov.vn/other.pdf">Ngoài trang</a>"""
        with patch.object(vibonline, "fetch_html", side_effect=[listing, detail]), \
                patch.object(vibonline.time, "sleep"):
            [item] = vibonline.crawl_vibonline(days=None, max_pages=1, verify_ssl=True)
        self.assertEqual(item["published_at"], "2026-12-21 12:52")
        self.assertEqual(item["attachment_count"], 2)
        self.assertEqual(item["download_urls"], [
            "https://vibonline.com.vn/wp-content/uploads/test.docx?version=2",
            "https://vibonline.com.vn/download?id=123",
        ])
