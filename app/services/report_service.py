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

    match_confidence: float | None = None
    match_method: str = "none"
    risk_score: float = 0.0

    sources: list[SourceRow] = field(default_factory=list)
    disagreement: bool = False
    degraded: bool = False
    notes: list[str] = field(default_factory=list)

    notices: list[dict] = field(default_factory=list)
    listings: list[dict] = field(default_factory=list)

    depth_bars: list[DepthBar] = field(default_factory=list)
    chain_retracted_total: int = 0
    chain_nodes_total: int = 0
    refs_data_available: bool = False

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
        """Items where we hold no citation data.

        Reported separately from verdicts because 41% of real works have none
        (data-inspection.md §10.1), and "no risky citations found" must stay
        distinguishable from "we hold no citation data".

        A populated chain disqualifies an item regardless of the flag.
        refs_data_available comes from paper.refs_fetched_at, which records
        whether an upstream source was ASKED for a reference list — and
        citation rows can arrive without that having happened. Counting on
        the flag alone put "3 reference(s) have no citation data held at all"
        in the PDF's provenance block on the same page as "depth 1: 1 of 18",
        which reads as the report contradicting itself and costs the reader
        their trust in both numbers.
        """
        return sum(1 for i in self.items
                   if not i.refs_data_available
                   and i.chain_nodes_total == 0
                   and i.doi is not None)

    @property
    def references_checked_count(self) -> int:
        """Total submitted references directly checked for retraction status."""
        return len(self.items) or self.reference_count

    @property
    def references_with_citation_data_count(self) -> int:
        """References where citation relationship metadata (outgoing reference list) is available."""
        return sum(1 for i in self.items if i.refs_data_available or i.chain_nodes_total > 0)

    @property
    def references_chains_examined_count(self) -> int:
        """References whose citation chains (downstream network) were examined."""
        return sum(1 for i in self.items if i.has_chain_data or (i.refs_data_available and i.paper_id is not None))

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


def _source_rows(details: dict, effective_doi: str | None = None) -> list[SourceRow]:
    """Build the per-source row.

    Four display states, kept distinct because collapsing them is exactly the
    mistake docs/06 §1 rule 2 forbids:

        error        we could not ask
        not found    we asked; the source has no record
        retracted    we asked; it says retracted
        no notice    we asked; it says nothing is wrong
    """
    rows: list[SourceRow] = []
    for key, answer in (details.get("sources") or {}).items():
        if not isinstance(answer, dict):
            continue
        label = SOURCE_LABELS.get(key, key)
        error = answer.get("error") or ""
        url = _source_url(key, answer, effective_doi)

        if "not consulted" in error:
            # DELIBERATELY not asked — DEMO_MODE, or the credit guard having
            # tripped. Distinct from "unavailable", which implies something
            # broke: one is a choice we made, the other is a failure, and
            # telling the user the first as the second overstates how degraded
            # the answer is.
            rows.append(SourceRow(label, "not consulted", "unknown", url=url))
        elif error:
            rows.append(SourceRow(label, "unavailable", "error", url=url))
        elif answer.get("found") is False:
            rows.append(SourceRow(label, "no record of this paper", "unknown", url=url))
        elif answer.get("retracted") is True:
            rows.append(SourceRow(label, "retracted", "positive", url=url))
        elif answer.get("concern") is True:
            rows.append(SourceRow(label, "expression of concern", "positive", url=url))
        elif answer.get("reinstated") is True:
            rows.append(SourceRow(label, "reinstated", "positive", url=url))
        elif answer.get("retracted") is False:
            rows.append(SourceRow(label, "no notice recorded", "negative", url=url))
        else:
            rows.append(SourceRow(label, "no answer", "unknown", url=url))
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


def _diagnostic_reason(item: dict, details: dict, effective_doi: str | None) -> str | None:
    """Explain why a reference could not be verified."""
    if item.get("verdict") != "UNVERIFIABLE":
        return None

    sources = details.get("sources") or {}
    notes = details.get("notes") or []

    # 1. Check matching confidence first: if matched below threshold, that is the direct cause
    conf = item.get("match_confidence")
    if conf is not None and conf < 0.820:
        pct = round(float(conf) * 100)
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


def _build_item(item: dict, notices: dict, listings: dict,
                authors: dict | None = None) -> ReportItemView:
    details = _parse_details(item.get("details_json"))
    verdict = item["verdict"]
    look = presentation(verdict)
    paper_id = item.get("paper_id")
    matched_doi = item.get("doi")
    reference_doi = first_doi(item.get("raw_reference"))
    effective_doi = matched_doi or reference_doi

    bars = [
        DepthBar(1, item.get("chain_retracted_d1") or 0, item.get("chain_total_d1") or 0),
        DepthBar(2, item.get("chain_retracted_d2") or 0, item.get("chain_total_d2") or 0),
        DepthBar(3, item.get("chain_retracted_d3") or 0, item.get("chain_total_d3") or 0),
    ]

    return ReportItemView(
        seq=item["item_seq"],
        verdict=verdict,
        headline=look.headline,
        label=look.label,
        icon=look.icon,
        css_key=verdict.lower(),
        raw_reference=item.get("raw_reference") or "",
        paper_id=paper_id,
        title=item.get("title"),
        authors=list((authors or {}).get(paper_id, [])) if paper_id else [],
        doi=effective_doi,
        pub_year=item.get("pub_year"),
        venue_name=item.get("venue_name"),
        venue_publisher=item.get("venue_publisher"),
        reference_type=item.get("reference_type") or "unknown",
        match_confidence=item.get("match_confidence"),
        match_method=item.get("match_method") or "none",
        risk_score=float(item.get("risk_score") or 0),
        sources=_source_rows(details, effective_doi),
        disagreement=bool(details.get("disagreement")),
        degraded=bool(details.get("degraded")),
        notes=list(details.get("notes") or []),
        notices=notices.get(paper_id, []) if paper_id else [],
        listings=listings.get(paper_id, []) if paper_id else [],
        depth_bars=bars,
        chain_retracted_total=sum(b.retracted for b in bars),
        chain_nodes_total=sum(b.total for b in bars),
        refs_data_available=bool(item.get("refs_data_available")),
        attempted=_attempted(details, item),
        diagnostic_reason=_diagnostic_reason(item, details, effective_doi),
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
        items=[_build_item(i, notices, listings, authors) for i in raw_items],
        data_asof=asof,
        data_age_days=mirror_age_days(asof),
        distinct_papers=repo.count_distinct_papers_examined(conn, report_id),
        submitted_at=report.get("submitted_at"),
        source_kind=report.get("source_kind"),
        document_title=doc_title,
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


