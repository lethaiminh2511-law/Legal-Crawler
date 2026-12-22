import inspect
import sys
import tempfile
import unittest
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace
from unicodedata import normalize
from unittest.mock import patch

from crawlers.bokhcn import is_relevant_article as is_relevant_bokhcn
from crawlers.common.models import ParsedArticle as CommonArticle
from crawlers.common.keywords import LEGAL_KEYWORDS, TOPIC_KEYWORDS, keyword_hits
from crawlers.moj import APPRAISAL_URL
from crawlers.duthaoonline import ParsedArticle as DuthaoOnlineArticle
from crawlers.duthaoonline import is_relevant_article as is_relevant_duthaoonline
from crawlers.vbdt_hcm import ParsedArticle as VbdtHcmArticle
from crawlers.vbdt_hcm import is_relevant_article as is_relevant_vbdt_hcm
from crawlers.vibonline import ParsedArticle as VibOnlineArticle
from crawlers.vibonline import is_relevant_article as is_relevant_vibonline
from crawlers.vbcp import ParsedDocument, is_relevant_document


class CrawlerKeywordRequirementsTest(unittest.TestCase):
    def test_new_topics_are_explicit_and_unique(self):
        for topic in ("công nghiệp bán dẫn", "công nghệ số trọng điểm", "R&D"):
            with self.subTest(topic=topic):
                self.assertEqual(TOPIC_KEYWORDS.count(topic), 1)
                self.assertNotIn(topic, LEGAL_KEYWORDS)
                self.assertIn(topic, keyword_hits(topic.upper(), TOPIC_KEYWORDS))
        self.assertEqual(keyword_hits("R&D, r & d, R&amp;D", TOPIC_KEYWORDS), ["R&D"])

    def test_topic_is_required_and_sufficient_across_sources(self):
        # Blank source metadata prevents category names from satisfying either group.
        item = SimpleNamespace(
            source="", category="", category_url="", document_type="", status="",
            issuing_agency="", document_number="", code="", agency="",
        )
        cases = [
            ("Nghị định về công nghiệp bán dẫn", "", True),
            ("Dự thảo", normalize("NFD", "CÔNG NGHIỆP BÁN DẪN"), True),
            ("Thông tư", "Công nghệ số trọng điểm", True),
            ("Quyết định về R&D", "", True),
            ("Nghị định", "kinh phí (r & d)", True),
            ("Dự thảo", "quỹ R&amp;D", True),
            ("Dự thảo", "R&Digital và HR&D", False),
            ("Nghị định", "kế hoạch chung", False),
            ("Công nghiệp bán dẫn", "", True),
            ("Tin mới", "Công nghệ số trọng điểm", True),
            ("Đầu tư cho R&D", "", True),
            ("Tin mới", "Quỹ r & d", True),
            ("Tin mới", "Phát triển nền tảng số", True),
            ("Lịch công tác", "Kế hoạch chung", False),
        ]
        for path in sorted(Path("crawlers").glob("*.py")):
            if path.name == "__init__.py":
                continue
            source = import_module(f"crawlers.{path.stem}")
            matches = source.is_relevant_document if path.stem == "vbcp" else source.is_relevant_article
            categories = ["", APPRAISAL_URL] if path.stem == "moj" else [""]
            for category in categories:
                item.category_url = category
                for title, summary, expected in cases:
                    with self.subTest(source=path.stem, category=category, title=title, summary=summary):
                        item.title, item.summary_raw = title, summary
                        self.assertEqual(matches(item), expected)

    def test_draft_crawlers_require_only_a_topic_by_default(self):
        cases = [
            (
                is_relevant_bokhcn,
                CommonArticle(
                    title="Dự thảo nghị định mới",
                    url="https://example.test/legal-only",
                    source="Test",
                    published_at=None,
                    summary_raw="Lấy ý kiến góp ý dự thảo",
                ),
                CommonArticle(
                    title="Bảo vệ dữ liệu cá nhân",
                    url="https://example.test/topic-only",
                    source="Test",
                    published_at=None,
                    summary_raw="Quản trị dữ liệu và quyền riêng tư",
                ),
                CommonArticle(
                    title="Dự thảo nghị định về dữ liệu cá nhân",
                    url="https://example.test/both",
                    source="Test",
                    published_at=None,
                    summary_raw="Lấy ý kiến bảo vệ dữ liệu cá nhân",
                ),
            ),
            (
                is_relevant_duthaoonline,
                DuthaoOnlineArticle(
                    title="Dự thảo nghị định mới",
                    url="https://example.test/legal-only",
                    source="Test",
                    published_at=None,
                    summary_raw="Lấy ý kiến góp ý dự thảo",
                    category="du-thao-luat",
                    status="Đang lấy ý kiến",
                    document_type="Dự thảo luật",
                ),
                DuthaoOnlineArticle(
                    title="Bảo vệ dữ liệu cá nhân",
                    url="https://example.test/topic-only",
                    source="Test",
                    published_at=None,
                    summary_raw="Quản trị dữ liệu và quyền riêng tư",
                    category="du-thao-luat",
                    status="Đang xử lý",
                    document_type="Tin chung",
                ),
                DuthaoOnlineArticle(
                    title="Dự thảo nghị định về dữ liệu cá nhân",
                    url="https://example.test/both",
                    source="Test",
                    published_at=None,
                    summary_raw="Lấy ý kiến bảo vệ dữ liệu cá nhân",
                    category="du-thao-luat",
                    status="Đang lấy ý kiến",
                    document_type="Dự thảo luật",
                ),
            ),
            (
                is_relevant_vbdt_hcm,
                VbdtHcmArticle(
                    title="Dự thảo nghị định mới",
                    url="https://example.test/legal-only",
                    source="Test",
                    published_at=None,
                    summary_raw="Lấy ý kiến góp ý dự thảo",
                ),
                VbdtHcmArticle(
                    title="Bảo vệ dữ liệu cá nhân",
                    url="https://example.test/topic-only",
                    source="Test",
                    published_at=None,
                    summary_raw="Quản trị dữ liệu và quyền riêng tư",
                ),
                VbdtHcmArticle(
                    title="Dự thảo nghị định về dữ liệu cá nhân",
                    url="https://example.test/both",
                    source="Test",
                    published_at=None,
                    summary_raw="Lấy ý kiến bảo vệ dữ liệu cá nhân",
                ),
            ),
            (
                is_relevant_vibonline,
                VibOnlineArticle(
                    title="Dự thảo nghị định mới",
                    url="https://example.test/legal-only",
                    source="Test",
                    published_at=None,
                    summary_raw="Lấy ý kiến góp ý dự thảo",
                    document_type="Dự thảo luật",
                ),
                VibOnlineArticle(
                    title="Bảo vệ dữ liệu cá nhân",
                    url="https://example.test/topic-only",
                    source="Test",
                    published_at=None,
                    summary_raw="Quản trị dữ liệu và quyền riêng tư",
                    document_type="Tin chung",
                ),
                VibOnlineArticle(
                    title="Dự thảo nghị định về dữ liệu cá nhân",
                    url="https://example.test/both",
                    source="Test",
                    published_at=None,
                    summary_raw="Lấy ý kiến bảo vệ dữ liệu cá nhân",
                    document_type="Dự thảo luật",
                ),
            ),
        ]

        for relevance_check, legal_only, topic_only, both in cases:
            with self.subTest(crawler=relevance_check.__module__):
                self.assertFalse(relevance_check(legal_only))
                self.assertTrue(relevance_check(topic_only))
                self.assertTrue(relevance_check(both))

    def test_vbcp_requires_only_a_topic_by_default(self):
        legal_only = ParsedDocument(
            title="Nghị định mới",
            url="https://example.test/legal-only",
            source="Test",
            published_at=None,
            summary_raw="Ban hành quy định chi tiết",
        )
        topic_only = ParsedDocument(
            title="Bảo vệ dữ liệu cá nhân",
            url="https://example.test/topic-only",
            source="Test",
            published_at=None,
            summary_raw="Quản trị dữ liệu và quyền riêng tư",
        )
        both = ParsedDocument(
            title="Nghị định về dữ liệu cá nhân",
            url="https://example.test/both",
            source="Test",
            published_at=None,
            summary_raw="Ban hành quy định chi tiết về bảo vệ dữ liệu cá nhân",
        )

        self.assertFalse(is_relevant_document(legal_only))
        self.assertTrue(is_relevant_document(topic_only))
        self.assertTrue(is_relevant_document(both))

    def test_crawler_entrypoints_and_cli_require_only_a_topic(self):
        expected = {"filter_relevant": True, "require_legal_keyword": False, "require_topic_keyword": True}
        for path in sorted(Path("crawlers").glob("*.py")):
            if path.name == "__init__.py":
                continue
            source = import_module(f"crawlers.{path.stem}")
            [crawler] = [fn for name, fn in inspect.getmembers(source, inspect.isfunction)
                         if name.startswith("crawl_")]
            signature = inspect.signature(crawler)
            with self.subTest(source=path.stem, mode="default"):
                self.assertEqual({key: signature.parameters[key].default for key in expected}, expected)
            with self.subTest(source=path.stem, mode="CLI"), tempfile.TemporaryDirectory() as tmp:
                argv = [str(path), "--output", str(Path(tmp) / "articles.json")]
                with patch.object(sys, "argv", argv), patch.object(source, crawler.__name__, return_value=[]) as run:
                    source.main()
                run.assert_called_once()
                args = signature.bind(*run.call_args.args, **run.call_args.kwargs)
                args.apply_defaults()
                self.assertEqual({key: args.arguments[key] for key in expected}, expected)

    def test_crawler_cli_paths_do_not_disable_keyword_filtering(self):
        forbidden_patterns = [
            "--no-filter",
            "--filter-relevant",
            "--require-topic-keyword",
            "filter_relevant=not args.no_filter",
            "filter_relevant=args.filter_relevant",
            "require_topic_keyword=args.require_topic_keyword",
        ]

        for crawler_path in Path("crawlers").glob("*.py"):
            if crawler_path.name == "__init__.py":
                continue

            source = crawler_path.read_text(encoding="utf-8")
            for pattern in forbidden_patterns:
                with self.subTest(crawler=crawler_path.name, pattern=pattern):
                    self.assertNotIn(pattern, source)


if __name__ == "__main__":
    unittest.main()
