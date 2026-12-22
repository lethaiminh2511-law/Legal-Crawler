import io
import unittest
from unittest.mock import Mock, patch

import requests

from crawlers.common import document_download as dl

URL = "https://moj.gov.vn/detail/hello%20world.pdf"


def response(body=b"%PDF-1.7", status=200, **headers):
    r = requests.Response()
    r.raw = io.BytesIO(body)
    r.status_code = status
    r.headers.update(headers)
    return r


class DownloadTest(unittest.TestCase):
    def setUp(self):
        self.send = Mock()

        def fake_get(url, **kwargs):
            result = self.send(url, **kwargs)
            kwargs["hooks"]["response"](result)
            return result

        self.enterContext(patch.object(requests, "get", side_effect=fake_get))

    def test_sanitized_international_filename_and_tls(self):
        disposition = "attachment; filename=x.docx; filename*=UTF-8''..%2F..%2FD%E1%BB%B1%20th%E1%BA%A3o.docx"
        self.send.return_value = response(b"PK123", **{"Content-Disposition": disposition})
        self.assertEqual(dl.download_document(URL), (b"PK123", "Dự thảo.docx"))
        params = self.send.call_args.kwargs
        self.assertNotIn("Authorization", params["headers"])
        self.assertNotIn("Cookie", params["headers"])
        self.assertFalse(params["allow_redirects"])
        self.assertTrue(self.send.call_args.kwargs["verify"])
        self.assertTrue(self.send.call_args.kwargs["stream"])

    def test_redirect_to_media_and_preserve_query(self):
        target = "https://portalmedia.moj.gov.vn/api/v1/files/data.zip?token=yes#part"
        self.send.side_effect = [response(status=302, Location=target), response(b"PK.zip")]
        self.assertEqual(dl.download_document(URL), (b"PK.zip", "data.zip"))
        self.assertEqual(self.send.call_args.args[0], target.split("#")[0])

    def test_block_unauthorized_urls_before_transfer(self):
        for url in ("http://moj.gov.vn/a.pdf", "https://moj.gov.vn:444/a",
                    "https://moj.gov.vn.example.org", "https://name@moj.gov.vn/a",
                    "file:///abc", "https://127.0.0.1/", "https://external.org/a"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                dl.download_document(url)
        self.send.assert_not_called()
        self.send.return_value = response(status=301, Location="//example.org/new")
        with self.assertRaises(ValueError):
            dl.download_document(URL)
        self.send.assert_called_once()

    def test_stream_cap_length_and_error_pages(self):
        for r in (response(b"123456789"), response(b"x", **{"Content-Length": "12"}),
                  response(b"short", **{"Content-Length": "8"}), response(b""),
                  response(b"<html>"), response(b"x", **{"Content-Encoding": "gzip"})):
            self.send.return_value = r
            with patch.object(dl, "MAX_DOWNLOAD_BYTES", 8), self.assertRaises(ValueError):
                dl.download_document(URL)
            self.assertTrue(r.raw.closed)
        self.send.return_value = response(b"12345678")
        with patch.object(dl, "MAX_DOWNLOAD_BYTES", 8):
            self.assertEqual(dl.download_document(URL), (b"12345678", "hello world.pdf"))

    def test_deadline_and_http_error(self):
        self.send.return_value = response()
        with patch.object(dl, "monotonic", side_effect=[0, 1, 130]), self.assertRaises(requests.Timeout):
            dl.download_document(URL)
        self.send.return_value = response(status=503)
        with self.assertRaises(requests.HTTPError):
            dl.download_document(URL)

    def test_vib_detail_filters_related_and_external_links(self):
        origin = "https://vibonline.com.vn"
        html = """<div class="draf-content-center"><a href="/uploads/one.docx#view">A</a></div>
        <div class="file-item"><a href="/uploads/one.docx">A</a>
        <a href="http://vibonline.com.vn/wp-content/uploads/ho-so.zip?key=2">B</a>
        <button data-url="/download?id=1">C</button><a href="https://other.com/a.zip">D</a>
        <a href="javascript:void(0)">Click</a></div>
        <div class="related"><a href="/wp-content/uploads/other.zip">E</a></div>"""
        links = dl.attachment_links("vib", html, origin + "/du_thao/draft")
        self.assertEqual(links, [origin + s for s in (
            "/uploads/one.docx", "/wp-content/uploads/ho-so.zip?key=2", "/download?id=1",
        )])
        self.send.assert_not_called()
