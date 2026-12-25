"""Download public attachments without inheriting crawler credentials or cookies."""
from __future__ import annotations

import json
import re
from email.message import Message
from email.utils import collapse_rfc2231_value
from time import monotonic
from urllib.parse import unquote, urldefrag, urljoin, urlsplit

import requests
from bs4 import BeautifulSoup
from urllib3.exceptions import HTTPError as TransportError

# Exact site names from the twelve priority sections and their attachment servers.
DOCUMENT_HOSTS = frozenset({
    "bocongan.gov.vn", "moit.gov.vn", "moj.gov.vn", "portalmedia.moj.gov.vn",
    "bvhttdl.gov.vn", "mst.gov.vn", "mic.mediacdn.vn",
    "vanban.chinhphu.vn", "datafiles.chinhphu.vn", "vibonline.com.vn", "www.vibonline.com.vn",
})
MAX_DOWNLOAD_BYTES = 64 * 1024 * 1024
DOWNLOAD_SECONDS = 120
MAX_REDIRECTS = 3
FILE_SUFFIX = re.compile(r"\.(?:docx?|docm|xlsx?|pdf|zip|rar|7z)$", re.I)


def _check_url(url: str) -> str:
    if not isinstance(url, str) or len(url) > 8192 or re.search(r"[\\\x00-\x1f\x7f]", url):
        raise ValueError("Invalid attachment URL")
    parts = urlsplit(url)
    # Checking the complete authority also excludes userinfo and alternate ports.
    if parts.scheme != "https" or parts.netloc.lower() not in DOCUMENT_HOSTS:
        raise ValueError("Untrusted attachment origin")
    return urldefrag(url).url


# Only permit a ministry's own site and its known file servers.
MEDIA_HOSTS = {
    "moj.gov.vn": {"portalmedia.moj.gov.vn"},
    "mst.gov.vn": {"mic.mediacdn.vn"},
    "vanban.chinhphu.vn": {"datafiles.chinhphu.vn"},
    "vibonline.com.vn": {"www.vibonline.com.vn"},
}


def normalize_attachment_url(raw: str, base_url: str) -> str:
    """Resolve public file links without crossing between unrelated publishers."""
    if not isinstance(raw, str) or not raw.strip() or raw.strip().startswith("#"):
        return ""
    try:
        base = urlsplit(base_url).netloc.lower().removeprefix("www.")
        parts = urlsplit(urljoin(base_url, raw.strip()))
        if parts.netloc.lower() not in {base, *MEDIA_HOSTS.get(base, ())}:
            return ""
        if parts.scheme == "http":
            parts = parts._replace(scheme="https")
        link = _check_url(parts.geturl())
        return link if link != urldefrag(base_url).url else ""
    except ValueError:
        return ""


def normalized_links(candidates, url: str) -> list[str]:
    return list(dict.fromkeys(
        link for raw in candidates if (link := normalize_attachment_url(raw, url))
        and FILE_SUFFIX.search(unquote(urlsplit(link).path))
    ))


def attachment_links(name: str, html: str, url: str) -> list[str]:
    """Use the same per-section selectors for both the digest and the fast poll."""
    if name == "vib":
        return _vib_links(html, url)
    selectors = {
        "ct-laws": ".frame-vb iframe[src], .detail-content .fileAttack a[href]",
        "ct-drafts": ".fileAttack a[href]",
        "vh-drafts": '.gyk-detail-files a[href]',
        "vh-laws": ".vb-detail a[href]",
    }
    selector = selectors.get(name)
    if name.startswith("mst-"):
        selector = 'a.doc-download[href], .doc-download a[href], a[href*="mediacdn.vn/document/"]'
    if not selector:
        return []
    soup = BeautifulSoup(html, "html.parser")
    if name == "vh-drafts" and not soup.select_one(".gyk-detail-files"):
        selector = 'a[href*="/uploads/"]'
    candidates = [node.get("href") or node.get("src") for node in soup.select(selector)]
    if name == "vh-laws":
        # Related documents in the same page must never be attributed to this one.
        match = re.search(r"window\.__VB_DETAIL__\s*=\s*(\{.*?\})\s*;", html, flags=re.S)
        if match:
            try:
                data = json.loads(match[1]).get("TaiLieuDinhKem") or []
                if isinstance(data, str):
                    data = json.loads(data)
                if isinstance(data, list):
                    candidates.extend(f.get("RelativeUrl") or f.get("FileUrl")
                                      for f in data if isinstance(f, dict))
            except (ValueError, AttributeError):
                pass  # A malformed metadata field need not invalidate the visible links.
    return normalized_links(candidates, url)


