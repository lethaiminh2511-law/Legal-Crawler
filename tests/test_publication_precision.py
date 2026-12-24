"""Source publication times must survive date-based scheduling and detail enrichment."""
import unittest
from datetime import datetime
from unittest.mock import patch

import date_watch
from crawlers import bocongan, bocongthuong, bokhcn, bvhttdl, canhsatpccc, mof, moj, vbcp, vbdt_hcm, vibonline
from crawlers.common.dates import explicit_timestamp, publication_time
from crawlers.common.tracking import is_calendar_item


class PublicationPrecisionTest(unittest.TestCase):
    def test_explicit_clock_and_time_zone(self):
        self.assertIsNone(explicit_timestamp("Ngày đăng: 23/12/2026"))
        self.assertEqual(publication_time(datetime(2026, 12, 23), "Ngày đăng: 23/12/2026"), "2026-12-23")
        self.assertEqual(explicit_timestamp("Ngày đăng: 23/12/2026 00:00"), "2026-12-23 00:00")
        self.assertEqual(explicit_timestamp("23:02 22-12-2026"), "2026-12-22 23:02")
        self.assertEqual(explicit_timestamp("2026-12-22T17:00:00Z"), "2026-12-23 00:00")

    def test_pccc_only_edit_time_does_not_appear_as_publication(self):
        url = "https://canhsatpccc.gov.vn/vi/news/a-1"
        html = '<meta name="Date.Modified" content="2026-12-23T18-00-00">'
        row = canhsatpccc.article_to_json_dict(canhsatpccc.parse_article(html, url))
        self.assertEqual(row["published_at"], "2026-12-23 18:00")
        self.assertFalse(row["publication_time_known"])
        html += '<time datetime="2026-12-23T00-00-00"></time>'
        row = canhsatpccc.article_to_json_dict(canhsatpccc.parse_article(html, url))
        self.assertEqual(row["source_published_at"], "2026-12-23 00:00")

    def test_moj_appraisal_distinguishes_real_midnight_from_a_padded_date(self):
        template = '<article><a href="/portal/tin-tuc/chi-tiet/a.html">Hồ sơ</a><p>{}</p></article>'
        for text, known in [("23/12/2026", False), ("23/12/2026 00:00", True)]:
            listing, = moj.extract_listing_articles(template.format(text), moj.APPRAISAL_URL)
            cached = moj.ParsedArticle(**moj.article_to_json_dict(listing))
            row = moj.article_to_json_dict(moj.parse_article_detail("<h1>Hồ sơ</h1>", cached))
            self.assertEqual(row["published_at"], "2026-12-23 00:00")
            self.assertIs(row["publication_time_known"], known)

    def test_moj_detail_can_add_time_without_changing_listing_schedule(self):
        listing = moj.ParsedArticle("Tin", "https://moj.gov.vn/a", "MOJ", "2026-12-23", "", moj.DEFAULT_PREFIXES[0])
        detail = '<span class="otime">23/12/2026 10:35</span>'
        row = moj.article_to_json_dict(moj.parse_article_detail(detail, listing))
        self.assertEqual(row["published_at"], "2026-12-23")
        self.assertEqual(row["source_published_at"], "2026-12-23 10:35")
        self.assertTrue(is_calendar_item(row))

    def test_fallback_and_modification_timestamps_are_not_publication(self):
        record = {"title": "Tin", "consultationStart": "2026-12-23T10:13:00+07:00"}
        draft = bocongan.parse_article_record(record, bocongan.DRAFT_DOCUMENT_CATEGORY_ID)
        self.assertEqual(draft.published_at, "2026-12-23 10:13")
        self.assertFalse(bocongan.article_to_json_dict(draft)["publication_time_known"])
        record["publishedAt"] = "2026-12-23T00:00:00+07:00"
        draft = bocongan.parse_article_record(record, bocongan.DRAFT_DOCUMENT_CATEGORY_ID)
        self.assertTrue(bocongan.article_to_json_dict(draft)["publication_time_known"])
        city = vbdt_hcm.parse_article_record({"ngaySua": "2026-12-23 19:30"})
        self.assertFalse(vbdt_hcm.article_to_json_dict(city)["publication_time_known"])
        issued = vbcp.ParsedDocument("Tin", "", "", "2026-12-23 09:30", "")
        self.assertFalse(vbcp.document_to_json_dict(issued)["publication_time_known"])

    def test_mof_existing_timed_article_and_creation_fallback(self):
        items = [{"title": "A", "publicationTime": "2026-12-23 09:30"},
                 {"title": "B", "createdDate": "2026-12-23 09:40"}]
        a, b = mof.extract_listing_articles({"data": items}, "news")
        self.assertNotIn("publication_time_known", mof.article_to_json_dict(a))
        self.assertFalse(mof.article_to_json_dict(b)["publication_time_known"])

    def test_moit_uses_publication_time_instead_of_deadline_or_sidebar(self):
        draft = bocongthuong.ParsedArticle("Tin", "https://moit.gov.vn/du-thao-van-ban/a", "BCT",
                                          "2026-12-23 00:00", "", publication_time_known=False)
        listing = bocongthuong.article_to_json_dict(draft)
        html = '<aside><time datetime="2026-12-23T13:00:00"></time></aside>'
        with patch.object(date_watch, "fetch_html", return_value=html):
            row = date_watch.enrich_row("ct-drafts", None, listing)
        self.assertFalse(row["publication_time_known"])
        html += '<meta property="article:published_time" content="2026-12-23T07:15:00Z">'
        with patch.object(date_watch, "fetch_html", return_value=html):
            row = date_watch.enrich_row("ct-drafts", None, listing)
        self.assertEqual(row["published_at"], "2026-12-23 14:15")
        self.assertIsNot(row.get("publication_time_known"), False)

    def test_actual_posting_field_overrides_issue_and_consultation_dates(self):
        legal = '<dl><dt>Ngày ban hành</dt><dd>21/12/2026</dd></dl>'
        html = legal + '<meta itemprop="datePublished" content="2026-12-23T09:30:00+07:00">'
        url = "https://mst.gov.vn/van-ban-phap-luat/100.htm"
        item = bokhcn.legal_article_to_json_dict(bokhcn.parse_article(html, url))
        self.assertEqual(item["published_at"], "2026-12-21 00:00")
        self.assertEqual(item["source_published_at"], "2026-12-23 09:30")
        draft = bvhttdl.ParsedBvhttdlArticle("Tin", "url", "Bộ", None, "", "Dự thảo", "")
        html = legal + '<dt>Ngày đăng</dt><dd>23/12/2026 09:30</dd><p>Thời hạn: 22/12/2026 - 03/01/2027</p>'
        item = bvhttdl.article_to_json_dict(bvhttdl.enrich_article_from_detail(draft, html))
        self.assertEqual(item["published_at"], "2026-12-22 00:00")
        self.assertEqual(item["source_published_at"], "2026-12-23 09:30")

    def test_vib_detail_clock_survives_date_only_poll(self):
        listing = vibonline.ParsedArticle("Tin", "https://vibonline.com.vn/du_thao/a", "VIB", "2026-12-23", "")
        for raw in ("16:02 23-12-2026", "23/12/2026 16:02"):
            html = f'<div class="draf-detail-tool"><p>{raw}</p></div>'
            with patch.object(date_watch, "fetch_html", return_value=html):
                item = date_watch.enrich_row("vib", None, vibonline.article_to_json_dict(listing))
            self.assertEqual(item["published_at"], "2026-12-23")
            self.assertEqual(item["source_published_at"], "2026-12-23 16:02")
            self.assertTrue(is_calendar_item(item))
