"""Assembles a report for rendering.

docs/04 §3 rule 5: no business logic in templates. Everything a template needs
is computed here and passed in — source rows, depth-bar widths, freshness state,
the copy for each card type.

Holds no SQL; it orchestrates report_repo.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from app.integrity.scoring import (
    CHAIN_RISK,
    CLEAN,
    CONCERN,
    NOT_APPLICABLE,
    RETRACTED,
    UNVERIFIABLE,
    VENUE_FLAG,
)
from app.integrity.waterfall import (
    MIRROR_FRESH_DAYS,
    MIRROR_STALE_DAYS,
    mirror_age_days,
)
from app.matching.doi import first_doi
from app.web.verdicts import presentation

logger = logging.getLogger(__name__)

SOURCE_LABELS = {
    "retraction_watch": "Retraction Watch",
    "openalex": "OpenAlex",
    "crossref": "Crossref",
    "europe_pmc": "Europe PMC",
    "pubmed": "PubMed",
    "semantic_scholar": "Semantic Scholar",
    "openaire": "OpenAIRE",
}

# Which reference types are not retractable in the way journal articles are.
NON_ARTICLE_TYPES = frozenset({"book", "chapter", "standard", "web", "dataset"})


@dataclass(frozen=True)
class SourceRow:
    """One source's answer, for the per-source row docs/08 §6.3 calls
    "your credibility"."""

    label: str
    state: str          # display text
    css_class: str      # drives the colour: positive / negative / unknown / error
    url: str | None = None

    @property
    def is_disagreement_signal(self) -> bool:
        return self.css_class == "positive"


@dataclass(frozen=True)
class DepthBar:
    depth: int
    retracted: int
    total: int

    @property
    def percent(self) -> float:
        return (100.0 * self.retracted / self.total) if self.total else 0.0

    @property
    def has_data(self) -> bool:
        return self.total > 0


@dataclass(frozen=True)
class JournalIndexingView:
    """Journal-level indexing status displayed separately from paper retraction."""

    journal_name: str | None = None
    issn: str | None = None
    print_issn: str | None = None
    electronic_issn: str | None = None
    journal_url: str | None = None
    ugc_care_status: str = "DATA_UNAVAILABLE"
    ugc_care_coverage_period: str | None = None
    ugc_care_pub_comparison: str | None = None
    ugc_care_source_date: str | None = None
    ugc_care_verified_at: str | None = None
    ugc_care_source_name: str | None = None
    ugc_care_source_doc: str | None = None
    ugc_care_note: str | None = None
    doaj_status: str = "UNKNOWN"
    doaj_source_url: str | None = None
    doaj_verified_at: str | None = None
    doaj_source_name: str | None = None
    suggestive_parameters: list[dict[str, str]] = field(default_factory=list)


@dataclass
class ReportItemView:
    """One reference card, fully resolved for rendering."""

    seq: int
    verdict: str
    headline: str
    label: str
    icon: str
    css_key: str

    raw_reference: str
    # The matched paper, or None when nothing was matched. Needed by the chain
    # visualisation, which has to walk citations from it; the report page
    # itself never shows an internal id.
    paper_id: int | None = None
    title: str | None = None
    authors: list[str] = field(default_factory=list)
    doi: str | None = None
    pub_year: int | None = None
    venue_name: str | None = None
    venue_publisher: str | None = None
    reference_type: str = "unknown"
    reference_category: str = "JOURNAL_ARTICLE"
    classification_confidence: float | None = None
    retraction_applicability: str = "APPLICABLE"
    retraction_status_label: str = "NO_RETRACTION_FOUND"
    non_article_verification: dict | None = None

    match_confidence: float | None = None
    match_method: str = "none"
    risk_score: float = 0.0

    sources: list[SourceRow] = field(default_factory=list)
    candidate_sources: list[SourceRow] = field(default_factory=list)
    has_unconfirmed_retraction_candidate: bool = False
    is_identity_confirmed: bool = True
    identity_status: str = "IDENTITY_CONFIRMED"
    successful_sources: list[str] = field(default_factory=list)
    failed_sources: list[str] = field(default_factory=list)
    submitted_doi: str | None = None
    submitted_arxiv: str | None = None
    submitted_pmid: str | None = None
    submitted_pmcid: str | None = None
    has_any_identifier: bool = False
    is_preprint_to_journal: bool = False
    candidate_doi: str | None = None
    submitted_year: int | None = None
    title_similarity_pct: int | None = None
    year_match: bool | None = None
    is_doi_mismatch: bool = False
    disagreement: bool = False
    degraded: bool = False
    notes: list[str] = field(default_factory=list)

    notices: list[dict] = field(default_factory=list)
    listings: list[dict] = field(default_factory=list)
    journal_indexing: JournalIndexingView | None = None

    depth_bars: list[DepthBar] = field(default_factory=list)
    chain_retracted_total: int = 0
    chain_nodes_total: int = 0
    refs_data_available: bool = False
    candidate_refs_data_available: bool = False
    candidate_chain_nodes_total: int = 0

    attempted: list[str] = field(default_factory=list)
    diagnostic_reason: str | None = None
    checked_at: str | None = None
    sources_consulted_count: int = 0

    @property
    def has_chain_data(self) -> bool:
        return self.chain_nodes_total > 0

    @property
    def match_method_label(self) -> str:
        return {
            "doi_exact": "matched by DOI (exact)",
            "crossref_biblio": "matched by Crossref bibliographic search",
            "s2_title": "matched by Semantic Scholar title search",
            "fuzzy_title": "matched by local title similarity",
            "none": "not matched",
        }.get(self.match_method, self.match_method)

    @property
    def confidence_percent(self) -> int | None:
        if self.match_confidence is None:
            return None
        return round(float(self.match_confidence) * 100)

    @property
    def diagnostic_explanation(self) -> str:
        """Human-readable verification diagnostic across all verdict types."""
        if self.diagnostic_reason:
            return self.diagnostic_reason
        if self.verdict in (RETRACTED, CONCERN):
            parts = []
            for n in self.notices[:2]:
                nature = n.get("nature") or self.headline
                rdate = (
                    f"{n['retraction_date']:%Y-%m-%d}"
                    if n.get("retraction_date") else "date unrecorded"
                )
                reason = n.get("reasons")
                line = f"{nature} ({rdate})"
                if reason:
                    line += f": {reason}"
                parts.append(line)
            if parts:
                return "; ".join(parts)
            return f"Flagged as {self.headline} by verification sources."
        if self.verdict == CHAIN_RISK:
            return (
                f"Not directly retracted, but {self.chain_retracted_total} retracted "
                f"work(s) found across {self.chain_nodes_total:,} nodes in citation chain."
            )
        if self.verdict == VENUE_FLAG:
            venue_label = self.venue_name or "Publication venue"
            return f"Not retracted; {venue_label} is not listed in checked external venue directories."
        if self.verdict == NOT_APPLICABLE:
            return f"Recorded as non-retractable type ({self.reference_type}); retraction scoring not applied."
        if self.verdict == CLEAN:
            conf_str = f"{self.confidence_percent}% confidence" if self.confidence_percent is not None else "matched"
            base = f"Matched ({conf_str}); no retraction notices or expressions of concern found."
            if not self.refs_data_available and self.chain_nodes_total == 0:
                return base + " Citation relationship metadata unavailable."
            return base
        return " | ".join(self.notes) if self.notes else "Status verified."


@dataclass(frozen=True)
class ReconciliationView:
    """Reference-count reconciliation across extraction, deduplication, DB, and report."""

    total_detected: int
    successfully_parsed: int
    rejected_count: int
    duplicates_removed: int
    persisted_unique: int
    submitted_for_verification: int
    verified_count: int
    unresolved_count: int
    retraction_findings_count: int
    not_applicable_count: int
    merged_doi_lines: int = 0
    split_strategy: str = "unknown"
    rejected_entries: list[dict] = field(default_factory=list)
    duplicate_entries: list[dict] = field(default_factory=list)

    @property
    def extraction_invariant_ok(self) -> bool:
        return self.total_detected == (self.successfully_parsed + self.rejected_count)

    @property
    def persistence_invariant_ok(self) -> bool:
        return self.successfully_parsed == (self.persisted_unique + self.duplicates_removed)


@dataclass
class ReportView:
    report_id: int
    public_id: str
    score: int
    band: str
    band_css: str
    created_at: datetime | None
    max_depth_used: int
    nodes_visited: int
    method_version: str
    is_partial: bool
    needs_recompute: bool

    reference_count: int = 0
    counts: dict[str, int] = field(default_factory=dict)
    items: list[ReportItemView] = field(default_factory=list)

    data_asof: datetime | None = None
    data_age_days: int | None = None
    distinct_papers: int | None = None
    submitted_at: datetime | None = None
    source_kind: str | None = None
    document_title: str | None = None
    reconciliation: ReconciliationView | None = None

    @property
    def papers_examined(self) -> int:
        """Total distinct papers evaluated: direct distinct references plus citation chain nodes visited without double counting."""
        if self.distinct_papers is not None and self.distinct_papers > 0:
            return self.distinct_papers
        direct_papers = len({i.paper_id for i in self.items if i.paper_id is not None})
        if direct_papers == 0:
            direct_papers = len(self.items) or self.reference_count
        return direct_papers + self.nodes_visited

    @property
    def data_freshness_state(self) -> str:
        """docs/06 §6 bands: fresh under 2 days, note it to 7, banner beyond."""
        age = self.data_age_days
        if age is None:
            return "unknown"
        if age < MIRROR_FRESH_DAYS:
            return "fresh"
        if age <= MIRROR_STALE_DAYS:
            return "aging"
        return "stale"

    @property
    def problem_count(self) -> int:
        """Everything that is not CLEAN or NOT_APPLICABLE.

        UNVERIFIABLE counts as something to look at — it needs a manual check —
        even though it is not a finding about the work itself.
        """
        return sum(
            self.counts.get(v, 0)
            for v in (RETRACTED, CONCERN, VENUE_FLAG, CHAIN_RISK, UNVERIFIABLE)
        )

    @property
    def all_clear(self) -> bool:
        return self.problem_count == 0 and self.reference_count > 0

    @property
    def coverage_gap_count(self) -> int:
        """Confirmed items where we hold no citation data."""
        return sum(1 for i in self.items
                   if i.verdict != UNVERIFIABLE
                   and i.is_identity_confirmed
                   and not i.refs_data_available
                   and i.chain_nodes_total == 0
                   and i.doi is not None)

    @property
    def references_checked_count(self) -> int:
        """Total submitted references directly checked for retraction status."""
        return len(self.items) or self.reference_count

    @property
    def references_identified_count(self) -> int:
        """Submitted references whose publication identity was confirmed (>= 82% threshold)."""
        return sum(
            1 for i in self.items
            if i.verdict != UNVERIFIABLE and i.is_identity_confirmed
        )

    @property
    def references_with_citation_data_count(self) -> int:
        """Confirmed references where citation relationship metadata lookup succeeded."""
        return sum(
            1 for i in self.items
            if i.verdict != UNVERIFIABLE
            and i.is_identity_confirmed
            and (i.refs_data_available or i.chain_nodes_total > 0)
        )

    @property
    def references_with_confirmed_citations_count(self) -> int:
        """Confirmed references with at least one retrieved citation relationship edge."""
        return sum(
            1 for i in self.items
            if i.verdict != UNVERIFIABLE
            and i.is_identity_confirmed
            and i.chain_nodes_total > 0
        )

    @property
    def references_chains_examined_count(self) -> int:
        """Confirmed references whose citation-chain analysis completed."""
        return sum(
            1 for i in self.items
            if i.verdict != UNVERIFIABLE
            and i.is_identity_confirmed
            and (i.has_chain_data or (i.refs_data_available and i.paper_id is not None))
        )

    @property
    def unconfirmed_candidate_metadata_count(self) -> int:
        """Unverified references where tentative candidate metadata was fetched (excluded from confirmed counts)."""
        return sum(
            1 for i in self.items
            if (i.verdict == UNVERIFIABLE or not i.is_identity_confirmed)
            and (
                i.candidate_refs_data_available
                or i.candidate_chain_nodes_total > 0
                or i.refs_data_available
                or i.chain_nodes_total > 0
            )
        )

    @property
    def missing_citation_explanation(self) -> str:
        """Clear, unambiguous explanation distinguishing retraction check from citation data availability."""
        gap = self.coverage_gap_count
        total = self.reference_count or len(self.items)
        if gap == total and total > 0:
            return (
                f"All {total} references were checked for retraction status. "
                "However, citation relationship data was unavailable for these papers, "
                "so their own reference lists could not be examined."
            )
        elif gap > 0:
            return (
                f"All {total} references were checked for retraction status. "
                f"However, citation relationship data was unavailable for {gap} of {total} references, "
                "so their own reference lists could not be examined."
            )
        return ""


def _parse_details(raw: Any) -> dict:
    """details_json may arrive as a dict or a JSON string depending on driver."""
    if raw is None:
        return {}
    if isinstance(raw, dict):
        return raw
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        logger.warning("unparseable details_json on a report item")
        return {}


def _source_url(key: str, answer: dict, effective_doi: str | None) -> str | None:
    """Generate canonical external link for a source record."""
    detail = answer if isinstance(answer, dict) else {}
    if key == "europe_pmc":
        pmid = detail.get("pmid")
        if pmid:
            return f"https://europepmc.org/article/MED/{pmid}"
        if effective_doi:
            return f"https://europepmc.org/search?query=DOI:%22{effective_doi}%22"
    elif key == "pubmed":
        pmid = detail.get("pmid")
        if pmid:
            return f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/"
        if effective_doi:
            return f"https://pubmed.ncbi.nlm.nih.gov/?term={effective_doi}"
    elif key == "openalex":
        openalex_id = detail.get("openalex_id")
        if openalex_id:
            return f"https://openalex.org/{openalex_id}"
        if effective_doi:
            return f"https://openalex.org/{effective_doi}"
    elif key == "crossref":
        if effective_doi:
            return f"https://doi.org/{effective_doi}"
    elif key == "semantic_scholar":
        paper_id = detail.get("paper_id")
        if paper_id:
            return f"https://www.semanticscholar.org/paper/{paper_id}"
        if effective_doi:
            return f"https://www.semanticscholar.org/paper/DOI:{effective_doi}"
    elif key == "openaire":
        if effective_doi:
            return f"https://explore.openaire.eu/search/publication?pid={effective_doi}"
    elif key == "retraction_watch":
        if effective_doi:
            return f"https://doi.org/{effective_doi}"
    return None


def _partition_source_rows(
    details: dict,
    effective_doi: str | None = None,
    *,
    identity_confirmed: bool = True,
) -> tuple[list[SourceRow], list[SourceRow], bool]:
    """Separate confirmed/neutral source responses from unconfirmed candidate results.

    When `identity_confirmed` is False (e.g., match confidence < 82% or DOI/title
    mismatch), source records for the tentative candidate must NOT be shown as
    confirmed RETRACTED/CLEAN evidence for the submitted reference.
    """
    confirmed_rows: list[SourceRow] = []
    candidate_rows: list[SourceRow] = []
    has_unconfirmed_retraction = False

    for key, answer in (details.get("sources") or {}).items():
        if not isinstance(answer, dict):
            continue
        label = SOURCE_LABELS.get(key, key)
        error = answer.get("error") or ""
        url = _source_url(key, answer, effective_doi)

        if "not consulted" in error:
            confirmed_rows.append(SourceRow(label, "not consulted", "unknown", url=url))
        elif error:
            confirmed_rows.append(SourceRow(label, "unavailable", "error", url=url))
        elif answer.get("found") is False:
            confirmed_rows.append(SourceRow(label, "no record of this paper", "unknown", url=url))
        elif answer.get("retracted") is True:
            if identity_confirmed:
                confirmed_rows.append(SourceRow(label, "retracted", "positive", url=url))
            else:
                has_unconfirmed_retraction = True
                candidate_rows.append(SourceRow(label, "candidate: retracted (unconfirmed)", "unknown", url=url))
        elif answer.get("concern") is True:
            if identity_confirmed:
                confirmed_rows.append(SourceRow(label, "expression of concern", "positive", url=url))
            else:
                has_unconfirmed_retraction = True
                candidate_rows.append(SourceRow(label, "candidate: concern (unconfirmed)", "unknown", url=url))
        elif answer.get("reinstated") is True:
            if identity_confirmed:
                confirmed_rows.append(SourceRow(label, "reinstated", "positive", url=url))
            else:
                candidate_rows.append(SourceRow(label, "candidate: reinstated (unconfirmed)", "unknown", url=url))
        elif answer.get("retracted") is False:
            if identity_confirmed:
                confirmed_rows.append(SourceRow(label, "no notice recorded", "negative", url=url))
            else:
                candidate_rows.append(SourceRow(label, "candidate: no notice (unconfirmed)", "unknown", url=url))
        elif answer.get("found") is True:
            if identity_confirmed:
                confirmed_rows.append(SourceRow(label, "indexed (no retraction flag)", "unknown", url=url))
            else:
                candidate_rows.append(SourceRow(label, "candidate: indexed (unconfirmed)", "unknown", url=url))
        else:
            confirmed_rows.append(SourceRow(label, "no answer", "unknown", url=url))

    return confirmed_rows, candidate_rows, has_unconfirmed_retraction


def _source_rows(details: dict, effective_doi: str | None = None) -> list[SourceRow]:
    """Backwards-compatible wrapper returning confirmed/neutral source rows."""
    rows, _, _ = _partition_source_rows(details, effective_doi, identity_confirmed=True)
    return rows


def _attempted(details: dict, item: dict) -> list[str]:
    """What we tried, for the UNVERIFIABLE card.

    docs/08 §6.4 makes this non-negotiable: without the list of what was
    attempted, the user cannot tell whether to trust the gap.
    """
    tried = ["DOI extraction from the reference text"]
    sources = details.get("sources") or {}
    if "crossref" in sources:
        tried.append("Crossref bibliographic search")
    if "openalex" in sources:
        tried.append("OpenAlex lookup")
    if not item.get("doi") and not first_doi(item.get("raw_reference")):
        tried.append("local title matching")
    return tried


def _diagnostic_reason(
    item: dict,
    details: dict,
    effective_doi: str | None,
    *,
    is_doi_mismatch: bool = False,
    has_unconfirmed_retraction: bool = False,
    title_sim_pct: int | None = None,
) -> str | None:
    """Explain why a reference could not be verified."""
    if item.get("verdict") != "UNVERIFIABLE":
        return None

    sources = details.get("sources") or {}
    notes = details.get("notes") or []

    if is_doi_mismatch:
        sim_note = f" (title similarity {title_sim_pct}%)" if title_sim_pct is not None else ""
        return (
            f"DOI/title mismatch{sim_note}: the submitted DOI resolved to a different "
            "candidate publication. Candidate status has not been attributed to your reference."
        )

    # 1. Check matching confidence first: if matched below threshold, that is the direct cause
    conf = item.get("match_confidence")
    if conf is not None and conf < 0.820:
        pct = round(float(conf) * 100)
        if has_unconfirmed_retraction:
            return (
                f"Candidate paper matched at only {pct}% confidence (below required 82% threshold). "
                "Candidate retraction records were found, but identity is unconfirmed and not attributed."
            )
        return (
            f"Candidate paper found but match confidence is only {pct}% "
            "(below required 82% threshold). Verification withheld to prevent false accusation."
        )

    # 2. Check for authentication errors (critical admin configuration issue)
    for src_name, src_data in sources.items():
        if not isinstance(src_data, dict):
            continue
        err = src_data.get("error") or ""
        if "401" in err or "403" in err or "auth" in err.lower():
            return f"{src_name.title()} authentication failed. Check API key configuration."

    # 3. Check if a DOI was present but not found in any database
    if effective_doi:
        not_found = [
            src for src, data in sources.items()
            if isinstance(data, dict) and data.get("found") is False
        ]
        if not_found:
            return (
                f"DOI '{effective_doi}' could not be found in {', '.join(not_found).title()} "
                "or local Retraction Watch mirror. The identifier may be unindexed or invalid."
            )

    # 4. Check for rate limit or network timeouts
    for src_name, src_data in sources.items():
        if not isinstance(src_data, dict):
            continue
        err = src_data.get("error") or ""
        if "429" in err or "rate" in err.lower():
            return f"{src_name.title()} rate limit exceeded (HTTP 429). The request was throttled."
        if "timeout" in err.lower() or "timed out" in err.lower():
            return f"{src_name.title()} request timed out. External service was slow or unreachable."
        if "connection" in err.lower() or "dns" in err.lower() or "503" in err or "502" in err:
            return f"{src_name.title()} service unavailable or network connection failed."

    # 5. No DOI in reference and unmatched
    if not effective_doi:
        return (
            "No standard DOI was identified in the reference text, and bibliographic search "
            "could not find a matching publication record with sufficient confidence (>= 82%)."
        )
        if not_found:
            return (
                f"DOI '{effective_doi}' could not be found in {', '.join(not_found).title()} "
                "or local Retraction Watch database."
            )
        return (
            f"DOI '{effective_doi}' could not be resolved in external bibliographic registries. "
            "It may be invalid, unpublished, or not yet indexed."
        )

    # No DOI and no confident candidate
    if not effective_doi:
        return (
            "No valid DOI was detected in reference text, and bibliographic search "
            "found no confident metadata match."
        )

    if notes:
        return " · ".join(notes)

    return "Insufficient bibliographic evidence to confirm integrity status."


def _build_journal_indexing(
    venue_name: str | None,
    listings_rows: list[dict],
    venue_meta: dict | None,
    *,
    identity_confirmed: bool,
    pub_year: int | None = None,
    paper_doi: str | None = None,
    source_labels: list[str] | None = None,
    snapshot_loaded: bool = False,
) -> JournalIndexingView | None:
    if not identity_confirmed:
        return None
    jname = (venue_meta or {}).get("venue_name") or venue_name
    if not jname and not listings_rows:
        return None

    from app.services.venue_service import (
        assess_ugc_suggestive_parameters,
        evaluate_historical_ugc_care,
    )

    meta = venue_meta or {}
    p_issn = meta.get("print_issn")
    e_issn = meta.get("electronic_issn")
    issn_l = meta.get("issn_l")
    issn = issn_l or p_issn or e_issn
    by_list = {row.get("list_name"): row for row in listings_rows if row.get("list_name")}

    ugc = by_list.get("UGC_CARE")
    doaj = by_list.get("DOAJ")

    def _fmt_date(val) -> str | None:
        if val is None:
            return None
        if hasattr(val, "strftime"):
            return val.strftime("%Y-%m-%d")
        return str(val)[:10]

    ugc_eval = evaluate_historical_ugc_care(
        ugc,
        pub_year=pub_year,
        identity_confirmed=identity_confirmed,
        snapshot_loaded=snapshot_loaded or bool(ugc),
    )
    doaj_status = doaj["status"] if doaj else "UNKNOWN"
    j_url = (ugc or {}).get("journal_url") or (doaj or {}).get("source_url")

    params = assess_ugc_suggestive_parameters(
        journal_name=jname,
        print_issn=p_issn,
        electronic_issn=e_issn,
        issn_l=issn_l,
        publisher=meta.get("publisher"),
        journal_url=j_url,
        paper_doi=paper_doi,
        doaj_status=doaj_status,
        historical_ugc_status=ugc_eval["status"] or "DATA_UNAVAILABLE",
        source_labels=source_labels or [],
    )

    return JournalIndexingView(
        journal_name=jname,
        issn=issn,
        print_issn=p_issn,
        electronic_issn=e_issn,
        journal_url=j_url,
        ugc_care_status=ugc_eval["status"] or "DATA_UNAVAILABLE",
        ugc_care_coverage_period=ugc_eval["coverage_period"],
        ugc_care_pub_comparison=ugc_eval["pub_date_comparison"],
        ugc_care_source_date=_fmt_date((ugc or {}).get("source_pub_date")) or ("2025-07-16" if ugc else None),
        ugc_care_verified_at=_fmt_date((ugc or {}).get("verified_at") or (ugc or {}).get("checked_date")),
        ugc_care_source_name=(ugc or {}).get("source_name"),
        ugc_care_source_doc=(ugc or {}).get("source_url") or ("https://www.ugc.gov.in/e-book/Final_list_of_UGC-CARE_journals.pdf" if ugc else None),
        ugc_care_note=ugc_eval["note"],
        doaj_status=doaj_status,
        doaj_source_url=(doaj or {}).get("source_url"),
        doaj_verified_at=_fmt_date((doaj or {}).get("verified_at") or (doaj or {}).get("checked_date")),
        doaj_source_name=(doaj or {}).get("source_name") or ("DOAJ API v2" if doaj else None),
        suggestive_parameters=params,
    )


def _build_item(item: dict, notices: dict, listings: dict,
                authors: dict | None = None,
                venue_meta: dict | None = None,
                snapshot_loaded: bool = False) -> ReportItemView:
    from app.integrity.scoring import MATCH_CONFIDENCE_THRESHOLD, classify_identity_status
    from app.matching.doi import extract_identifiers, normalise_doi
    from app.matching.matcher import extract_year, title_similarity

    details = _parse_details(item.get("details_json"))
    verdict = item["verdict"]
    look = presentation(verdict)
    paper_id = item.get("paper_id")
    raw_ref = item.get("raw_reference") or ""
    matched_doi = normalise_doi(item.get("doi")) if item.get("doi") else None
    identifiers = extract_identifiers(raw_ref)
    submitted_doi = identifiers["doi"]
    submitted_arxiv = identifiers["arxiv"]
    submitted_pmid = identifiers["pmid"]
    submitted_pmcid = identifiers["pmcid"]
    has_any_identifier = bool(
        submitted_doi or submitted_arxiv or submitted_pmid or submitted_pmcid
    )
    is_preprint_to_journal = bool(
        submitted_arxiv
        and matched_doi
        and not matched_doi.startswith("10.48550/arxiv.")
    )
    effective_doi = matched_doi or submitted_doi

    conf = item.get("match_confidence")
    identity_confirmed = (
        verdict != UNVERIFIABLE
        and paper_id is not None
        and (conf is None or float(conf) >= MATCH_CONFIDENCE_THRESHOLD)
    )

    cand_title = item.get("title")
    title_sim_pct = (
        round(title_similarity(raw_ref, cand_title) * 100)
        if (cand_title and raw_ref)
        else None
    )
    sub_year = extract_year(raw_ref)
    cand_year = item.get("pub_year")
    year_match = (sub_year == cand_year) if (sub_year is not None and cand_year is not None) else None

    is_doi_mismatch = bool(
        (submitted_doi and matched_doi and submitted_doi != matched_doi)
        or (
            submitted_doi
            and matched_doi
            and submitted_doi == matched_doi
            and not identity_confirmed
            and title_sim_pct is not None
            and title_sim_pct < 45
        )
    )

    confirmed_rows, candidate_rows, has_unconfirmed_retraction = _partition_source_rows(
        details,
        effective_doi,
        identity_confirmed=identity_confirmed,
    )

    all_source_rows = confirmed_rows + candidate_rows
    failed_sources = [
        s.label for s in all_source_rows
        if s.css_class == "error" or s.state in ("unavailable", "not consulted")
    ]
    failed_set = set(failed_sources)
    successful_sources = [s.label for s in all_source_rows if s.label not in failed_set]
    identity_status = classify_identity_status(
        paper_id=paper_id,
        match_confidence=conf,
        identity_confirmed=identity_confirmed,
        degraded=bool(details.get("degraded")),
        is_conflict=is_doi_mismatch,
    )

    raw_bars = [
        DepthBar(1, item.get("chain_retracted_d1") or 0, item.get("chain_total_d1") or 0),
        DepthBar(2, item.get("chain_retracted_d2") or 0, item.get("chain_total_d2") or 0),
        DepthBar(3, item.get("chain_retracted_d3") or 0, item.get("chain_total_d3") or 0),
    ]
    raw_chain_nodes = sum(b.total for b in raw_bars)
    raw_refs_avail = bool(item.get("refs_data_available"))
    bars = raw_bars if identity_confirmed else []

    ref_cat = details.get("reference_category") or (
        {
            "article": "JOURNAL_ARTICLE",
            "book": "BOOK",
            "chapter": "BOOK_CHAPTER",
            "thesis": "THESIS",
            "standard": "STANDARD",
            "web": "WEBSITE",
            "dataset": "DATASET",
        }.get(item.get("reference_type") or "", "OTHER")
    )
    if verdict == NOT_APPLICABLE or ref_cat in (
        "DATASET", "BOOK", "BOOK_CHAPTER", "THESIS", "STANDARD",
        "WEBSITE", "ORGANIZATION_REPORT", "SOFTWARE", "PATENT",
    ):
        ret_app = "NOT_APPLICABLE"
    elif ref_cat == "OTHER":
        ret_app = "UNCERTAIN"
    else:
        ret_app = "APPLICABLE"

    if ret_app != "APPLICABLE" or not identity_confirmed:
        ret_status_label = "DATA_UNAVAILABLE" if (details.get("degraded") and paper_id is None) else "NOT_CHECKED"
    elif verdict == RETRACTED:
        ret_status_label = "RETRACTED"
    elif verdict == CONCERN:
        ret_status_label = "EXPRESSION_OF_CONCERN"
    else:
        ret_status_label = "NO_RETRACTION_FOUND"

    return ReportItemView(
        seq=item["item_seq"],
        verdict=verdict,
        headline=look.headline,
        label=look.label,
        icon=look.icon,
        css_key=verdict.lower(),
        raw_reference=raw_ref,
        paper_id=paper_id,
        title=cand_title,
        authors=list((authors or {}).get(paper_id, [])) if paper_id else [],
        doi=effective_doi,
        pub_year=cand_year,
        venue_name=item.get("venue_name"),
        venue_publisher=item.get("venue_publisher"),
        reference_type=item.get("reference_type") or "unknown",
        reference_category=ref_cat,
        classification_confidence=details.get("classification_confidence"),
        retraction_applicability=ret_app,
        retraction_status_label=ret_status_label,
        non_article_verification=details.get("non_article_verification"),
        match_confidence=conf,
        match_method=item.get("match_method") or "none",
        risk_score=float(item.get("risk_score") or 0),
        sources=confirmed_rows,
        candidate_sources=candidate_rows,
        has_unconfirmed_retraction_candidate=has_unconfirmed_retraction,
        is_identity_confirmed=identity_confirmed,
        identity_status=identity_status,
        successful_sources=successful_sources,
        failed_sources=failed_sources,
        submitted_doi=submitted_doi,
        submitted_arxiv=submitted_arxiv,
        submitted_pmid=submitted_pmid,
        submitted_pmcid=submitted_pmcid,
        has_any_identifier=has_any_identifier,
        is_preprint_to_journal=is_preprint_to_journal,
        candidate_doi=matched_doi,
        submitted_year=sub_year,
        title_similarity_pct=title_sim_pct,
        year_match=year_match,
        is_doi_mismatch=is_doi_mismatch,
        disagreement=bool(details.get("disagreement")),
        degraded=bool(details.get("degraded")),
        notes=list(details.get("notes") or []),
        notices=notices.get(paper_id, []) if (paper_id and identity_confirmed) else [],
        listings=listings.get(paper_id, []) if (paper_id and identity_confirmed) else [],
        journal_indexing=_build_journal_indexing(
            item.get("venue_name"),
            listings.get(paper_id, []) if (paper_id and identity_confirmed) else [],
            (venue_meta or {}).get(paper_id) if paper_id else None,
            identity_confirmed=identity_confirmed,
            pub_year=cand_year,
            paper_doi=effective_doi,
            source_labels=[s.label for s in confirmed_rows],
            snapshot_loaded=snapshot_loaded,
        ),
        depth_bars=bars,
        chain_retracted_total=sum(b.retracted for b in bars) if identity_confirmed else 0,
        chain_nodes_total=raw_chain_nodes if identity_confirmed else 0,
        refs_data_available=raw_refs_avail if identity_confirmed else False,
        candidate_refs_data_available=raw_refs_avail if not identity_confirmed else False,
        candidate_chain_nodes_total=raw_chain_nodes if not identity_confirmed else 0,
        attempted=_attempted(details, item),
        diagnostic_reason=_diagnostic_reason(
            item,
            details,
            effective_doi,
            is_doi_mismatch=is_doi_mismatch,
            has_unconfirmed_retraction=has_unconfirmed_retraction,
            title_sim_pct=title_sim_pct,
        ),
        checked_at=details.get("checked_at"),
        sources_consulted_count=int(details.get("sources_consulted") or len(details.get("sources") or {})),
    )


def load_report(conn, public_id: str,
                *, viewer_user_id: int | None = None) -> ReportView | None:
    """Assemble everything the report page needs.

    Returns None when the report does not exist OR when it belongs to another
    account — the two are deliberately indistinguishable, so the caller's 404
    does not confirm existence (docs/12 §3).

    viewer_user_id defaults to None, which resolves only anonymous reports.
    That default is the safe one: a caller that forgets to pass the viewer
    gets less access, never more.
    """
    if public_id in ("demo", "sample", "preview"):
        return get_sample_report(public_id)

    from app.repositories import db, paper_repo, report_repo as repo

    report = repo.find_report_by_public_id(conn, public_id,
                                           viewer_user_id=viewer_user_id)
    if report is None:
        return None

    report_id = report["report_id"]
    summary = repo.report_summary(conn, report_id) or {}
    raw_items = repo.report_items(conn, report_id)

    paper_ids = [i["paper_id"] for i in raw_items if i.get("paper_id")]
    notices = repo.retraction_notices_for_papers(conn, paper_ids)
    listings = repo.venue_listings_for_papers(conn, paper_ids)
    try:
        venue_meta = repo.venue_metadata_for_papers(conn, paper_ids)
    except Exception:
        venue_meta = {}
    try:
        from app.services.venue_service import has_ugc_care_snapshot
        snapshot_loaded = has_ugc_care_snapshot(conn)
    except Exception:
        snapshot_loaded = False
    try:
        authors = paper_repo.authors_for_papers(conn, paper_ids)
    except Exception:
        authors = {}

    doc_title = None
    try:
        r_client = db.redis_client()
        if r_client is not None:
            raw_title = r_client.get(f"ric:report:{report['public_id']}:title")
            if raw_title:
                doc_title = raw_title.decode("utf-8") if isinstance(raw_title, bytes) else str(raw_title)
    except Exception:
        pass

    asof = report.get("rw_data_asof")

    built_items = [_build_item(i, notices, listings, authors, venue_meta, snapshot_loaded) for i in raw_items]
    rec_raw: dict = {}
    if raw_items:
        rec_raw = _parse_details(raw_items[0].get("details_json")).get("_reconciliation") or {}

    persisted_n = len(built_items)
    total_det = int(rec_raw.get("total_detected") or persisted_n)
    succ_parsed = int(rec_raw.get("successfully_parsed") or persisted_n)
    rej_count = int(rec_raw.get("rejected_count") or max(0, total_det - succ_parsed))
    dup_removed = int(rec_raw.get("duplicates_removed") or max(0, succ_parsed - persisted_n))

    reconciliation = ReconciliationView(
        total_detected=total_det,
        successfully_parsed=succ_parsed,
        rejected_count=rej_count,
        duplicates_removed=dup_removed,
        persisted_unique=persisted_n,
        submitted_for_verification=int(rec_raw.get("submitted_for_verification") or persisted_n),
        verified_count=sum(1 for it in built_items if it.is_identity_confirmed),
        unresolved_count=sum(1 for it in built_items if it.verdict == UNVERIFIABLE),
        retraction_findings_count=sum(1 for it in built_items if it.verdict in (RETRACTED, CONCERN)),
        not_applicable_count=sum(1 for it in built_items if it.verdict == NOT_APPLICABLE),
        merged_doi_lines=int(rec_raw.get("merged_doi_lines") or 0),
        split_strategy=str(rec_raw.get("split_strategy") or "persisted"),
        rejected_entries=list(rec_raw.get("rejected_entries") or []),
        duplicate_entries=list(rec_raw.get("duplicate_entries") or []),
    )

    return ReportView(
        report_id=report_id,
        public_id=report["public_id"],
        score=int(report.get("summary_risk_score") or 0),
        band=report.get("risk_band") or "LOW",
        band_css=(report.get("risk_band") or "LOW").lower(),
        created_at=report.get("created_at"),
        max_depth_used=int(report.get("max_depth_used") or 2),
        nodes_visited=int(report.get("nodes_visited") or 0),
        method_version=report.get("method_version") or "v1",
        is_partial=bool(report.get("is_partial")),
        needs_recompute=bool(report.get("needs_recompute")),
        reference_count=int(summary.get("total_items") or 0),
        counts={
            RETRACTED: int(summary.get("n_retracted") or 0),
            CONCERN: int(summary.get("n_concern") or 0),
            VENUE_FLAG: int(summary.get("n_venue_flag") or 0),
            CHAIN_RISK: int(summary.get("n_chain_risk") or 0),
            CLEAN: int(summary.get("n_clean") or 0),
            UNVERIFIABLE: int(summary.get("n_unverifiable") or 0),
            NOT_APPLICABLE: int(summary.get("n_not_applicable") or 0),
        },
        items=built_items,
        data_asof=asof,
        data_age_days=mirror_age_days(asof),
        distinct_papers=repo.count_distinct_papers_examined(conn, report_id),
        submitted_at=report.get("submitted_at"),
        source_kind=report.get("source_kind"),
        document_title=doc_title,
        reconciliation=reconciliation,
    )


def list_user_reports(conn, user_id: int) -> list[dict]:
    """Fetch user's reports for the My Reports and Dashboard views."""
    from app.repositories import report_repo as repo

    raw = repo.find_reports_for_user(conn, user_id)
    out = []
    for r in raw:
        out.append({
            "report_public_id": r["report_public_id"],
            "submission_public_id": r["submission_public_id"],
            "score": int(r.get("summary_risk_score") or 0),
            "band": r.get("risk_band") or "LOW",
            "band_css": (r.get("risk_band") or "LOW").lower(),
            "created_at": r.get("created_at"),
            "source_kind": r.get("source_kind") or "paste_text",
            "reference_count": int(r.get("reference_count") or 0),
            "status": r.get("status") or "completed",
            "retracted_count": int(r.get("n_retracted") or 0),
            "unverifiable_count": int(r.get("n_unverifiable") or 0),
            "clean_count": int(r.get("n_clean") or 0),
            "concern_count": int(r.get("n_concern") or 0),
            "venue_flag_count": int(r.get("n_venue_flag") or 0),
            "chain_risk_count": int(r.get("n_chain_risk") or 0),
        })
    return out


