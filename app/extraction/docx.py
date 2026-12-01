"""DOCX text extraction using standard library zipfile and xml.etree.

Zero external dependencies: parses OpenXML word/document.xml directly.
"""

from __future__ import annotations

import io
import logging
import xml.etree.ElementTree as ET
import zipfile

logger = logging.getLogger(__name__)

DOCX_NS = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}


def extract_docx_text(data: bytes) -> str:
    """Extract all text paragraphs from a DOCX file buffer.

    Raises ValueError if the file is not a valid OpenXML document.
    """
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            if "word/document.xml" not in z.namelist():
                raise ValueError("Not a valid DOCX document (missing word/document.xml)")
            xml_data = z.read("word/document.xml")
    except zipfile.BadZipFile as exc:
        raise ValueError(f"Corrupted or invalid DOCX archive: {exc}") from exc

    try:
        tree = ET.fromstring(xml_data)
        paragraphs: list[str] = []
        for p in tree.iterfind(".//w:p", DOCX_NS):
            texts = [node.text for node in p.iterfind(".//w:t", DOCX_NS) if node.text]
            if texts:
                line = "".join(texts).strip()
                if line:
                    paragraphs.append(line)
        return "\n\n".join(paragraphs)
    except Exception as exc:
        raise ValueError(f"Failed to parse document.xml structure: {exc}") from exc
