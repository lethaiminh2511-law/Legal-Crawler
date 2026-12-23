import unittest

from crawlers.common.keywords import TOPIC_KEYWORDS
from weekly_topics import classify


class WeeklyTopics(unittest.TestCase):
    def test_all_alert_topics_are_covered(self):
        for topic in TOPIC_KEYWORDS:
            with self.subTest(topic=topic):
                self.assertNotEqual(classify("", [topic], ""), "Lĩnh vực khác")

    def test_precedence_and_fallback(self):
        self.assertEqual(classify("Luật Sở hữu trí tuệ", ["cạnh tranh"], "quảng cáo"), "Sở hữu trí tuệ")
        self.assertEqual(classify("Dự thảo", ["quảng cáo trực tuyến"], "bản quyền"), "Quảng cáo")
        self.assertEqual(classify("Tài liệu", [], "Về R &amp; D"), "Công nghệ và nền tảng số")
        self.assertEqual(classify("", [], ""), "Lĩnh vực khác")

    def test_boundaries(self):
        self.assertEqual(classify("Ai có thể yêu cầu thông tin giải trình?", [], ""), "Lĩnh vực khác")
        self.assertEqual(classify("Hướng dẫn về AI", [], ""), "Trí tuệ nhân tạo")
        self.assertEqual(classify("Công nghệ AI và bản quyền tác giả", [], ""), "Sở hữu trí tuệ")