def summarize_user_dashboard(reports: list[dict]) -> dict:
    """Compute real aggregate dashboard metrics from the user's reports."""
    total_documents = len(reports)
    total_references = sum(r.get("reference_count", 0) for r in reports)
    retracted_references = sum(r.get("retracted_count", 0) for r in reports)
    unverifiable_references = sum(r.get("unverifiable_count", 0) for r in reports)
    clean_references = sum(r.get("clean_count", 0) for r in reports)
    other_flagged = sum(
        r.get("concern_count", 0) + r.get("venue_flag_count", 0) + r.get("chain_risk_count", 0)
        for r in reports
    )
    return {
        "total_documents": total_documents,
        "total_references": total_references,
        "retracted_references": retracted_references,
        "unverifiable_references": unverifiable_references,
        "clean_references": clean_references,
        "other_flagged": other_flagged,
    }


def get_sample_report(public_id: str = "R_ACADEMIC_DEMO") -> ReportView:
    """Generate a realistic demonstration report for UI preview."""
    from datetime import date, datetime
    from app.integrity.scoring import (
        CHAIN_RISK, CLEAN, CONCERN, NOT_APPLICABLE, RETRACTED, UNVERIFIABLE, VENUE_FLAG
    )

    items = [
        ReportItemView(
            seq=1, verdict=RETRACTED, headline="Retracted", label="retracted", icon="✕",
            css_key="retracted", raw_reference="Wakefield et al. Ileal-lymphoid-nodular hyperplasia. Lancet. 1998.",
            paper_id=101, title="Ileal-lymphoid-nodular hyperplasia, non-specific colitis, and pervasive developmental disorder in children",
            doi="10.1016/s0140-6736(97)11096-0", pub_year=1998, venue_name="The Lancet",
            match_confidence=1.0, match_method="doi_exact", risk_score=100.0,
            notices=[{"nature": "Retraction Notice", "retraction_date": date(2010, 2, 6), "reasons": "Falsification of data, ethical violations", "notice_doi": "10.1016/S0140-6736(10)60175-4"}],
            sources=[SourceRow(label="Retraction Watch", state="Retracted", css_class="negative"), SourceRow(label="Crossref", state="Retracted", css_class="negative")],
            refs_data_available=True, chain_nodes_total=18, chain_retracted_total=0
        ),
        ReportItemView(
            seq=2, verdict=CHAIN_RISK, headline="Citing Retracted Work", label="chain_risk", icon="⚑",
            css_key="chain", raw_reference="Chen et al. Clinical evaluation of pediatric vaccine protocols. 2005.",
            paper_id=102, title="Clinical evaluation of pediatric vaccine protocols and inflammatory markers",
            doi="10.1016/j.vaccine.2005.02.011", pub_year=2005, venue_name="Vaccine",
            match_confidence=0.96, match_method="doi_exact", risk_score=75.0,
            depth_bars=[DepthBar(depth=1, retracted=1, total=24)],
            chain_retracted_total=1, chain_nodes_total=42, refs_data_available=True,
            sources=[SourceRow(label="Retraction Watch", state="Clean", css_class="positive"), SourceRow(label="Crossref", state="Active", css_class="positive")]
        ),
        ReportItemView(
            seq=3, verdict=VENUE_FLAG, headline="Venue Concern", label="venue_flag", icon="△",
            css_key="venue", raw_reference="Sharma & Gupta. Emerging Trends in AI Systems. Int. J. Adv. Comp. 2021.",
            paper_id=103, title="Emerging Trends in AI Systems and Neural Networks",
            pub_year=2021, venue_name="International Journal of Advanced Computing",
            match_confidence=0.89, match_method="fuzzy_title", risk_score=50.0,
            listings=[{"list_name": "UGC_CARE", "status": "NOT_LISTED"}],
            sources=[SourceRow(label="DOAJ", state="Not Listed", css_class="unknown")]
        ),
        ReportItemView(
            seq=4, verdict=CLEAN, headline="Clean", label="clean", icon="✓",
            css_key="clean", raw_reference="Vaswani et al. Attention Is All You Need. NeurIPS. 2017.",
            paper_id=104, title="Attention Is All You Need", doi="10.48550/arxiv.1706.03762", pub_year=2017, venue_name="NeurIPS",
            match_confidence=1.0, match_method="doi_exact", risk_score=0.0,
            chain_nodes_total=38, refs_data_available=True,
            sources=[SourceRow(label="Retraction Watch", state="Clean", css_class="positive"), SourceRow(label="OpenAlex", state="Active", css_class="positive"), SourceRow(label="Crossref", state="Active", css_class="positive")]
        ),
        ReportItemView(
            seq=5, verdict=CLEAN, headline="Clean", label="clean", icon="✓",
            css_key="clean", raw_reference="He et al. Deep Residual Learning for Image Recognition. CVPR. 2016.",
            paper_id=105, title="Deep Residual Learning for Image Recognition", doi="10.1109/cvpr.2016.90", pub_year=2016, venue_name="CVPR",
            match_confidence=1.0, match_method="doi_exact", risk_score=0.0,
            chain_nodes_total=0, refs_data_available=False,
            sources=[SourceRow(label="Retraction Watch", state="Clean", css_class="positive"), SourceRow(label="Crossref", state="Active", css_class="positive")]
        ),
        ReportItemView(
            seq=6, verdict=UNVERIFIABLE, headline="Could Not Verify", label="unverifiable", icon="?",
            css_key="unverifiable", raw_reference="Miller et al. Preliminary notes on biological datasets. Unpublished draft. 2024.",
            match_confidence=0.45, match_method="none", risk_score=35.0,
            attempted=["DOI extraction (none found)", "Crossref bibliographic search", "Semantic Scholar search"],
            diagnostic_reason="Incomplete metadata: missing journal title and DOI.",
            sources=[SourceRow(label="Crossref", state="No Match", css_class="unknown"), SourceRow(label="OpenAlex", state="No Match", css_class="unknown")]
        ),
    ]
    return ReportView(
        report_id=999, public_id=public_id, score=42, band="MODERATE", band_css="moderate",
        created_at=datetime.utcnow(), submitted_at=datetime.utcnow(),
        document_title="Sample Academic Manuscript Demonstration",
        max_depth_used=2, nodes_visited=98, method_version="v1",
        is_partial=False, needs_recompute=False, reference_count=6, items=items,
        data_asof=datetime.utcnow(), data_age_days=0, distinct_papers=104,
        counts={RETRACTED: 1, CHAIN_RISK: 1, VENUE_FLAG: 1, CLEAN: 2, UNVERIFIABLE: 1, NOT_APPLICABLE: 0, CONCERN: 0}
    )


