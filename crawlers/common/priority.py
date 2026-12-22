"""The 12 document sources and the evidence allowed to trigger file-based alerts."""
from urllib.parse import urlsplit

from .keywords import TOPIC_KEYWORDS

# Use the actual public listings. In particular the two Government grids overlap
# but each contains documents absent from the other.
PRIORITY = {
    "ca-drafts": "https://bocongan.gov.vn/chinh-sach-phap-luat/lay-y-kien-du-thao",
    "ct-laws": "https://moit.gov.vn/van-ban-phap-luat",
    "ct-drafts": "https://moit.gov.vn/du-thao-van-ban",
    "moj-appraisals": "https://moj.gov.vn/portal/tin-tuc/chuyen-muc/tai-lieu-tham-dinh.html",
    "vh-drafts": "https://bvhttdl.gov.vn/van-ban-du-thao",
    "vh-laws": "https://bvhttdl.gov.vn/van-ban-quan-ly",
    "mst-laws": "https://mst.gov.vn/van-ban-phap-luat.htm",
    "mst-drafts": "https://mst.gov.vn/van-ban-phap-luat/y-kien-nguoi-dan.htm",
    "mst-orders": "https://mst.gov.vn/van-ban-phap-luat/chi-dao-dieu-hanh.htm",
    "cp": "https://vanban.chinhphu.vn/",
    "cp-class1": "https://vanban.chinhphu.vn/he-thong-van-ban?classid=1&mode=1",
    "vib": "https://vibonline.com.vn/du-thao",
}


def is_source_item(source: str, item: dict) -> bool:
    """Source names come from the listing jobs, never from the downloaded files."""
    if source not in PRIORITY:
        return False
    url = urlsplit(item.get("url") or "")
    if url.scheme not in {"http", "https"} or not url.hostname:
        return False
    if url.hostname.removeprefix("www.") != urlsplit(PRIORITY[source]).hostname:
        return False
    if source == "moj-appraisals":
        return (item.get("category_url") or "").split("?")[0].split("#")[0] == PRIORITY[source]
    return True


def is_vib_draft(item: dict) -> bool:
    return is_source_item("vib", item) and urlsplit(item["url"]).path.startswith(("/du_thao/", "/du-thao/"))


def file_topics(item: dict) -> list[str]:
    """Revalidate persisted evidence against today's topics without matching file names."""
    evidence = item.get("attachment_match")
    if not isinstance(evidence, dict) or not is_source_item(evidence.get("source"), item):
        return []
    links = (item.get("download_urls") or []) + (item.get("attachment_urls") or [])
    if not evidence.get("url") or evidence["url"] not in links:
        return []
    return [word for word in evidence.get("topics", []) if word in TOPIC_KEYWORDS]
