"""Identity and date precision shared by discovery and WhatsApp delivery."""
import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit


def document_key(item: dict) -> str:
    url = urlsplit(item.get("url") or "")
    host = (url.hostname or "").lower().removeprefix("www.")
    params = [(k, v) for k, v in parse_qsl(url.query, keep_blank_values=True)
              if not k.lower().startswith("utm_") and k.lower() not in {"fbclid", "gclid"}]
    if host == "vanban.chinhphu.vn":
        for key, value in params:
            if key.lower() == "docid" and value.isdigit():
                return f"vanban.chinhphu.vn/docid/{value}"
    # Keep dtid, vbid, dDocName and other document identifiers in the query.
    return urlunsplit(("", host, url.path.rstrip("/"), urlencode(sorted(params)), ""))


def is_calendar_item(item: dict) -> bool:
    """Only document listings and items known to lack an explicit time use fast delivery."""
    if not item.get("url"):
        return False
    if item.get("date_only") is not None:
        return bool(item["date_only"])
    if re.fullmatch(r"(?:\d{4}[-/]\d{1,2}[-/]\d{1,2}|\d{1,2}[-/]\d{1,2}[-/]\d{4})",
                    (item.get("published_at") or "").strip()):
        return True
    return is_calendar_url(item["url"])


def is_calendar_url(value: str) -> bool:
    """Recognize legal sections independently of any timestamp on a news item."""
    url = urlsplit(value)
    host = (url.hostname or "").lower().removeprefix("www.")
    path = url.path.lower()
    if host in {"vanban.chinhphu.vn", "vanban.hanoi.gov.vn", "duthaoonline.quochoi.vn"}:
        return True
    if host == "bocongan.gov.vn":
        return path.startswith("/chinh-sach-phap-luat/lay-y-kien-du-thao/")
    if host == "moit.gov.vn":
        return path.startswith(("/van-ban-phap-luat/", "/du-thao-van-ban/"))
    if host == "mst.gov.vn":
        return path.startswith("/van-ban-phap-luat/")
    if host == "bvhttdl.gov.vn":
        return path.startswith(("/van-ban-quan-ly", "/van-ban-du-thao", "/van-ban-chi-tiet",
                                "/y-kien-cho-van-ban-du-thao"))
    return False
