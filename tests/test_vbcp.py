import unittest
from unittest.mock import patch

from crawlers import vbcp
from crawlers.common.tracking import document_key


LISTING = """
<table><tr>
  <td><a href="/?pageid=27160&amp;docid=123"><span class="code">12/TT</span></a></td>
  <td><span class="issued-date">22/12/2026</span></td>
  <td>
    <a href="/?pageid=27160&amp;docid=123"><span class="substract">Thông tư về dữ liệu</span></a>
    <div class="bl-doc-files">{links}</div>
  </td>
</tr></table>
"""

DETAIL = """
<div class="doc-list">
  <div class="rp-file"><a class="view-file" href="https://datafiles.chinhphu.vn/annex.pdf">Phụ lục</a></div>
  <a href="javascript:void(0)">Xem</a>
</div>
<a href="/unrelated.pdf">Văn bản khác</a>
"""


class GovernmentDocumentsTest(unittest.TestCase):
    def test_both_grids_preserve_links_separately_from_searchable_summary(self):
        listing = LISTING.format(links="""
          <div class="bl-doc-file"><a href="//datafiles.chinhphu.vn/law.pdf">Tải về</a></div>
          <a href="https://datafiles.chinhphu.vn/law.pdf#page=2">Xem</a>
          <a href="https://example.org/other.pdf">External</a>
        """)
        for url in (vbcp.BASE_SITE_URL, vbcp.BASE_SITE_URL + "he-thong-van-ban"):
            with self.subTest(url=url):
                [doc] = vbcp.parse_list_documents(listing, url)
                row = vbcp.document_to_json_dict(doc)
                self.assertEqual(document_key(row), "vanban.chinhphu.vn/docid/123")
                self.assertEqual(row["attachment_urls"], ["https://datafiles.chinhphu.vn/law.pdf"])
                enriched = vbcp.enrich_listing_row(row, DETAIL)
                self.assertEqual(enriched["attachment_urls"], [
                    "https://datafiles.chinhphu.vn/law.pdf", "https://datafiles.chinhphu.vn/annex.pdf",
                ])
                self.assertNotIn(".pdf", enriched["summary_raw"])
                self.assertIn("Thông tư về dữ liệu", enriched["summary_raw"])

    def test_detail_fallback_when_listing_omits_attachments(self):
        with patch.object(vbcp, "fetch_html", side_effect=[LISTING.format(links=""), DETAIL]) as fetch, \
                patch.object(vbcp.time, "sleep"):
            [row] = vbcp.crawl_vbcp(days=None, filter_relevant=False)
        self.assertEqual(fetch.call_count, 2)
        self.assertEqual(row["attachment_urls"], ["https://datafiles.chinhphu.vn/annex.pdf"])