def _vib_links(html: str, url: str) -> list[str]:
    """Limit VIB downloads to this draft, excluding related posts and navigation."""
    base = urlsplit(url)
    if base.netloc.lower() not in {"vibonline.com.vn", "www.vibonline.com.vn"} or base.scheme not in {"http", "https"}:
        return []
    origin = base._replace(scheme="https", fragment="").geturl()
    soup = BeautifulSoup(html, "html.parser")
    links: dict[str, None] = {}
    for tag in soup.select("a[href], [data-file], [data-url], iframe[src], embed[src]"):
        if tag.find_parent(class_=re.compile(r"related|sidebar|other-draf", re.I)):
            continue
        item = tag.find_parent(class_="file-item") or "file-item" in tag.get("class", ())
        for attr in ("data-file", "data-url", "href", "src"):
            link = normalize_attachment_url(tag.get(attr), origin)
            if not link:
                continue
            path = unquote(urlsplit(link).path)
            if FILE_SUFFIX.search(path) and (item or tag.find_parent(class_="draf-content-center")
                                             or "/wp-content/uploads/" in path):
                links[link] = None
            elif item and (tag.has_attr("download") or attr in ("data-file", "data-url")
                           or "download" in link.lower() or FILE_SUFFIX.search(tag.get_text(strip=True))):
                links[link] = None
    return list(links)


def _filename(url: str, disposition: str) -> str:
    header = Message()
    header["Content-Disposition"] = disposition
    names = header.get_params(header="content-disposition", failobj=[])[1:]
    # Prefer an international filename* over the ASCII fallback filename.
    values = [value for key, value in names if key.lower() == "filename"]
    value = next((v for v in values if isinstance(v, tuple)), values[0] if values else "")
    filename = collapse_rfc2231_value(value) or urlsplit(url).path
    filename = unquote(filename).replace("\\", "/").rsplit("/", 1)[-1]
    filename = re.sub(r"[\x00-\x1f\x7f-\x9f\u2028-\u202e\u2066-\u2069*`~]", " ", filename)
    return filename.strip(" .")[-180:] or "attachment"


class _Redirect(Exception):
    pass


def _check_redirect(response, **kwargs):
    # Requests may consume the redirect body even with allow_redirects=False.
    # Stop it at the headers and validate each destination before connecting.
    if response.is_redirect:
        response.close()
        raise _Redirect(response.headers["Location"])


def _read(response, deadline: float) -> bytes:
    if response.status_code != 200:
        raise requests.HTTPError(f"Attachment returned HTTP {response.status_code}")
    if response.headers.get("Content-Encoding", "identity").lower() != "identity":
        raise ValueError("Unexpected attachment content encoding")
    size = response.headers.get("Content-Length")
    if size is not None and not 0 < int(size) <= MAX_DOWNLOAD_BYTES:
        raise ValueError("Invalid or oversized attachment length")
    body = bytearray()
    while True:
        # read1 returns after one socket read, even on a slowly trickling body.
        chunk = response.raw.read1(min(65536, MAX_DOWNLOAD_BYTES + 1 - len(body)))
        if monotonic() >= deadline:
            raise requests.Timeout("Attachment exceeded time limit")
        if not chunk:
            break
        body.extend(chunk)
        if len(body) > MAX_DOWNLOAD_BYTES:
            raise ValueError("Attachment exceeds size limit")
    if not body or (size is not None and len(body) != int(size)):
        raise ValueError("Empty or truncated attachment")
    if body[:512].lstrip().lower().startswith((b"<html", b"<!doctype html")):
        raise ValueError("Attachment server returned an HTML page")
    return bytes(body)


def download_document(url: str, *, deadline: float | None = None) -> tuple[bytes, str]:
    """Download at most 64 MiB. Redirects share one deadline and send no cookies."""
    limit = monotonic() + DOWNLOAD_SECONDS
    deadline = limit if deadline is None else min(limit, deadline)
    for _ in range(MAX_REDIRECTS + 1):
        url = _check_url(url)
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise requests.Timeout("Attachment exceeded time limit")
        try:
            with requests.get(
                url, stream=True, verify=True, allow_redirects=False,
                headers={"User-Agent": "LegalCrawler/1.0", "Accept-Encoding": "identity"},
                timeout=(min(20, remaining), min(60, remaining)),
                auth=lambda request: request,  # Suppress implicit .netrc credentials.
                hooks={"response": _check_redirect},
            ) as response:
                body = _read(response, deadline)
                return body, _filename(url, response.headers.get("Content-Disposition", ""))
        except _Redirect as redirect:
            url = urljoin(url, redirect.args[0])
        except (TransportError, OSError) as exc:
            if isinstance(exc, requests.RequestException):
                raise
            raise requests.ConnectionError("Attachment transfer failed") from exc
    raise ValueError("Too many attachment redirects")
