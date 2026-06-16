# apps/knowledgebase/services/document_parser.py
#
# Parses an uploaded Document.file (PDF / DOCX / TXT) into plain text.
# Returns: (text, word_count, page_count)
#
# Kept dependency-light: PyPDF2 + python-docx are both already in
# requirements.txt. TXT is read directly. We never raise on a partially
# unreadable file — we return whatever we could extract and let the
# pipeline decide if it's enough to embed.

from __future__ import annotations

import logging
from io import BytesIO
from typing import Tuple

logger = logging.getLogger(__name__)


# Internal soft cap so a malicious/oversized doc can't blow up memory at
# embed time. ~2M chars ≈ 400k tokens — well past anything a real KB needs.
MAX_EXTRACTED_CHARS = 2_000_000


def _count_words(text: str) -> int:
    return len(text.split()) if text else 0


def _normalize(text: str) -> str:
    # Collapse insane whitespace runs but keep paragraph breaks intact —
    # the chunker uses "\n\n" as a paragraph boundary.
    import re
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def parse_pdf(file_obj) -> Tuple[str, int]:
    """Extract text from a PDF. Returns (text, page_count)."""
    from PyPDF2 import PdfReader

    file_obj.seek(0)
    data = file_obj.read()
    reader = PdfReader(BytesIO(data))
    pages = []
    for i, page in enumerate(reader.pages):
        try:
            txt = page.extract_text() or ""
        except Exception as exc:
            logger.warning("PDF page %d extract failed: %s", i, exc)
            txt = ""
        if txt.strip():
            pages.append(txt)
    full = "\n\n".join(pages)
    return _normalize(full)[:MAX_EXTRACTED_CHARS], len(reader.pages)


def parse_docx(file_obj) -> Tuple[str, int]:
    """Extract text from a DOCX. Returns (text, page_count_estimate)."""
    from docx import Document as DocxDocument

    file_obj.seek(0)
    data = file_obj.read()
    doc = DocxDocument(BytesIO(data))

    parts = []

    # Headings + body paragraphs. Headings are surfaced with markdown-ish
    # `##` so the heading-aware chunker can pick them up.
    for para in doc.paragraphs:
        text = (para.text or "").strip()
        if not text:
            continue
        style = (para.style.name if para.style else "") or ""
        if style.lower().startswith("heading"):
            parts.append(f"\n## {text}\n")
        else:
            parts.append(text)

    # Tables — flatten cells row-by-row so they survive embedding.
    for table in doc.tables:
        for row in table.rows:
            cells = [(c.text or "").strip() for c in row.cells]
            line = " | ".join(c for c in cells if c)
            if line:
                parts.append(line)

    full = "\n\n".join(parts)

    # DOCX has no first-class page count. Estimate ~400 words per page so
    # the UI can show something useful. Never below 1 if there's any text.
    word_count = _count_words(full)
    page_estimate = max(1, (word_count // 400) + (1 if word_count % 400 else 0)) if word_count else 0

    return _normalize(full)[:MAX_EXTRACTED_CHARS], page_estimate


def parse_txt(file_obj) -> Tuple[str, int]:
    """Read a TXT/MD file. Returns (text, page_count_estimate)."""
    file_obj.seek(0)
    data = file_obj.read()
    # Try utf-8 first, fall back to latin-1 to never hard-fail.
    if isinstance(data, bytes):
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            text = data.decode("latin-1", errors="replace")
    else:
        text = data

    word_count = _count_words(text)
    page_estimate = max(1, (word_count // 400) + (1 if word_count % 400 else 0)) if word_count else 0
    return _normalize(text)[:MAX_EXTRACTED_CHARS], page_estimate


# ---- Dispatch -----------------------------------------------------------

PARSERS = {
    "pdf":  parse_pdf,
    "docx": parse_docx,
    "txt":  parse_txt,
}


def parse_document(file_field, file_type: str) -> Tuple[str, int, int]:
    """
    Top-level entry point.

    Args:
        file_field: A Django FieldFile (e.g. document.file). Must support
            .open()/.read()/.seek().
        file_type:  One of {"pdf", "docx", "txt"}.

    Returns:
        (text, word_count, page_count)
    """
    parser = PARSERS.get(file_type)
    if not parser:
        raise ValueError(f"Unsupported file_type: {file_type!r}")

    # FieldFile may not be open yet (cold-load from storage). open() is
    # idempotent on the Django side and required for remote storage.
    file_field.open("rb")
    try:
        text, page_count = parser(file_field)
    finally:
        try:
            file_field.close()
        except Exception:
            pass

    word_count = _count_words(text)
    return text, word_count, page_count
