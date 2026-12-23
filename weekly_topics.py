"""Chọn một lĩnh vực chính cho mỗi tin trong bản tin tuần."""
import re

from crawlers.common.keywords import keyword_hits


# Khi hai nhóm có cùng số dấu hiệu, ưu tiên nhóm đứng trước.
FIELDS = {
    "Sở hữu trí tuệ": [
        "sở hữu trí tuệ", "SHTT", "quyền tác giả", "quyền liên quan", "bản quyền",
        "tác phẩm số", "sao chép tác phẩm", "sử dụng tác phẩm", "phân phối tác phẩm",
        "nhãn hiệu", "sáng chế", "kiểu dáng công nghiệp", "sở hữu công nghiệp",
        "bí mật kinh doanh", "chỉ dẫn địa lý", "hàng giả", "giấy phép sử dụng nội dung",
        "quyền sao chép tạm thời",
    ],
    "Trí tuệ nhân tạo": ["trí tuệ nhân tạo", "artificial intelligence"],
    "Quảng cáo": ["quảng cáo"],
    "Bảo vệ người tiêu dùng": ["người tiêu dùng"],
    "Cạnh tranh": ["cạnh tranh", "tập trung kinh tế", "độc quyền"],
    "An ninh mạng": ["an ninh mạng", "an toàn thông tin", "mã độc", "tấn công mạng"],
    "Dữ liệu và quyền riêng tư": [
        "dữ liệu", "quyền riêng tư", "bảo mật thông tin", "định danh và xác thực điện tử",
    ],
    "Thương mại điện tử": ["thương mại điện tử", "TMĐT", "giao dịch điện tử", "hợp đồng điện tử"],
    "Viễn thông": ["viễn thông", "tin nhắn rác", "cuộc gọi rác", "thư điện tử rác"],
    "Truyền thông và nội dung số": [
        "truyền hình", "phát thanh", "nội dung số", "mạng xã hội", "kiểm duyệt nội dung",
        "thông tin sai sự thật", "tin sai sự thật", "tin giả", "công nghiệp văn hóa",
    ],
    "Công nghệ và nền tảng số": [
        "chuyển đổi số", "kinh tế số", "công nghệ số", "bán dẫn", "R&D", "công nghệ cao",
        "ứng dụng di động", "đổi mới sáng tạo", "nền tảng số", "nền tảng trực tuyến",
        "nền tảng trung gian", "dịch vụ số", "dịch vụ trung gian", "dịch vụ lưu trữ",
    ],
    "Tài sản mã hóa": ["tài sản mã hóa"],
    "Thương mại và đầu tư": [
        "xuyên biên giới", "thương mại quốc tế", "hàng hóa", "luật thương mại",
        "ngoại thương", "đầu tư nước ngoài", "luật đầu tư", "kinh doanh bất động sản",
    ],
}


def classify(title: str, topics: list[str], summary: str) -> str:
    for text in (title, " | ".join(topics or []), summary):
        if not text:
            continue
        # Phân biệt chữ viết tắt AI với đại từ “ai”.
        text = re.sub(r"\bAI\b", "trí tuệ nhân tạo", text)
        scores = {name: len(keyword_hits(text, words, whole_words=True))
                  for name, words in FIELDS.items()}
        best = max(scores, key=scores.get)
        if scores[best]:
            return best
    return "Lĩnh vực khác"
