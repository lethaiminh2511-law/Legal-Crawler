import io
import shutil
import subprocess
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch
from zipfile import ZIP_DEFLATED, ZipFile

from crawlers.common import document_text as docs


def archive(*entries):
    stream = io.BytesIO()
    with ZipFile(stream, "w", compression=ZIP_DEFLATED) as z:
        for name, body in entries:
            z.writestr(name, body)
    return stream.getvalue()


def xml(content):
    return ('<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            '<w:body><w:p>' + content + '</w:p></w:body></w:document>')


def word(body, *extra):
    return archive(("word/document.xml", xml(body)), *extra)


def pdf(text):
    content = f"BT /F1 12 Tf 72 730 Td ({text}) Tj ET"
    objects = [
        "<< /Type /Catalog /Pages 2 0 R >>",
        "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents 4 0 R "
        "/Resources << /Font << /F1 5 0 R >> >> >>",
        f"<< /Length {len(content)} >>\nstream\n{content}\nendstream",
        "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"
    ]
    body = "%PDF-1.4\n"
    offsets = ""
    for i, obj in enumerate(objects, 1):
        offsets += f"{len(body):010d} 00000 n \n"
        body += f"{i} 0 obj\n{obj}\nendobj\n"
    start = len(body)
    return (body + "xref\n0 6\n0000000000 65535 f \n" + offsets +
            f"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n{start}\n%%EOF\n").encode()


class DocumentTextTest(unittest.TestCase):
    def test_word_unicode_and_split_runs_in_table(self):
        body = word("<w:tbl><w:tr><w:tc><w:p><w:r><w:t>công ngh</w:t></w:r>"
                    "<w:r><w:t>ệ số</w:t><w:br/><w:t>trọng điểm</w:t></w:r></w:p></w:tc></w:tr></w:tbl>")
        result = docs.scan_document(body, "file.bin")
        self.assertIn("công nghệ số trọng điểm", result["topics"])
        self.assertEqual(result["errors"], [])

    def test_zip_in_zip_and_word_footer(self):
        body = word("<w:t>Thông tư</w:t>", ("word/footer1.xml", xml("<w:t>R&amp;D</w:t>")))
        zipped = archive(("sub/inner.zip", archive(("hồ sơ/nhóm.docx", body))))
        result = docs.scan_document(zipped, "hồ sơ.zip")
        self.assertEqual(result["topics"], ["R&D"])
        self.assertIn("nhóm.docx", result["file"])
        self.assertEqual(result["errors"], [])

    def test_no_hit_on_filenames_hidden_xml_or_legal_only(self):
        body = word("<w:t>Dự thảo nghị định</w:t><w:instrText>hàng hóa</w:instrText>",
                    ("docProps/core.xml", "<x>cạnh tranh</x>"))
        result = docs.scan_document(archive(("dữ liệu cá nhân.docx", body)), "R&D.zip")
        self.assertEqual(result["topics"], [])
        self.assertEqual(result["errors"], [])

    @unittest.skipUnless(shutil.which("pdftotext") and shutil.which("prlimit"), "Poppler required")
    def test_real_pdf_in_subdirectory(self):
        result = docs.scan_document(archive(("folder/a.pdf", pdf("R & D"))), "file.zip")
        self.assertEqual(result["topics"], ["R&D"])
        self.assertEqual(result["errors"], [])

    def test_only_scan_sparse_pages_if_needed(self):
        def run(command, data, **kwargs):
            if command[0] == 'pdftotext':
                return b"Text page. " * 25 + b"\f12\f"
            if command[0] == 'pdftoppm':
                self.assertIn("2", command)
                return b"image"
            self.assertIn('vie+eng', command)
            self.assertEqual(data, b"image")
            return "Công nghiệp bán dẫn".encode()

        with patch.object(docs, '_run', side_effect=run):
            result = docs.scan_document(pdf(""), "scan.pdf")
        self.assertEqual(result["topics"], ["công nghiệp bán dẫn"])

    def test_long_documents_need_complete_phrase_boundaries(self):
        text = word("<w:t>Thông tin giải quyết. Ngân hàng giảm lãi.</w:t>")
        self.assertFalse(docs.scan_document(text, "x.docx")["topics"])
        text = word("<w:t>Về tin giả, hàng giả và R &amp; D.</w:t>")
        self.assertCountEqual(docs.scan_document(text, "x.docx")["topics"], ["tin giả", "hàng giả", "R&D"])

    def test_legacy_doc(self):
        with patch.object(docs, '_run', return_value="Sở hữu trí tuệ".encode()) as run:
            result = docs.scan_document(bytes.fromhex('D0CF11E0A1B11AE1'), "file.doc")
        self.assertEqual(run.call_args.args[0][0], "antiword")
        self.assertIn("sở hữu trí tuệ", result["topics"])

    def test_rar_with_temporary_word_member_and_directory(self):
        accented = "Văn phòng.docx"
        body = archive(("__MACOSX/._a.docx", b"metadata"), ("~$a.docx", b"temporary"),
                       (accented.encode("utf-8").decode("cp437"), word("<w:t>Quyền tác giả</w:t>")))
        with patch.object(docs, '_run', side_effect=[b"folder/payload.tmp\nfolder\n", body]) as run:
            result = docs.scan_document(b"Rar!\x1a\x07\x01\x00", "data.rar")
        self.assertEqual(result["topics"], ["quyền tác giả"])
        self.assertTrue(result["file"].endswith(accented))
        self.assertEqual(result["errors"], [])
        self.assertEqual(run.call_args.args[0], ["bsdtar", "-xOf", "-", "--", "folder/payload.tmp"])

    def test_simulated_small_expansion_budget(self):
        body = archive(("nested.zip", archive(("a.docx", word("<w:t>R&amp;D</w:t>")))))
        with patch.object(docs, 'MAX_EXPANDED', 10):
            result = docs.scan_document(body, "batch.zip")
        self.assertEqual(result["topics"], [])
        self.assertTrue(result["errors"])

    def test_word_found_before_ocr_despite_archive_order(self):
        body = archive(("scan.pdf", pdf("")), ("a.docx", word("<w:t>R&amp;D</w:t>")))
        with patch.object(docs, '_run') as run:
            result = docs.scan_document(body, "batch.zip")
        self.assertEqual(result["topics"], ["R&D"])
        run.assert_not_called()

    def test_bad_member_cannot_hide_other_matches(self):
        result = docs.scan_document(archive(
            ("../escape.docx", b"invalid"),
            ("bad.docx", b"PK\x03\x04"),
            ("ordinary.docx", word("<w:t>Sáng chế</w:t>"))
        ), "file.zip")
        self.assertTrue(result["errors"])
        self.assertEqual(result["topics"], ["sáng chế"])

    def test_nested_archive_bound_and_entity_rejection(self):
        body = word("<w:t>cạnh tranh</w:t>")
        for _ in range(10):
            body = archive(("layer.zip", body))
        malicious = archive(("word/document.xml", '<!DOCTYPE w [<!ENTITY x "R&amp;D">]>' + xml("<w:t>&x;</w:t>")))
        for payload in [body, malicious, b"PK\x03\x04", b"<html>R&D</html>", b""]:
            with self.subTest(length=len(payload)):
                result = docs.scan_document(payload, "file.zip")
                self.assertEqual(result["topics"], [])
                self.assertTrue(result["errors"])

    def test_review_preserves_current_word_text_and_excludes_editorial_content(self):
        data = word("""
            <w:del><w:r><w:t>Nhãn hiệu</w:t></w:r></w:del>
            <w:moveFrom><w:r><w:t>Bản quyền</w:t></w:r></w:moveFrom>
            <w:r><w:rPr><w:strike/></w:rPr><w:t>Cạnh tranh</w:t></w:r>
            <w:r><w:rPr><w:dstrike w:val="1"/></w:rPr><w:t>Bí mật kinh doanh</w:t></w:r>
            <w:r><w:rPr><w:strike w:val="0"/></w:rPr><w:t>Phạm vi điều chỉnh.</w:t></w:r>
            <w:ins><w:r><w:t> Điều kiện đăng ký.</w:t></w:r></w:ins>
            """, ("word/comments.xml", xml("<w:t>Sở hữu trí tuệ</w:t>")))
        self.assertEqual(docs.scan_document(data, "a.docx")["topics"], [])
        result = docs.scan_document(data, "a.docx", review=True)
        self.assertEqual(result["passages"], [("a.docx", "Phạm vi điều chỉnh. Điều kiện đăng ký.")])

    def test_review_reads_ocr_pages_without_topic_and_recognizes_7z(self):
        pages = [b"\f\f", b"page1", b"Page one of the draft", b"page2", b"Page two of the draft"]
        with patch.object(docs, "_run", side_effect=[b"folder/draft.pdf\n", pdf(""), *pages]):
            result = docs.scan_document(b"7z\xbc\xaf\x27\x1c", "a.7z", review=True)
        self.assertEqual(result["errors"], [])
        self.assertEqual([t for _, t in result["passages"]], ["Page one of the draft", "Page two of the draft"])

    @unittest.skipUnless(shutil.which("bsdtar") and shutil.which("prlimit"), "libarchive required")
    def test_real_7z_supports_seeking_to_multiple_word_members(self):
        with tempfile.TemporaryDirectory() as temp:
            for filename in ("phu-luc.docx", "du-thao.docx"):
                Path(temp, filename).write_bytes(word(f"<w:t>Nội dung văn bản {filename}</w:t>"))
            data = subprocess.check_output(
                ["bsdtar", "--format=7zip", "-cf", "-", "phu-luc.docx", "du-thao.docx"], cwd=temp
            )
        result = docs.scan_document(data, "dossier.7z", review=True)
        self.assertEqual(result["errors"], [])
        self.assertEqual([name for name, _ in result["passages"]],
                         ["dossier.7z / du-thao.docx", "dossier.7z / phu-luc.docx"])
