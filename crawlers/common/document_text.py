"""Find the first topic-bearing document in a download, without unpacking paths to disk."""

from __future__ import annotations

from hashlib import sha256
import io
import os
import re
import subprocess
import tempfile
import time
import unicodedata
import zipfile
import zlib
from pathlib import PurePosixPath
from xml.parsers import expat

from .keywords import TOPIC_KEYWORDS, keyword_hits

MIB = 1024 * 1024
MAX_FILE = 64 * MIB
MAX_EXPANDED = 128 * MIB
MAX_MEMBERS = 512
MAX_DEPTH = 4
MAX_SECONDS = 120
OLE = bytes.fromhex("D0CF11E0A1B11AE1")
WORD_PART = re.compile(r"word/(?:document|header\d*|footer\d*|footnotes|endnotes|comments)\.xml$")
SUPPORTED = {".docx", ".docm", ".doc", ".pdf", ".zip", ".rar"}
FAILURES = (OSError, ValueError, RuntimeError, EOFError, zipfile.BadZipFile, zlib.error,
            expat.ExpatError, subprocess.SubprocessError)


def _run(command, data, *, deadline, output_limit=16 * MIB):
    """Bound time, RAM and output. Pass document bytes via stdin, never as shell input."""
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise TimeoutError("document deadline")
    limits = ["prlimit", "--as=1073741824", f"--fsize={output_limit}", "--cpu=25", "--"]
    env = {key: os.environ[key] for key in ("PATH", "TESSDATA_PREFIX", "ANTIWORDHOME") if key in os.environ}
    env.update(LANG="C.UTF-8", OMP_THREAD_LIMIT="1")
    with tempfile.TemporaryFile() as output:
        result = subprocess.run(limits + command, input=data, stdout=output,
                                stderr=subprocess.DEVNULL, timeout=min(30, seconds), env=env)
        if result.returncode or output.tell() >= output_limit:
            raise ValueError(f"{command[0]} failed or exceeded limit ({result.returncode})")
        output.seek(0)
        return output.read()


def _word_text(data):
    # Preserve words split across formatted runs. Paragraphs, tabs and breaks
    # separate words. Ignore XML attributes, relationship targets and field code.
    text = io.StringIO()
    parsing_text = False

    def reject_doctype(*args):
        raise ValueError("Word XML DTD")

    def start(name, attrs):
        nonlocal parsing_text
        tag = name.rsplit("}", 1)[-1]
        parsing_text = tag == "t"
        if tag in ("p", "br", "cr", "tab", "tc"):
            text.write(" ")

    def end(name):
        nonlocal parsing_text
        parsing_text = False

    def content(value):
        if parsing_text:
            text.write(value)

    parser = expat.ParserCreate(namespace_separator="}")
    parser.StartDoctypeDeclHandler = reject_doctype
    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CharacterDataHandler = content
    parser.Parse(data, True)
    return text.getvalue()


def _display(name):
    # A ZIP produced on macOS can contain UTF-8 names without the UTF-8 flag.
    if not name.isascii():
        try:
            name = name.encode("cp437").decode("utf-8")
        except UnicodeError:
            pass
    name = unicodedata.normalize("NFC", name)
    name = re.sub(r"[\x00-\x1f\x7f\u202a-\u202e\u2066-\u2069]", "", name.replace("\\", "/"))
    return PurePosixPath(name).name[-140:] or "document"


def _priority(name):
    # Check inexpensive Word text before committing the OCR budget to scans.
    return {".docx": 0, ".docm": 0, ".doc": 1, ".zip": 2, ".rar": 2, ".pdf": 3}.get(
        PurePosixPath(name).suffix.lower(), 4
    )


