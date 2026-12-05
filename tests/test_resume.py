"""Tests for resume text extraction."""

import io

from docx import Document

from linkedin_job_checker.resume import extract_resume_text


def _pdf_bytes(text: str) -> bytes:
    """Build a minimal one-page PDF whose text layer contains only ``text``."""
    content = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode("ascii")
    objects = {
        1: b"<< /Type /Catalog /Pages 2 0 R >>",
        2: b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        3: (
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792]"
            b" /Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>"
        ),
        4: b"<< /Length "
        + str(len(content)).encode("ascii")
        + b" >>\nstream\n"
        + content
        + b"\nendstream",
        5: b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    }
    out = bytearray(b"%PDF-1.4\n")
    offsets: dict[int, int] = {}
    for number in sorted(objects):
        offsets[number] = len(out)
        out += f"{number} 0 obj\n".encode("ascii")
        out += objects[number] + b"\nendobj\n"
    xref_pos = len(out)
    out += b"xref\n0 6\n0000000000 65535 f \n"
    for number in sorted(objects):
        out += b"%010d 00000 n \n" % offsets[number]
    out += b"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n"
    out += str(xref_pos).encode("ascii") + b"\n%%EOF\n"
    return bytes(out)


def test_docx_extract():
    buf = io.BytesIO()
    d = Document()
    d.add_paragraph("senior backend go")
    d.save(buf)
    assert "senior backend go" in extract_resume_text("resume.docx", buf.getvalue())


def test_pdf_text_layer_extract():
    assert "senior backend go" in extract_resume_text(
        "resume.pdf", _pdf_bytes("senior backend go")
    )


def test_unsupported_extension_returns_empty_string():
    assert extract_resume_text("resume.txt", b"senior backend go") == ""
    assert extract_resume_text("resume", b"senior backend go") == ""


def test_malformed_supported_file_returns_empty_string():
    assert extract_resume_text("resume.docx", b"not a docx") == ""
    assert extract_resume_text("resume.pdf", b"not a pdf") == ""
