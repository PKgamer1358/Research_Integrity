"""Automated tests for real academic PDF layouts, headings, fallbacks, and OCR detection."""

from __future__ import annotations

import io
from pathlib import Path

import fitz
import pytest

from app.extraction.pdf import extract_text
from app.extraction.references import extract
from app.extraction.sections import locate_references_section


def _build_pdf_pages(tmp_path: Path, name: str, draw_fn) -> Path:
    doc = fitz.open()
    draw_fn(doc)
    out = tmp_path / name
    doc.save(str(out))
    doc.close()
    return out


class TestRealPdfLayouts:
    def test_1_complete_academic_pdf_with_appendix(self, tmp_path):
        def draw(doc):
            p1 = doc.new_page()
            p1.insert_textbox((72, 72, 540, 720), "Deep Learning for Grid Protection\n\nAbstract\nWe evaluate relay protection.\n\n1. Introduction\nModern grids rely on synchrophasors.\n" + ("Body sentence with analysis. " * 15))
            p2 = doc.new_page()
            p2.insert_textbox((72, 72, 540, 720), "6. References\n[1] Jinek M, et al. Programmable dual-RNA-guided DNA endonuclease. Science. 2012. doi:10.1126/science.1225829\n[2] Cong L, et al. Multiplex genome engineering. Science. 2013. doi:10.1126/science.1231143\n[3] Mali P, et al. RNA-guided human genome engineering. Science. 2013. doi:10.1126/science.1232033\n\nAppendix A: Proofs\nSupplementary derivations.")

        pdf_path = _build_pdf_pages(tmp_path, "complete.pdf", draw)
        pt = extract_text(pdf_path)
        res = extract(pt.text)
        assert res.section_strategy == "heading"
        assert res.count == 3
        assert "10.1126/science.1225829" in res.references[0].text
        assert "Appendix" not in res.references[-1].text

    def test_2_two_column_reference_section_preserves_column_order(self, tmp_path):
        def draw(doc):
            p1 = doc.new_page(width=612, height=792)
            # Title spanning full width
            p1.insert_textbox((50, 50, 560, 120), "Two-Column IEEE Manuscript\nAbstract: Summary of results.")
            # Left column (x=50..280)
            p1.insert_textbox((50, 140, 280, 165), "IV. REFERENCES")
            p1.insert_textbox((50, 170, 280, 225), "[1] Alpha A. First left paper. IEEE Trans. 2019. doi:10.1109/1")
            p1.insert_textbox((50, 230, 280, 285), "[2] Beta B. Second left paper. IEEE Trans. 2020. doi:10.1109/2")
            p1.insert_textbox((50, 290, 280, 345), "[3] Gamma C. Third left paper. IEEE Trans. 2021. doi:10.1109/3")
            # Right column (x=320..560) at same Y coordinates
            p1.insert_textbox((320, 140, 560, 195), "[4] Delta D. First right paper. IEEE Trans. 2021. doi:10.1109/4")
            p1.insert_textbox((320, 200, 560, 255), "[5] Epsilon E. Second right paper. IEEE Trans. 2022. doi:10.1109/5")
            p1.insert_textbox((320, 260, 560, 315), "[6] Zeta F. Third right paper. IEEE Trans. 2023. doi:10.1109/6")

        pdf_path = _build_pdf_pages(tmp_path, "twocol.pdf", draw)
        pt = extract_text(pdf_path)
        res = extract(pt.text)
        assert res.count == 6
        assert [r.text.split()[0] for r in res.references] == ["Alpha", "Beta", "Gamma", "Delta", "Epsilon", "Zeta"]

    @pytest.mark.parametrize("heading", [
        "References",
        "REFERENCES",
        "6. References",
        "7 REFERENCES",
        "IV. REFERENCES",
        "6.1 Bibliography",
        "Literature Cited",
        "Works Cited",
        "Reference List",
        "R E F E R E N C E S",
    ])
    def test_3_heading_variants_and_numbering(self, heading):
        doc_text = (
            "Abstract\nThis study investigates grid reliability.\n\n"
            "1. Introduction\n" + ("Long prose sentence about experiments. " * 10) + "\n\n"
            f"{heading}\n"
            "[1] Vaswani A, et al. Attention Is All You Need. NeurIPS. 2017.\n"
            "[2] He K, et al. Deep Residual Learning. CVPR. 2016.\n"
        )
        sec = locate_references_section(doc_text)
        assert sec.found_heading is True
        assert sec.is_unsliced_document is False
        res = extract(doc_text)
        assert res.count == 2

    def test_4_references_spanning_multiple_pages(self, tmp_path):
        def draw(doc):
            p1 = doc.new_page()
            p1.insert_text((72, 72), "Introduction\n" + ("Prose text. " * 20) + "\n\nReferences\n[1] Smith A. Paper One. 2018.\n[2] Jones B. Paper Two. 2019.")
            p2 = doc.new_page()
            p2.insert_text((72, 72), "[3] Lee C. Paper Three. 2020.\n[4] Patel D. Paper Four. 2021. doi:10.1000/p4")

        pdf_path = _build_pdf_pages(tmp_path, "multipage.pdf", draw)
        pt = extract_text(pdf_path)
        res = extract(pt.text)
        assert res.count == 4

    def test_5_pdf_with_no_reference_section_is_rejected_safely(self, tmp_path):
        def draw(doc):
            p1 = doc.new_page()
            p1.insert_text((72, 72), "Abstract\nAn essay with no bibliography.\n\n1. Introduction\n" + ("Pure prose sentence without citations or bibliography. " * 18))

        pdf_path = _build_pdf_pages(tmp_path, "norefs.pdf", draw)
        pt = extract_text(pdf_path)
        sec = locate_references_section(pt.text)
        assert sec.is_unsliced_document is True

    def test_6_scanned_pdf_triggers_ocr_message(self, tmp_path):
        from types import SimpleNamespace
        from app.web.blueprints.public import _UploadProblem, _read_upload
        from werkzeug.datastructures import FileStorage

        def draw(doc):
            doc.new_page()  # blank / image-only page with 0 extractable chars

        pdf_path = _build_pdf_pages(tmp_path, "scanned.pdf", draw)
        raw_bytes = pdf_path.read_bytes()
        fs = FileStorage(stream=io.BytesIO(raw_bytes), filename="scanned.pdf", content_type="application/pdf")
        cfg = SimpleNamespace(max_upload_bytes=10 * 1024 * 1024, upload_quarantine_dir=str(tmp_path / "q"))

        with pytest.raises(_UploadProblem) as exc_info:
            _read_upload(fs, cfg)
        assert "OCR is required" in str(exc_info.value)

    def test_7_conservative_fallback_detects_unheaded_bibliography(self):
        doc_text = (
            "Abstract\nWe present a new method.\n\n"
            "1. Introduction\n" + ("Detailed background discussion without bibliography heading. " * 12) + "\n\n"
            "[1] Jinek M, et al. Programmable dual-RNA-guided DNA endonuclease. Science. 2012. doi:10.1126/science.1225829\n"
            "[2] Cong L, et al. Multiplex genome engineering. Science. 2013. doi:10.1126/science.1231143\n"
            "[3] Mali P, et al. RNA-guided human genome engineering. Science. 2013. doi:10.1126/science.1232033\n"
        )
        sec = locate_references_section(doc_text)
        assert sec.strategy == "fallback_cluster"
        assert sec.is_unsliced_document is False
        res = extract(doc_text)
        assert res.count == 3

    def test_8_pnas_style_unheaded_two_column_references_after_acknowledgments(self, tmp_path):
        def draw(doc):
            p1 = doc.new_page(width=612, height=792)
            p1.insert_textbox((50, 50, 560, 120), "Francisella novicida Cas9\nAbstract: Genome editing.\nResults: High specificity.")
            p1.insert_textbox((50, 130, 280, 260), "Discussion\n" + ("Detailed biological discussion sentence. " * 6))
            p1.insert_textbox((320, 130, 560, 260), "Materials and Methods\n" + ("Experimental methods description sentence. " * 6))

            p2 = doc.new_page(width=612, height=792)
            p2.insert_textbox((50, 50, 280, 130), "ACKNOWLEDGMENTS. Supported by CSIR Grant HCP0008.")
            p2.insert_textbox((50, 140, 280, 350),
                "1. F. Hille et al., The biology of CRISPR-Cas. Cell 172, 1239-1259 (2018).\n"
                "2. P. D. Hsu, F. Zhang, CRISPR-Cas9 for genome engineering. Cell 157, 1262-1278 (2014).\n"
                "3. C. H. Huang, J. A. Doudna, CRISPR-Cas enzymes. Trends Cancer 4, 499-512 (2018)."
            )
            p2.insert_textbox((320, 50, 560, 140),
                "4. G. J. Knott, J. A. Doudna, CRISPR-Cas guides. Science 361, 866-869 (2018)."
            )
            p2.insert_textbox((320, 150, 560, 350),
                "5. L. Cong et al., Multiplex genome engineering. Science 339, 819-823 (2013).\n"
                "6. M. Jinek et al., Dual-RNA-guided DNA endonuclease. Science 337, 816-821 (2012)."
            )

        pdf_path = _build_pdf_pages(tmp_path, "pnas.pdf", draw)
        pt = extract_text(pdf_path)
        res = extract(pt.text)
        assert res.section_strategy == "fallback_cluster"
        assert res.count == 6