class _Scan:
    def __init__(self, progress):
        self.progress = progress
        self.deadline = time.monotonic() + MAX_SECONDS
        self.remaining = MAX_EXPANDED
        self.members = MAX_MEMBERS
        self.errors = []
        self.topics = []
        self.file = ""

    def error(self, name, reason):
        if len(self.errors) < 10:
            self.errors.append(f"{name}: {str(reason)[:160]}")

    def match(self, text, name):
        text = text.replace("\u00ad", "").replace("\u200b", "")
        hits = keyword_hits(text, TOPIC_KEYWORDS, whole_words=True)
        if hits:
            self.topics, self.file = hits, name
            if os.getenv("LEGAL_AI_ENABLED") == "1":
                # Include context near a hit even in long PDFs.
                lower = text.lower()
                pos = min((i for hit in hits if (i := lower.find(hit.lower())) >= 0), default=0)
                start = max(0, pos - 1800)
                self.excerpt = text[start:start+8000]
        return bool(hits)

    def pdf(self, data, name):
        raw = _run(["pdftotext", "-enc", "UTF-8", "-", "-"], data, deadline=self.deadline)
        text = raw.decode("utf-8", "replace")
        if self.match(text, name):
            return
        # A scanned page can have a PDF page number or watermark. Use the
        # original page boundaries rather than testing whether the whole PDF is blank.
        pages = text.removesuffix("\f").split("\f")
        # Resume long scans by content hash even inside archives. Persist only
        # the last consecutive page checked, never the OCR result or file bytes.
        key = sha256(data).hexdigest()
        resume = self.progress.get(key, 0)
        consecutive = True
        for page, contents in enumerate(pages, 1):
            if page <= resume or sum(c.isalpha() for c in contents) >= 60:
                continue
            try:
                image = _run(["pdftoppm", "-gray", "-scale-to", "2400", "-f", str(page),
                              "-l", str(page), "-singlefile", "-"], data, deadline=self.deadline)
                ocr = _run(["tesseract", "stdin", "stdout", "-l", "vie+eng"], image, deadline=self.deadline)
                if self.match(ocr.decode("utf-8", "replace"), name):
                    return
                if consecutive:
                    self.progress[key] = page
            except FAILURES as exc:
                consecutive = False
                self.error(name, f"OCR page {page}: {exc}")
                if time.monotonic() >= self.deadline or isinstance(exc, FileNotFoundError):
                    break

    def reserve(self, size):
        if time.monotonic() >= self.deadline:
            raise TimeoutError("document deadline")
        if self.members <= 0 or size > min(self.remaining, MAX_FILE):
            raise ValueError("archive limit")
        self.members -= 1
        self.remaining -= size

    def zipped(self, data, name, depth):
        # Bound the number of ZipInfo objects before the central directory is parsed.
        if data.count(b"PK\x01\x02") > MAX_MEMBERS:
            raise ValueError("too many ZIP members")
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            is_word = "word/document.xml" in archive.namelist()
            if not is_word and PurePosixPath(name).suffix.lower() in (".docx", ".docm"):
                raise ValueError("missing Word document part")
            if not is_word and depth >= MAX_DEPTH:
                raise ValueError("nested archive limit")
            if len(archive.infolist()) > MAX_MEMBERS:
                raise ValueError("too many ZIP members")
            for entry in sorted(archive.infolist(), key=lambda info: _priority(info.filename)):
                if entry.is_dir() or (is_word and not WORD_PART.fullmatch(entry.filename)):
                    continue
                if PurePosixPath(entry.filename).name.startswith(("._", "~$")):
                    continue  # macOS metadata and Word lock files
                member = name if is_word else f"{name} / {_display(entry.filename)}"
                try:
                    if entry.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                        raise ValueError("unsupported ZIP compression")
                    self.reserve(entry.file_size)
                    payload = archive.read(entry)
                    if is_word:
                        self.match(_word_text(payload), name)
                    else:
                        self.visit(payload, member, depth + 1)
                except FAILURES as exc:
                    self.error(member, exc)
                if self.topics:
                    return

    def rar(self, data, name, depth):
        if depth >= MAX_DEPTH:
            raise ValueError("nested archive limit")
        listing = _run(["bsdtar", "-tf", "-"], data, deadline=self.deadline, output_limit=MIB)
        paths = listing.decode("utf-8").splitlines()
        if len(paths) > MAX_MEMBERS:
            raise ValueError("too many RAR members")
        for path in sorted(paths, key=_priority):
            # Some MOJ RAR archives carry a Word package under a generated .tmp name.
            if PurePosixPath(path).suffix.lower() not in SUPPORTED | {".tmp", ".bin"}:
                continue
            member = f"{name} / {_display(path)}"
            try:
                # Only stream individual files to stdout. No paths are created.
                if any(c in path for c in "*?[]\x00"):
                    raise ValueError("unsafe RAR pattern")
                self.reserve(0)
                if self.remaining <= 0:
                    raise ValueError("archive limit")
                payload = _run(["bsdtar", "-xOf", "-", "--", path], data,
                               deadline=self.deadline, output_limit=min(MAX_FILE, self.remaining))
                self.remaining -= len(payload)
                self.visit(payload, member, depth + 1)
            except FAILURES as exc:
                self.error(member, exc)
            if self.topics:
                return

    def visit(self, data, name, depth=0):
        if len(data) > MAX_FILE:
            raise ValueError("file size limit")
        ext = PurePosixPath(name).suffix.lower()
        if data.startswith((b"PK\x03\x04", b"PK\x05\x06")):
            if ext not in {".xlsx", ".xlsm", ".pptx", ".pptm"}:
                self.zipped(data, name, depth)
        elif data.startswith(OLE):
            if ext not in {".xls", ".ppt"}:
                raw = _run(["antiword", "-m", "UTF-8.txt", "-"], data, deadline=self.deadline)
                if not raw.strip():
                    raise ValueError("no readable legacy Word text")
                self.match(raw.decode("utf-8", "replace"), name)
        elif data.startswith(b"Rar!\x1a\x07"):
            self.rar(data, name, depth)
        elif b"%PDF-" in data[:1024]:
            self.pdf(data, name)
        elif depth == 0 or ext in SUPPORTED:
            raise ValueError("unsupported or invalid document")


def scan_document(data: bytes, filename: str, *, progress: dict | None = None) -> dict:
    """Return matches from body text only, a display name and any partial-read errors."""
    scan = _Scan({} if progress is None else progress)
    name = _display(filename)
    try:
        scan.visit(data, name)
    except FAILURES as exc:
        scan.error(name, exc)
    return {**({"excerpt": scan.excerpt} if hasattr(scan, "excerpt") else {}), "topics": scan.topics, "file": scan.file, "errors": scan.errors}
