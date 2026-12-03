"""Tests for Reference Type Classification Engine and Type-Specific Verification."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import requests

from app.extraction.classifier import ReferenceCategory, classify_reference
from app.extraction.references import RefType, extract
from app.services.non_article_verifier import verify_non_article_reference


class TestProblematicWebsiteReproduction:
    def test_learningrx_and_scilearn_classified_as_website_not_article(self):
        refs = [
            "LearningRx. (2012). [Online]. Available: www.learningrx.com.",
            "Scientific Learning. (2012). [Online]. Available: www.scilearn.com.",
        ]
        for r in refs:
            cls = classify_reference(r)
            assert cls.category == ReferenceCategory.WEBSITE
            assert cls.db_ref_type == "web"
            assert cls.is_retractable is False
            assert len(cls.urls) == 1
            assert cls.urls[0].startswith("https://www.")

        ext = extract("\n".join(refs))
        assert ext.count == 2
        assert all(item.ref_type == RefType.WEB for item in ext.references)
        assert all(item.is_retractable is False for item in ext.references)


class TestAll13CategoriesAndEdgeCases:
    def test_journal_article_with_and_without_doi(self):
        c1 = classify_reference('G. Zhao et al., "Title," IEEE Transactions on Learning Technologies, 2024. doi:10.1109/tlt.2024.3492214')
        assert c1.category == ReferenceCategory.JOURNAL_ARTICLE and c1.is_retractable
        c2 = classify_reference('J. A. Fredricks, "School engagement," Rev. Educ. Res., vol. 74, no. 1, pp. 59-109, 2004.')
        assert c2.category == ReferenceCategory.JOURNAL_ARTICLE and c2.is_retractable

    def test_journal_article_with_available_url_is_not_website(self):
        c = classify_reference(
            'G. Zhao et al., "Robust Learner Assessment," IEEE Transactions on Learning Technologies, '
            'vol. 17, pp. 2227-2241, 2024. [Online]. Available: https://ieeexplore.ieee.org/document/12345'
        )
        assert c.category == ReferenceCategory.JOURNAL_ARTICLE
        assert c.is_retractable is True

    def test_conference_paper(self):
        c = classify_reference('A. Vaswani et al., "Attention Is All You Need," Proceedings of NeurIPS, 2017.')
        assert c.category == ReferenceCategory.CONFERENCE_PAPER and c.is_retractable

    def test_preprint_arxiv(self):
        c = classify_reference("Y. Wang et al., Deep Time Series Models, 2024, arXiv:2407.13278.")
        assert c.category == ReferenceCategory.PREPRINT and c.is_retractable

    def test_book_and_book_chapter(self):
        b = classify_reference("I. Goodfellow, Deep Learning, MIT Press, 2016. ISBN 978-0262035613.")
        assert b.category == ReferenceCategory.BOOK and not b.is_retractable
        ch = classify_reference('A. Smith, "Chapter Title," in: B. Editor (Ed.), Handbook of AI, pp. 10-30, 2020.')
        assert ch.category == ReferenceCategory.BOOK_CHAPTER and not ch.is_retractable

    def test_thesis(self):
        t = classify_reference("J. Doe, Neural Architecture Search, Ph.D. thesis, Stanford University, 2021.")
        assert t.category == ReferenceCategory.THESIS and not t.is_retractable

    def test_standard_ieee_and_iso(self):
        s = classify_reference("IEEE Std 802.11-2020, Wireless LAN Medium Access Control Specifications, 2020.")
        assert s.category == ReferenceCategory.STANDARD and not s.is_retractable

    def test_dataset(self):
        d = classify_reference("A. Gupta et al., DAiSEE: Dataset for Affective States in E-Environments, 2016.")
        assert d.category == ReferenceCategory.DATASET and not d.is_retractable

    def test_software_github(self):
        sw = classify_reference("PyTorch Team, PyTorch, version 2.1.0, https://github.com/pytorch/pytorch, 2024.")
        assert sw.category == ReferenceCategory.SOFTWARE and not sw.is_retractable

    def test_organization_report(self):
        rep = classify_reference("UNESCO, Global Education Monitoring Report, Technical Report, 2023.")
        assert rep.category == ReferenceCategory.ORGANIZATION_REPORT and not rep.is_retractable

    def test_patent(self):
        pat = classify_reference("J. Smith, Method for Signal Processing, U.S. Patent 10,123,456, 2020.")
        assert pat.category == ReferenceCategory.PATENT and not pat.is_retractable

    def test_ambiguous_or_other_reference(self):
        o = classify_reference("Internal memo note without date or link")
        assert o.category == ReferenceCategory.OTHER

    def test_multiple_urls_in_website_reference(self):
        w = classify_reference("Example Org. (2022). [Online]. Available: https://example.org/a and https://example.org/b")
        assert w.category == ReferenceCategory.WEBSITE
        assert len(w.urls) == 2


class TestTypeSpecificWebsiteVerification:
    def test_reachable_website_returns_website_identified(self):
        cls = classify_reference("LearningRx. (2012). [Online]. Available: www.learningrx.com.")
        resp = MagicMock(status_code=200, url="https://www.learningrx.com/", headers={"Last-Modified": "Wed, 01 Jan 2025 00:00:00 GMT"})
        resp.iter_content.return_value = [b"<html><head><title>LearningRx Brain Training</title></head></html>"]
        with patch("app.services.non_article_verifier.requests.get", return_value=resp):
            res = verify_non_article_reference("LearningRx. (2012). [Online]. Available: www.learningrx.com.", cls)
        assert res["identity_status"] == "WEBSITE_IDENTIFIED"
        assert res["title"] == "LearningRx Brain Training"
        assert res["non_applicable_checks"]["Article retraction verification"].startswith("NOT_APPLICABLE")

    def test_unreachable_and_broken_website_never_retracted(self):
        cls = classify_reference("Broken Site. (2020). [Online]. Available: https://nonexistent.invalid/page")
        with patch("app.services.non_article_verifier.requests.get", side_effect=requests.ConnectionError("DNS failed")):
            res = verify_non_article_reference("Broken Site...", cls)
        assert res["identity_status"] == "URL_UNREACHABLE"
        assert res["url_check"]["error"] == "ConnectionError"

        cls_no_url = classify_reference("Some Website [Online] without link")
        res_no_url = verify_non_article_reference("Some Website [Online] without link", cls_no_url)
        assert res_no_url["identity_status"] == "URL_MISSING"

    def test_mixed_submission_extraction(self):
        mixed = "\n".join([
            'G. Zhao et al., "A Diffusion-Based Cognitive Diagnosis Framework," IEEE Trans. Learn. Technol., vol. 17, 2024.',
            "LearningRx. (2012). [Online]. Available: www.learningrx.com.",
            "IEEE Std 802.11-2020, Wireless LAN Specifications, 2020.",
            "A. Gupta et al., DAiSEE Dataset, Zenodo, 2016.",
            "PyTorch, https://github.com/pytorch/pytorch, 2024.",
        ])
        ext = extract(mixed)
        cats = [r.classification.category for r in ext.references]
        assert cats == [
            ReferenceCategory.JOURNAL_ARTICLE,
            ReferenceCategory.WEBSITE,
            ReferenceCategory.STANDARD,
            ReferenceCategory.DATASET,
            ReferenceCategory.SOFTWARE,
        ]


class TestCriticalClassificationPrecedence:
    def test_1_sciencedirect_journal_article_with_url(self):
        ref = (
            "Y. Zou, R. V. Donner, N. Marwan, J. F. Donges, and J. Kurths, "
            "'Complex network approaches to nonlinear time series analysis,' "
            "Phys. Rep., vol. 787, pp. 1–97, 2019. [Online]. Available: "
            "https://www.sciencedirect.com/science/article/pii/S037015731830276X"
        )
        cls = classify_reference(ref)
        assert cls.category == ReferenceCategory.JOURNAL_ARTICLE
        assert cls.is_retractable is True

    def test_2_sciencedirect_url_without_journal_metadata_is_not_journal(self):
        cls = classify_reference("https://www.sciencedirect.com/science/article/pii/S037015731830276X")
        assert cls.category == ReferenceCategory.WEBSITE

    def test_3_ieee_xplore_journal_article_and_4_conference(self):
        j = classify_reference(
            'G. Zhao et al., "Robust Assessment," IEEE Trans. Learn. Technol., vol. 17, pp. 1-10, 2024. '
            'Available: https://ieeexplore.ieee.org/document/101010'
        )
        assert j.category == ReferenceCategory.JOURNAL_ARTICLE
        c = classify_reference(
            'A. Author, "Deep Net," Proceedings of IEEE Conference on CVPR, 2023. '
            'Available: https://ieeexplore.ieee.org/document/202020'
        )
        assert c.category == ReferenceCategory.CONFERENCE_PAPER

    def test_5_springer_journal_article(self):
        s = classify_reference(
            'B. Author, "Graph Models," Machine Learning, vol. 112, pp. 10-25, 2023. '
            'Available: https://link.springer.com/article/10.1007/s10994-023-00001-1'
        )
        assert s.category == ReferenceCategory.JOURNAL_ARTICLE

    def test_6_openreview_scholarly_submission(self):
        ref = (
            "L. Huang, Z. Ma, L. Yu, H. Zhou, and Y. Tian, "
            "'Time-dependent VAE for building latent representations from visual neural activity with complex dynamics,' "
            "2025. [Online]. Available: https://openreview.net/forum?id=N8302FcqzN"
        )
        cls = classify_reference(ref)
        assert cls.category == ReferenceCategory.PREPRINT
        assert cls.is_retractable is True

    def test_8_dataset_with_arxiv_id_and_9_repo_url(self):
        r3 = (
            "A. Gupta, R. Jaiswal, S. Adhikari, and V. Balasubramanian, "
            "'DAiSEE: Dataset for affective states in e-learning environments,' 2016, arXiv:1609.01885."
        )
        cls3 = classify_reference(r3)
        assert cls3.category == ReferenceCategory.DATASET
        assert cls3.is_retractable is False
        res3 = verify_non_article_reference(r3, cls3, allow_network=False)
        assert res3["identity_status"] == "DATASET_IDENTIFIED"
        assert res3["arxiv_id"] == "1609.01885"

        r_repo = classify_reference("J. Doe, Open Dataset, 2022. Available: https://zenodo.org/record/123456")
        assert r_repo.category == ReferenceCategory.DATASET

    def test_11_website_with_doi_like_text_stays_website(self):
        w = classify_reference("Example Portal. (2024). [Online]. Available: https://example.org/ref/10.1234/99999")
        assert w.category == ReferenceCategory.WEBSITE

    def test_12_journal_article_with_multiple_urls_stays_journal(self):
        j = classify_reference(
            'A. Author, "Paper Title," Journal of AI, vol. 5, pp. 1-12, 2024. '
            'Available: https://example.org/pdf and https://example.org/supp'
        )
        assert j.category == ReferenceCategory.JOURNAL_ARTICLE

