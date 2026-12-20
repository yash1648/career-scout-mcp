"""v0.8.0 document-ingestion security with synthetic PDF/DOCX fixtures."""

from __future__ import annotations

import json
import shutil
import zipfile
from pathlib import Path

import pytest

from career_scout.appintel.resume_ingest import (
    ResumeIngestError,
    ingest_resume,
)

MARKITDOWN = shutil.which("markitdown")


def _minimal_pdf(text: str, *, external_uri: bool = False) -> bytes:
    content = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET"
    annots = " /Annots [6 0 R]" if external_uri else ""
    objects = [
        "<< /Type /Catalog /Pages 2 0 R >>",
        "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        (
            "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            f"/Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >>{annots} >>"
        ),
        f"<< /Length {len(content)} >>\nstream\n{content}\nendstream",
        "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    if external_uri:
        objects.append(
            "<< /Type /Annot /Subtype /Link /Rect [72 700 300 730] "
            "/A << /S /URI /URI (http://127.0.0.1:9/never) >> >>"
        )
    out = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = []
    for index, obj in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{index} 0 obj\n{obj}\nendobj\n".encode()
    xref = len(out)
    size = len(objects) + 1
    out += f"xref\n0 {size}\n0000000000 65535 f \n".encode()
    for offset in offsets:
        out += f"{offset:010d} 00000 n \n".encode()
    out += (
        f"trailer\n<< /Size {size} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n"
    ).encode()
    return bytes(out)


def _minimal_docx(marker: str, *, external_link: bool = False) -> bytes:
    content_types = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        "</Types>"
    )
    rels = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
        "</Relationships>"
    )
    hyperlink = (
        '<w:hyperlink r:id="rId9"><w:r><w:t>external link</w:t></w:r></w:hyperlink>'
        if external_link
        else ""
    )
    document = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f"<w:body><w:p><w:r><w:t>{marker}</w:t></w:r>{hyperlink}</w:p></w:body>"
        "</w:document>"
    )
    doc_rels = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId9" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink" '
        'Target="http://127.0.0.1:9/never" TargetMode="External"/>'
        "</Relationships>"
    )
    import io

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", content_types)
        archive.writestr("_rels/.rels", rels)
        archive.writestr("word/document.xml", document)
        if external_link:
            archive.writestr("word/_rels/document.xml.rels", doc_rels)
    return buffer.getvalue()


@pytest.mark.skipif(MARKITDOWN is None, reason="markitdown not installed")
def test_synthetic_docx_conversion(tmp_path: Path) -> None:
    path = tmp_path / "resume.docx"
    path.write_bytes(_minimal_docx("DOCX-MARKER"))
    result = ingest_resume(path)
    assert "DOCX-MARKER" in result.text


@pytest.mark.skipif(MARKITDOWN is None, reason="markitdown not installed")
def test_synthetic_pdf_conversion(tmp_path: Path) -> None:
    path = tmp_path / "resume.pdf"
    path.write_bytes(_minimal_pdf("PDF-MARKER"))
    result = ingest_resume(path)
    assert "PDF-MARKER" in result.text


@pytest.mark.skipif(MARKITDOWN is None, reason="markitdown not installed")
def test_external_references_are_not_resolved(tmp_path: Path) -> None:
    docx = tmp_path / "resume.docx"
    docx.write_bytes(_minimal_docx("DOCX-EXTERNAL", external_link=True))
    pdf = tmp_path / "resume.pdf"
    pdf.write_bytes(_minimal_pdf("PDF-EXTERNAL", external_uri=True))
    assert "DOCX-EXTERNAL" in ingest_resume(docx).text
    assert "PDF-EXTERNAL" in ingest_resume(pdf).text


def test_malformed_docx_fails_safely(tmp_path: Path) -> None:
    path = tmp_path / "broken.docx"
    path.write_bytes(b"PK\x03\x04not really a zip")
    with pytest.raises(ResumeIngestError) as excinfo:
        ingest_resume(path)
    assert excinfo.value.code == "DOCX_INVALID"


def test_truncated_zip_central_directory_is_handled(tmp_path: Path) -> None:
    good = _minimal_docx("MARKER")
    path = tmp_path / "truncated.docx"
    path.write_bytes(good[: len(good) // 2])
    with pytest.raises(ResumeIngestError) as excinfo:
        ingest_resume(path)
    assert excinfo.value.code == "DOCX_INVALID"


def test_symlink_to_character_device_is_refused(tmp_path: Path) -> None:
    link = tmp_path / "resume.md"
    link.symlink_to("/dev/zero")
    with pytest.raises(ResumeIngestError) as excinfo:
        ingest_resume(link)
    assert excinfo.value.code == "NOT_A_FILE"


def test_directory_and_json_depth_are_refused(tmp_path: Path) -> None:
    with pytest.raises(ResumeIngestError) as excinfo:
        ingest_resume(tmp_path)
    assert excinfo.value.code == "NOT_A_FILE"

    deep: dict = {}
    cursor = deep
    for _ in range(30):
        cursor["nested"] = {}
        cursor = cursor["nested"]
    path = tmp_path / "deep.json"
    path.write_text(json.dumps(deep), encoding="utf-8")
    with pytest.raises(ResumeIngestError) as deep_error:
        ingest_resume(path)
    assert deep_error.value.code == "JSON_TOO_DEEP"
