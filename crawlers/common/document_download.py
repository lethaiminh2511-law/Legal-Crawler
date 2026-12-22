"""Download public attachments without inheriting crawler credentials or cookies."""
from __future__ import annotations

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
FILE_SUFFIX = re.compile(r"\.(?:docx?|docm|pdf|zip|rar|7z)$", re.I)


def _check_url(url: str) -> str:
    if not isinstance(url, str) or len(url) > 8192 or re.search(r"[\\\x00-\x1f\x7f]", url):
        raise ValueError("Invalid attachment URL")
    parts = urlsplit(url)
    # Checking the complete authority also excludes userinfo and alternate ports.
    if parts.scheme != "https" or parts.netloc.lower() not in DOCUMENT_HOSTS:
        raise ValueError("Untrusted attachment origin")
    return urldefrag(url).url


def attachment_links(name: str, html: str, url: str) -> list[str]:
    """Limit VIB downloads to this draft, excluding related posts and navigation."""
    if name != "vib":
        return []
    origin = _check_url(url)
    soup = BeautifulSoup(html, "html.parser")
    links: dict[str, None] = {}
    for tag in soup.select("a[href], [data-file], [data-url], iframe[src], embed[src]"):
        if tag.find_parent(class_=re.compile(r"related|sidebar|other-draf", re.I)):
            continue
        item = tag.find_parent(class_="file-item") or "file-item" in tag.get("class", ())
        for attr in ("data-file", "data-url", "href", "src"):
            raw = (tag.get(attr) or "").strip()
            if not raw or raw.startswith("#"):
                continue
            try:
                link = urljoin(origin, raw)
                parts = urlsplit(link)
                if parts.netloc.lower() not in {"vibonline.com.vn", "www.vibonline.com.vn"}:
                    continue
                # Historical WordPress uploads sometimes carry a plain HTTP link.
                link = _check_url(parts._replace(scheme="https").geturl() if parts.scheme == "http" else link)
                if link == origin:
                    continue
                path = unquote(parts.path)
                direct = FILE_SUFFIX.search(path)
                if direct and (item or tag.find_parent(class_="draf-content-center") or "/wp-content/uploads/" in path):
                    links[link] = None
                elif item and (tag.has_attr("download") or attr in ("data-file", "data-url")
                               or "download" in link.lower() or FILE_SUFFIX.search(tag.get_text(strip=True))):
                    links[link] = None
            except ValueError:
                continue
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


def download_document(url: str) -> tuple[bytes, str]:
    """Download at most 64 MiB. Redirects share one deadline and send no cookies."""
    deadline = monotonic() + DOWNLOAD_SECONDS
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
