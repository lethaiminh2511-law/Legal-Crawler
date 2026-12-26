import json
import os
import tempfile
import unittest
from contextlib import closing
from unittest.mock import patch

import legal_ai
import whatsapp_sender
from crawlers import bokhcn

TITLE = "Đà Nẵng tăng nguồn lực thúc đẩy chuyển đổi số tại cơ sở"
LEAD = "Thành phố hỗ trợ các tổ công nghệ số trong giai đoạn 2027 - 2030."
FACT = "HĐND thành phố thông qua Nghị quyết số 139/2026/NQ-HĐND."
URL = "https://mst.gov.vn/da-nang-tang-nguon-luc-thuc-day-chuyen-doi-so-tai-co-so-197261222161618046.htm"


def news(markup):
    html = f'<meta name="description" content="{TITLE}"><h1>{TITLE}</h1>' + markup
    return bokhcn.legal_article_to_json_dict(bokhcn.parse_article(html, URL))


class MstNewsReview(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, LEGAL_AI_DIR=directory, LEGAL_AI_ENABLED="1",
                                     LEGAL_AI_WHATSAPP="1"))
        self.enterContext(patch.object(legal_ai, "read_config", return_value=(None, "mock")))
        self.post = self.enterContext(patch("requests.Session.post"))
        self.respond(FACT)

    def respond(self, quote, summary="Thành phố hỗ trợ chuyển đổi số.", impacts=None):
        result = dict(summary=summary, quote=quote, impacts=impacts or [])
        self.post.return_value.json.return_value = dict(status="completed", output=[
            dict(type="message", content=[dict(type="output_text", text=json.dumps(result))])])

    def test_mst_html_to_whatsapp_uses_sapo_and_body_without_recommendations(self):
        item = news(f"""
            <meta property="og:description" content="{TITLE}">
            <h2 data-role="sapo" class="detail-sapo"><p>{LEAD}</p></h2>
            <div data-role="content" class="detail-content afcbc-body" itemprop="articleBody">
              <p>{FACT}</p><div type="Photo"><p>Chú thích ảnh</p></div>
              <p>Địa bàn có 1.454 tổ.</p>
              <div type="RelatedNewsBox"><p>Tham khảo thêm về bán dẫn</p></div>
            </div><footer>Tin ngoài bài</footer>""")
        self.assertEqual(item["summary_raw"], LEAD)
        message = whatsapp_sender.WhatsAppBatch().prepare(json.loads(json.dumps(item)))
        body = self.post.call_args.kwargs["json"]["input"]
        for text in (TITLE, LEAD, FACT, "1.454 tổ"):
            self.assertEqual(body.count(text), 1)
        for text in ("Chú thích ảnh", "Tham khảo thêm", "Tin ngoài bài"):
            self.assertNotIn(text, body)
        self.assertIn("Thành phố hỗ trợ chuyển đổi số.", message)
        self.assertNotIn("🎯", message)
        self.assertIn(URL, message)
        self.assertNotIn(FACT, message)

    def test_og_and_body_fallbacks_never_repeat_the_lead(self):
        for markup, expected in (
            (f'<meta property="og:description" content="{LEAD}">', LEAD),
            (f'<div itemprop="articleBody"><p>{FACT}</p><p>{LEAD}</p></div>', FACT),
            (f'<h2 class="detail-sapo">{LEAD}</h2><div data-role="content"><p>{LEAD}</p></div>', LEAD),
        ):
            with self.subTest(markup=markup):
                item = news(markup)
                self.assertEqual(item["summary_raw"], expected)
                uid = legal_ai.enqueue(item)
                with closing(legal_ai.connect()) as db:
                    body, = db.execute("SELECT body FROM jobs WHERE id=?", (uid,)).fetchone()
                self.assertEqual(body.count(expected), 1)
                self.assertIn(expected, whatsapp_sender.article_text(item))

    def test_title_only_skips_ai_and_does_not_repeat_heading_in_legacy_alerts(self):
        for item in (news(""), dict(title=TITLE, url=URL, summary_raw=TITLE),
                     dict(title=TITLE, url=URL, summary_raw=TITLE.upper() + "…", date_only=True)):
            with self.subTest(item=item):
                message = whatsapp_sender.WhatsAppBatch().prepare(item)
                self.assertEqual(message.count(TITLE), 1)
                self.assertNotIn(TITLE.upper(), message)
                self.assertNotIn("Tóm tắt", message)
                self.assertIn(URL, message)
        self.post.assert_not_called()

    def test_title_quote_rejected_and_fallback_is_only_the_source_lead(self):
        self.respond(TITLE)
        item = news(f'<h2 class="detail-sapo">{LEAD}</h2><div class="detail-content"><p>{FACT}</p></div>')
        message = whatsapp_sender.WhatsAppBatch().prepare(item)
        self.assertIn(LEAD, message)
        self.assertNotIn(FACT, message)
        self.assertNotIn("Thành phố hỗ trợ chuyển đổi số.", message)

    def test_legacy_mst_lead_is_evidence_but_the_title_is_not(self):
        self.respond(TITLE)
        item = dict(title=TITLE, url=URL, summary_raw=LEAD)
        message = whatsapp_sender.WhatsAppBatch().prepare(item)
        self.assertEqual(self.post.call_args.kwargs["json"]["input"], f"{TITLE}\n\n{LEAD}")
        self.assertEqual(message, whatsapp_sender.article_text(item))

    def test_fallback_templates_keep_subheadings_and_only_one_copy_of_the_lead(self):
        for attr in ('itemprop="articleBody"', 'data-role="content"', 'class="detail-content"'):
            for tag in ("h2", "p"):
                with self.subTest(attr=attr, tag=tag):
                    item = news(f'''<div {attr}><{tag}>{TITLE}</{tag}>
                        <h2>Các khoản hỗ trợ</h2><p>{LEAD}</p><p>{FACT}</p></div>''')
                    self.assertEqual(item["summary_raw"], LEAD)
                    self.assertEqual(legal_ai.web_input(TITLE, item),
                                     ("article", f"{TITLE}\n\nCác khoản hỗ trợ {LEAD} {FACT}"))

    def test_explicit_article_body_takes_priority_over_generic_content(self):
        item = news(f'''<div data-role="content">Thông tin của trang</div>
            <div itemprop="articleBody"><p>{FACT}</p></div>''')
        self.assertEqual(item["summary_raw"], FACT)
        self.assertEqual(item["article_body"], FACT)

    def test_body_changes_invalidate_cache_and_multibyte_input_stays_bounded(self):
        def article(value):
            return news(f'<h2 class="detail-sapo">{LEAD}</h2><div class="detail-content"><p>{value}</p></div>')
        uid = legal_ai.enqueue(article(FACT))
        changed = legal_ai.enqueue(article(FACT + " Đà Nẵng" * 3000))
        self.assertNotEqual(uid, changed)
        with closing(legal_ai.connect()) as db:
            body, = db.execute("SELECT body FROM jobs WHERE id=?", (changed,)).fetchone()
        self.assertLessEqual(len(body.encode()), 16000)
        self.assertGreater(len(body.encode()), 15995)
        self.assertNotIn("\ufffd", body)

    def test_content_outer_headline_is_not_evidence_and_body_starts_with_one_lead(self):
        html = f'''
            <meta property="og:title" content="{TITLE}">
            <meta name="description" content="{LEAD}">
            <div class="detail-content contentOuter" itemprop="articleBody">
              <div data-check-position="body_start"></div>
              <h2>{TITLE}</h2><p><b><i>{LEAD}</i></b></p>
              <h2>Các khoản hỗ trợ</h2><p>{FACT}</p>
            </div>'''
        item = bokhcn.legal_article_to_json_dict(bokhcn.parse_article(html, URL))
        self.respond(TITLE)
        message = whatsapp_sender.WhatsAppBatch().prepare(item)
        self.assertEqual(self.post.call_args.kwargs["json"]["input"],
                         f"{TITLE}\n\n{LEAD} Các khoản hỗ trợ {FACT}")
        self.assertIn(LEAD, message)
        self.assertNotIn("Thành phố hỗ trợ chuyển đổi số.", message)

    def test_video_caption_and_related_cards_cannot_substitute_for_body(self):
        item = news('''<div class="detail-content">
            <div type="VideoStream"><div class="VideoCMS_Caption"><p>Chú thích video.</p></div></div>
            <div type="RelatedNewsBox"><p>Tin liên quan về chuyển đổi số.</p></div></div>''')
        message = whatsapp_sender.WhatsAppBatch().prepare(item)
        self.assertNotIn("Chú thích", message)
        self.assertNotIn("Tóm tắt", message)
        self.post.assert_not_called()

    def test_empty_template_and_sidebar_do_not_hide_the_actual_article(self):
        item = news(f'''
            <aside><div class="summary">Mô tả của một bài khác</div></aside>
            <div data-role="content"></div>
            <div class="detail-content"><div type="Photo"><p>Ảnh</p></div></div>
            <div class="detail-content" itemprop="articleBody"><p>{FACT}</p></div>''')
        self.assertEqual(item["summary_raw"], FACT)
        self.assertEqual(item["article_body"], FACT)
        self.assertNotIn("Mô tả của một bài khác", whatsapp_sender.article_text(item))

    def test_old_mst_records_missing_a_distinct_summary_never_consume_quota(self):
        for lead in (None, "  ", TITLE.upper() + "…", TITLE.replace(" ", "  ") + "."):
            with self.subTest(lead=lead):
                message = whatsapp_sender.WhatsAppBatch().prepare(dict(title=TITLE, url=URL, summary_raw=lead))
                self.assertNotIn("Tóm tắt", message)
                self.assertIn(URL, message)
                self.assertEqual(message.count(TITLE), 1)
        with closing(legal_ai.connect()) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM quota").fetchone()[0], 0)
        self.post.assert_not_called()

    def test_no_public_missing_input_comment_even_with_a_valid_quote(self):
        item = news(f'<h2 class="detail-sapo">{LEAD}</h2><div class="detail-content"><p>{FACT}</p></div>')
        disclaimer = "Phần được cung cấp chỉ là tiêu đề nên chưa có căn cứ để tóm tắt thêm nội dung cụ thể."
        self.respond(FACT, summary=disclaimer)
        for preview in (False, True):
            message = whatsapp_sender.WhatsAppBatch().prepare(item, cached_only=preview)
            self.assertIn(LEAD, message)
            self.assertNotIn(disclaimer, message)
            self.assertIn(URL, message)
        self.post.assert_called_once()

    def test_embedded_related_news_and_hidden_templates_are_never_the_lead(self):
        unrelated = "Nội dung không thuộc bài chính."
        for markup in (
            f'<div class="detail-content"><div type="RelatedNewsBox"><div data-role="content">{unrelated}</div></div></div>',
            f'<div type="RelatedNewsBox"><div class="summary">{unrelated}</div></div>',
            f'<section hidden><div class="detail-content">{unrelated}</div></section>',
        ):
            with self.subTest(markup=markup):
                item = news(markup + f'<div class="detail-content"><p>{FACT}</p></div>')
                self.assertEqual(item["summary_raw"], FACT)
                self.assertEqual(item["article_body"], FACT)

    def test_cached_comment_about_missing_input_falls_back_without_new_request(self):
        item = news(f'<h2 class="detail-sapo">{LEAD}</h2><div class="detail-content"><p>{FACT}</p></div>')
        uid = legal_ai.enqueue(item)
        result = dict(summary="Không đủ thông tin để tóm tắt bài viết.", quote=FACT, impacts=[])
        with closing(legal_ai.connect()) as db, db:
            db.execute("UPDATE jobs SET status='ready', result=? WHERE id=?", (json.dumps(result), uid))
        message = whatsapp_sender.WhatsAppBatch().prepare(item, cached_only=True)
        self.assertNotIn(result["summary"], message)
        self.assertIn(LEAD, message)
        self.post.assert_not_called()

    def test_missing_impact_reason_does_not_hide_verified_summary_or_other_roles(self):
        item = news(f'<div class="detail-content"><p>{FACT}</p></div>')
        notice = "Chưa xác định được đối tượng chịu tác động."
        reason = "Thành phố thông qua nghị quyết."
        self.respond(FACT, summary="Đà Nẵng đã thông qua nghị quyết.", impacts=[
            dict(role="other", level="possible", quote=FACT, reason=notice),
            dict(role="other", level="direct", quote=FACT, reason=reason),
        ])
        for cached_only in (False, True):
            message = whatsapp_sender.WhatsAppBatch().prepare(item, cached_only=cached_only)
            self.assertIn("Đà Nẵng đã thông qua nghị quyết.", message)
            self.assertIn(reason, message)
            self.assertNotIn(notice, message)
        self.post.assert_called_once()
