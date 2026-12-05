"""Resume text extraction for LLM context.

``extract_resume_text`` pulls the plain text out of a user-supplied resume
file (``.docx`` via ``python-docx``, text-layer ``.pdf`` via ``pdfplumber``)
so it can be handed to the translation step as extra context.

v1 limitation: scanned/image PDFs (no text layer) yield an empty string;
there is no OCR.
"""

from __future__ import annotations

import io
from pathlib import Path

import pdfplumber
from docx import Document

#: Extensions this module knows how to read; anything else yields ``""``.
_DOCX = ".docx"
_PDF = ".pdf"


def extract_resume_text(filename: str, data: bytes) -> str:
    """Extract plain text from a resume file, best-effort.

    ``.docx``: paragraphs joined with newlines (``python-docx``).
    ``.pdf``: text layer only (``pdfplumber``), pages joined with newlines.
    Any other extension returns ``""``. Never raises for a supported
    extension: a malformed file also returns ``""``.
    """
    extension = Path(filename).suffix.lower()
    if extension == _DOCX:
        try:
            document = Document(io.BytesIO(data))
        except Exception:
            return ""
        return "\n".join(paragraph.text for paragraph in document.paragraphs)
    if extension == _PDF:
        try:
            with pdfplumber.open(io.BytesIO(data)) as pdf:
                return "\n".join(page.extract_text() or "" for page in pdf.pages)
        except Exception:
            return ""
    return ""
