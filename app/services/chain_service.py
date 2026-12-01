"""Citation-chain visualisation (docs/08 §6.6).

Builds a layered ring diagram: the cited reference at the centre, depth rings
outward, retracted nodes marked. The layout maths lives here rather than in
the template, per docs/04 §3 rule 5 — the template only iterates over
pre-computed coordinates.

Holds no SQL; it orchestrates citation_repo and paper_repo.

WHY A RING LAYOUT AND NOT A FORCE GRAPH. docs/08 §6.6 allows either, and a
force simulation would look more impressive, but the single thing this diagram
has to communicate is DEPTH — "how far from your bibliography is the
retraction". A force layout places nodes by edge density, so a depth-3
retraction can easily land nearer the centre than a depth-1 one, which
actively contradicts the reading. Concentric rings make depth the one thing
you cannot misread, and the spec's own note agrees: static and readable beats
interactive eye-candy.

WHY THE COUNTS ARE NOT RECOMPUTED HERE. report_item already stores the per
depth counts that chain_risk_for_paper produced, and those are what the
verdict and score were computed from. Recounting the drawn nodes would give a
second, slightly different set of numbers — the drawing is capped at 200 nodes
and its edge query keeps only ring-to-ring edges — and a diagram that
disagrees with the card above it is worse than no diagram. So the stored
counts are displayed, and the drawing says plainly when it is showing a
subset.
"""

from __future__ import annotations

import json
import logging
import math
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any

logger = logging.getLogger(__name__)

# docs/08 §6.6: "Cap at 200 nodes; beyond that show a table instead and say why."
NODE_CAP = 200
EDGE_CAP = 600

# Geometry, in the SVG's own user units. The viewBox is square and scales to
# whatever width the page gives it.
CANVAS = 720
CENTRE = CANVAS / 2
RING_RADIUS = {1: 112.0, 2: 218.0, 3: 318.0}
CENTRE_NODE_RADIUS = 13.0
NODE_RADIUS = 6.0
# Below this many nodes on a ring, shrink the ring's nodes so they do not
# overlap. 2.4 is the ratio at which circles on a ring start touching.
MIN_NODE_RADIUS = 2.0


@dataclass(frozen=True)
class ChainNode:
    paper_id: int
    depth: int
    title: str | None
    doi: str | None
    is_retracted: bool
    x: float
    y: float
    r: float

    @property
    def label(self) -> str:
        """Hover text. Always says the depth, because the ring alone is only
        legible when the diagram is large."""
        where = "this reference" if self.depth == 0 else f"depth {self.depth}"
        name = self.title or self.doi or f"paper {self.paper_id}"
        state = " — RETRACTED" if self.is_retracted else ""
        return f"{name} ({where}){state}"


@dataclass(frozen=True)
class ChainEdge:
    x1: float
    y1: float
    x2: float
    y2: float
    to_retracted: bool


@dataclass
class ChainRing:
    depth: int
    radius: float
    retracted: int
    total: int
    drawn: int

    @property
    def percent(self) -> float:
        return (100.0 * self.retracted / self.total) if self.total else 0.0

    @property
    def has_data(self) -> bool:
        return self.total > 0


@dataclass
class ChainView:
    """Everything the chain template needs."""

    report_public_id: str
    seq: int
    verdict: str
    reference_title: str | None
    reference_doi: str | None
    raw_reference: str
    max_depth: int

    nodes: list[ChainNode] = field(default_factory=list)
    edges: list[ChainEdge] = field(default_factory=list)
    rings: list[ChainRing] = field(default_factory=list)

    nodes_total: int = 0
    retracted_total: int = 0
    over_cap: bool = False
    refs_data_available: bool = False

    paper_id: int | None = None

    canvas: int = CANVAS
    centre: float = CENTRE

    @property
    def has_paper(self) -> bool:
        """Whether the reference resolved to a paper at all.

        Distinct from having no citation data. An unmatched reference or a
        book has no paper to walk FROM, which is a different statement from
        "we hold no reference list for this paper" — and saying the second
        about a textbook would be claiming we looked something up that we
        never could have.
        """
        return self.paper_id is not None

    @property
    def has_graph(self) -> bool:
        """Whether there is anything to draw beyond the centre node."""
        return len(self.nodes) > 1

    @property
    def table_only(self) -> bool:
        """docs/08 §6.6: past the cap, show a table and say why."""
        return self.over_cap

    @property
    def retracted_nodes(self) -> list[ChainNode]:
        return [n for n in self.nodes if n.is_retracted and n.depth > 0]

    @property
    def coverage_note(self) -> str | None:
        """The honest caveat, or None when none applies.

        "No retracted citations found" and "we hold no citation data" are
        different statements, and 41% of real works have no referenced_works
        at all (data-inspection.md §10.1). Conflating them is the specific
        mistake docs/06 §1 rule 2 forbids.
        """
        if not self.has_paper:
            # No matched paper, so there is nothing to have data ABOUT. The
            # template explains the unmatched case in its own words; a note
            # here would talk about "this paper" when there is none.
            return None
        if self.nodes_total == 0:
            # Order matters here. Testing refs_data_available FIRST would
            # print "we hold no citation data" above a diagram showing a
            # hundred papers, because refs_fetched_at records whether we
            # ASKED an upstream source for a reference list and citation rows
            # can arrive by other routes. A note that contradicts what the
            # reader can see on the same screen destroys the credibility the
            # note exists to protect, so the visible chain wins and the flag
            # only distinguishes the two ways of having nothing.
            if not self.refs_data_available:
                return ("We hold no citation data for this paper, so this is "
                        "not a finding that its references are clean — it is "
                        "an absence of data. 41% of works in our upstream "
                        "source carry no reference list at all.")
            return ("This paper's reference list is recorded as empty, so "
                    "there is no chain to walk.")
        if self.over_cap:
            return (f"This chain reaches {self.nodes_total:,} papers, beyond "
                    f"the {NODE_CAP} a diagram can show legibly. The table "
                    f"below lists the retracted ones; the counts come from "
                    f"the full chain, not the drawing.")
        return None


def _ring_node_radius(count: int, radius: float) -> float:
    """Shrink nodes on a crowded ring so they stop overlapping.

    A depth-2 ring routinely holds a few hundred papers. Drawn at a fixed
    radius they merge into a solid band, which reads as one enormous node
    rather than as many — so the ring's circumference is divided by its
    population and the node sized to fit, down to a floor below which a dot
    stops being visible at all.
    """
    if count <= 0:
        return NODE_RADIUS
    spacing = (2.0 * math.pi * radius) / count
    return max(MIN_NODE_RADIUS, min(NODE_RADIUS, spacing / 2.4))


def _position(index: int, count: int, radius: float) -> tuple[float, float]:
    """Place node `index` of `count` evenly around a ring.

    Starts at -90 degrees (straight up) so the first node is at the top rather
    than at the right, which reads as the beginning of a clock face.
    """
    if count <= 0:
        return CENTRE, CENTRE - radius
    angle = (-math.pi / 2.0) + (2.0 * math.pi * index / count)
    return CENTRE + radius * math.cos(angle), CENTRE + radius * math.sin(angle)


def build_chain(conn, report, item) -> ChainView:
    """Assemble the chain view for one report item.

    `report` is a ReportView and `item` a ReportItemView, both already loaded
    — this function adds only the graph.
    """
    from app.repositories import citation_repo

    view = ChainView(
        report_public_id=report.public_id,
        seq=item.seq,
        verdict=item.verdict,
        reference_title=item.title,
        reference_doi=item.doi,
        raw_reference=item.raw_reference,
        max_depth=report.max_depth_used,
        refs_data_available=item.refs_data_available,
        paper_id=item.paper_id,
    )

    # Rings carry the STORED counts, which are what the verdict was computed
    # from. `drawn` is filled in below and may be smaller.
    for bar in item.depth_bars:
        if bar.depth <= view.max_depth:
            view.rings.append(ChainRing(
                depth=bar.depth,
                radius=RING_RADIUS.get(bar.depth, 318.0),
                retracted=bar.retracted,
                total=bar.total,
                drawn=0,
            ))
    view.nodes_total = item.chain_nodes_total
    view.retracted_total = item.chain_retracted_total

    paper_id = item.paper_id
    if paper_id is None:
        # Unmatched or non-retractable reference: there is no paper to walk
        # from. The template renders the explanation, not an empty circle.
        return view

    view.over_cap = view.nodes_total > NODE_CAP

    rows = citation_repo.chain_nodes_for_paper(
        conn, paper_id, max_depth=view.max_depth, node_cap=NODE_CAP + 1,
    )
    if not rows:
        return view

    by_depth: dict[int, list[dict]] = {}
    for row in rows:
        by_depth.setdefault(int(row["depth"]), []).append(row)

    # Order each ring by paper_id before placing anything.
    #
    # THIS IS NOT COSMETIC. chain_nodes_for_paper orders by
    # (depth, is_retracted DESC), which is right for a list and wrong for a
    # ring: placing nodes in that order seats every retracted paper
    # shoulder-to-shoulder at the top of its ring, and a reader sees a tight
    # arc of red and infers the retractions are related to each other. They
    # are not — the adjacency is an artefact of a sort key. paper_id has no
    # relationship to retraction status, so ordering by it scatters them at
    # positions that carry no claim.
    for members in by_depth.values():
        members.sort(key=lambda row: row["paper_id"])

    coords: dict[int, tuple[float, float]] = {}

    # -- Centre -----------------------------------------------------------
    for row in by_depth.get(0, []):
        coords[row["paper_id"]] = (CENTRE, CENTRE)
        view.nodes.append(ChainNode(
            paper_id=row["paper_id"], depth=0,
            title=row.get("title"), doi=row.get("doi"),
            is_retracted=bool(row.get("is_retracted")),
            x=CENTRE, y=CENTRE, r=CENTRE_NODE_RADIUS,
        ))

    # -- Rings ------------------------------------------------------------
    for ring in view.rings:
        members = by_depth.get(ring.depth, [])
        ring.drawn = len(members)
        node_r = _ring_node_radius(len(members), ring.radius)
        for index, row in enumerate(members):
            x, y = _position(index, len(members), ring.radius)
            coords[row["paper_id"]] = (x, y)
            view.nodes.append(ChainNode(
                paper_id=row["paper_id"], depth=ring.depth,
                title=row.get("title"), doi=row.get("doi"),
                is_retracted=bool(row.get("is_retracted")),
                x=x, y=y, r=node_r,
            ))

    # Paint retracted nodes LAST so a muted neighbour can never occlude one.
    # This changes only paint order; angular positions were already fixed
    # above by paper_id, so nothing here groups them.
    view.nodes.sort(key=lambda n: (n.depth == 0, n.is_retracted))

    # -- Edges ------------------------------------------------------------
    retracted_ids = {n.paper_id for n in view.nodes if n.is_retracted}
    for citing, cited in citation_repo.chain_edges_for_paper(
        conn, paper_id, max_depth=view.max_depth, edge_cap=EDGE_CAP,
    ):
        start = coords.get(citing)
        end = coords.get(cited)
        if start is None or end is None:
            # One endpoint fell outside the node cap. Drawing a line to
            # nowhere would invent a node, so the edge is dropped.
            continue
        view.edges.append(ChainEdge(
            x1=start[0], y1=start[1], x2=end[0], y2=end[1],
            to_retracted=cited in retracted_ids,
        ))

    return view


def load_chain(conn, public_id: str, seq: int,
               *, viewer_user_id: int | None = None) -> ChainView | None:
    """Load a report and build the chain view for one of its references.

    Returns None when the report or that reference number does not exist, so
    the caller can 404 without distinguishing the two — docs/12 §3 requires
    that a response not confirm what exists.
    """
    from app.services.report_service import load_report

    report = load_report(conn, public_id, viewer_user_id=viewer_user_id)
    if report is None:
        return None
    for item in report.items:
        if item.seq == seq:
            return build_chain(conn, report, item)
    return None


# ---------------------------------------------------------------------------
# Explainable Citation Integrity Graph
# ---------------------------------------------------------------------------

VERDICT_COLORS: dict[str, str] = {
    "SUBMITTED": "#0284C7",      # Sky Blue (Root Submitted Paper)
    "RETRACTED": "#DC2626",      # Red (Confirmed Retracted)
    "CLEAN": "#16A34A",          # Green
    "UNVERIFIABLE": "#CA8A04",   # Yellow / Gold
    "CONCERN": "#EA580C",        # Orange
    "VENUE_FLAG": "#2563EB",     # Blue
    "CHAIN_RISK": "#7C3AED",     # Purple (Connecting Citing Paper - Not Retracted)
    "NOT_APPLICABLE": "#64748B", # Slate
}


@dataclass
class ExplainableGraphNode:
    id: str
    paper_id: int
    title: str
    doi: str | None
    pub_year: int | None
    venue: str | None
    authors: str
    depth: int
    level_label: str
    direction: str
    verdict: str
    color: str
    is_retracted: bool
    retraction_date: str | None
    retraction_reason: str
    retraction_nature: str | None
    notice_doi: str | None
    notice_url: str | None
    sources_consulted: list[str]
    verification_timestamp: str | None
    retraction_explanation: str
    verification_explanation: str
    connection_explanation: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "paper_id": self.paper_id,
            "label": (self.title[:35] + "...") if self.title and len(self.title) > 35 else (self.title or self.doi or f"Paper {self.paper_id}"),
            "title": self.title,
            "doi": self.doi,
            "pub_year": self.pub_year,
            "venue": self.venue,
            "authors": self.authors,
            "depth": self.depth,
            "level_label": self.level_label,
            "direction": self.direction,
            "verdict": self.verdict,
            "color": self.color,
            "is_retracted": self.is_retracted,
            "retraction_date": self.retraction_date,
            "retraction_reason": self.retraction_reason,
            "retraction_nature": self.retraction_nature,
            "notice_doi": self.notice_doi,
            "notice_url": self.notice_url,
            "sources_consulted": self.sources_consulted,
            "verification_timestamp": self.verification_timestamp,
            "retraction_explanation": self.retraction_explanation,
            "verification_explanation": self.verification_explanation,
            "connection_explanation": self.connection_explanation,
        }


@dataclass
class ExplainableGraphEdge:
    id: str
    source: str
    target: str
    citing_paper_id: int
    cited_paper_id: int
    direction: str
    label: str
    to_retracted: bool
    citation_source: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "source": self.source,
            "target": self.target,
            "citing_paper_id": self.citing_paper_id,
            "cited_paper_id": self.cited_paper_id,
            "direction": self.direction,
            "label": self.label,
            "to_retracted": self.to_retracted,
            "citation_source": self.citation_source,
        }


@dataclass
class ExplainableGraphSummary:
    total_papers: int = 0
    retracted_references_found: int = 0
    directly_cited_retracted: int = 0
    indirectly_connected_retracted: int = 0
    connecting_papers_count: int = 0
    unavailable_metadata_count: int = 0
    is_submission_graph: bool = False
    retracted_count: int = 0
    clean_count: int = 0
    unverifiable_count: int = 0
    concern_count: int = 0
    venue_flag_count: int = 0
    chain_risk_count: int = 0
    connections_count: int = 0
    incoming_count: int = 0
    outgoing_count: int = 0
    max_depth: int = 0
    data_coverage: str = "No retracted references were identified in this submission."
    last_verified: str | None = None
    providers_consulted: list[str] = field(default_factory=list)
    provider_errors: list[dict[str, str]] = field(default_factory=list)
    hydrated: bool = True

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ExplainableGraphView:
    report_public_id: str
    seq: int
    item_title: str | None
    item_doi: str | None
    item_verdict: str
    summary: ExplainableGraphSummary
    nodes: list[ExplainableGraphNode] = field(default_factory=list)
    edges: list[ExplainableGraphEdge] = field(default_factory=list)

    def to_cytoscape_dict(self) -> dict[str, Any]:
        return {
            "elements": {
                "nodes": [{"data": n.to_dict()} for n in self.nodes],
                "edges": [{"data": e.to_dict()} for e in self.edges],
            },
            "summary": self.summary.to_dict(),
            "metadata": {
                "report_public_id": self.report_public_id,
                "seq": self.seq,
                "root_title": self.item_title,
                "root_doi": self.item_doi,
                "root_verdict": self.item_verdict,
            },
        }

    def to_json(self) -> str:
        return json.dumps(self.to_cytoscape_dict())


def _build_node_explanations(
    *,
    verdict: str,
    is_retracted: bool,
    reasons: list[str],
    retraction_nature: str | None,
    retraction_date: Any | None,
    notice_doi: str | None,
    sources_consulted: list[str],
    depth: int,
    direction: str,
    root_title: str | None,
    cites_retracted_count: int,
    max_depth: int,
    venue_name: str | None,
) -> tuple[str, str, str]:
    # A. RETRACTION REASON
    if is_retracted or verdict == "RETRACTED":
        if reasons:
            clean_reasons = [r.strip() for r in reasons if r and r.strip()]
            retraction_explanation = "; ".join(clean_reasons) if clean_reasons else "Retraction reason not available in the consulted sources."
        else:
            retraction_explanation = "Retraction reason not available in the consulted sources."
    elif verdict == "CONCERN":
        retraction_explanation = (
            "Paper is flagged with an Expression of Concern or editorial alert, not a full retraction."
        )
    else:
        retraction_explanation = "Not applicable — paper has not been retracted."

    # B. VERIFICATION REASON
    src_str = ", ".join(sources_consulted) if sources_consulted else "Local academic corpus"

    if verdict == "SUBMITTED":
        verification_explanation = (
            "Submitted paper / bibliography root (Level 0). Shows only confirmed retracted papers "
            "and the minimal citation paths connecting them."
        )
    elif verdict == "RETRACTED":
        nature_str = retraction_nature or "Retraction"
        date_str = f" on {retraction_date}" if retraction_date else ""
        notice_str = f" (Notice DOI: {notice_doi})" if notice_doi else ""
        verification_explanation = (
            f"Confirmed retracted in {src_str} ({nature_str}{date_str}{notice_str}). "
            f"Flagged based on explicit authoritative retraction notice records."
        )
    elif verdict == "CHAIN_RISK":
        cnt = max(1, cites_retracted_count)
        verification_explanation = (
            f"This paper is NOT itself retracted. It appears in this graph solely as a connecting path "
            f"leading to {cnt} confirmed retracted paper(s)."
        )
    elif verdict == "CONCERN":
        nature_str = retraction_nature or "Expression of concern"
        verification_explanation = (
            f"Active editorial alert ({nature_str.lower()}) recorded in {src_str}. "
            f"Requires verification before citation."
        )
    elif verdict == "VENUE_FLAG":
        v_str = f"'{venue_name}'" if venue_name else "its publication venue"
        verification_explanation = (
            f"Published in {v_str}, which is flagged as not listed in accredited journal indexes."
        )
    elif verdict == "CLEAN":
        verification_explanation = (
            f"Positively verified across consulted sources ({src_str}). "
            f"No retraction notices or expressions of concern recorded."
        )
    elif verdict == "NOT_APPLICABLE":
        verification_explanation = (
            "Non-retractable reference item (e.g. book, software, standard, dataset or website)."
        )
    else: # UNVERIFIABLE
        verification_explanation = (
            f"Could not be positively verified. Insufficient evidence or unavailable bibliographic "
            f"records across consulted sources ({src_str})."
        )

    # C. CITATION CONNECTION
    if depth == 0:
        connection_explanation = (
            "Submitted paper / evaluation root (Level 0)."
        )
    elif direction == "direct_retracted":
        connection_explanation = (
            "Direct citation (Level 1): Directly referenced by the submitted paper and confirmed retracted."
        )
    elif direction == "connecting_path":
        connection_explanation = (
            f"Connecting path (Level {depth}): Non-retracted intermediate paper linking the submitted paper "
            f"to a confirmed retracted paper."
        )
    elif direction == "indirect_retracted":
        connection_explanation = (
            f"Indirect retraction connection (Level {depth}): Confirmed retracted paper reachable through "
            f"intermediate citation path(s) from the submitted paper."
        )
    elif direction == "cites_root":
        connection_explanation = (
            "Level 1 (Incoming): Directly cites the selected paper in its bibliography."
        )
    elif direction in ("citing_level_2", "citing_level_3"):
        connection_explanation = (
            f"Level {depth} (Incoming): Upstream citing chain connecting into the selected paper ({depth} hops)."
        )
    elif direction == "cited_by_root" or depth == 1:
        connection_explanation = (
            "Level 1 (Outgoing): Directly cited in the bibliography of the selected paper."
        )
    elif depth == 2:
        title_hint = f" '{root_title}'" if root_title else " the selected paper"
        connection_explanation = (
            f"Level 2 (Outgoing): Cited by a Level 1 reference of{title_hint} (2 hops)."
        )
    elif depth >= 3:
        connection_explanation = (
            f"Level {depth} (Outgoing): Traversed citation path reaching depth {depth} from the selected paper."
        )
    else:
        connection_explanation = f"Level {depth}: Connected citation network node."

    return retraction_explanation, verification_explanation, connection_explanation


def _sources_for_report_item(rep_it, is_retracted: bool, retraction_checked_at: Any) -> tuple[list[str], str | None]:
    sources_consulted: list[str] = []
    last_verified_ts: str | None = None
    if rep_it is not None:
        if getattr(rep_it, "sources", None):
            sources_consulted = [
                s.label for s in rep_it.sources
                if s.state and "not consulted" not in s.state.lower()
            ]
        if getattr(rep_it, "checked_at", None):
            last_verified_ts = str(rep_it.checked_at)
    if not sources_consulted:
        if is_retracted:
            sources_consulted = ["Retraction Watch / OpenAlex"]
        elif retraction_checked_at:
            sources_consulted = ["Local academic corpus", "Crossref / OpenAlex"]
        else:
            sources_consulted = ["Local citation index"]
    if not last_verified_ts and retraction_checked_at:
        last_verified_ts = str(retraction_checked_at)
    return sources_consulted, last_verified_ts


def _assemble_retraction_graph(
    *,
    report,
    seq: int,
    root_title: str | None,
    root_doi: str | None,
    root_verdict: str,
    raw_graph: dict[str, Any],
    seed_pids: set[int],
    direct_retracted_pids: set[int],
    is_submission_graph: bool,
    unavailable_metadata_count: int = 0,
    hydration_diag: dict[str, Any] | None = None,
    max_depth: int = 3,
) -> ExplainableGraphView:
    """Assemble a retraction-only citation path graph from pruned repository data."""
    view = ExplainableGraphView(
        report_public_id=report.public_id,
        seq=seq,
        item_title=root_title,
        item_doi=root_doi,
        item_verdict=root_verdict,
        summary=ExplainableGraphSummary(is_submission_graph=is_submission_graph),
    )

    raw_nodes = raw_graph.get("nodes", [])
    raw_edges = raw_graph.get("edges", [])
    edge_sources_map = raw_graph.get("edge_sources", {})
    authors_map = raw_graph.get("authors", {})
    reasons_map = raw_graph.get("reasons", {})

    retracted_rows = {
        int(n["paper_id"]) for n in raw_nodes
        if n.get("is_retracted")
        and str(n.get("retraction_nature") or "") not in ("Expression of concern", "Reinstatement")
    } | set(direct_retracted_pids)

    report_items_by_pid = {
        it.paper_id: it for it in getattr(report, "items", []) if it.paper_id
    }
    diag = hydration_diag or {}
    providers_consulted = list(diag.get("providers_consulted") or [])
    provider_errors = list(diag.get("provider_errors") or [])

    if not retracted_rows:
        empty_msg = "No retracted references were identified in this submission."
        if provider_errors:
            err_str = "; ".join(f"{e.get('provider')}: {e.get('reason')}" for e in provider_errors[:3])
            empty_msg = (
                f"{empty_msg} Note: Upstream provider error ({err_str}) prevented checking some citation links."
            )
        elif unavailable_metadata_count > 0:
            empty_msg = (
                f"{empty_msg} ({unavailable_metadata_count} reference(s) had unavailable "
                "verification or citation metadata and were not assumed clean.)"
            )
        view.summary = ExplainableGraphSummary(
            total_papers=0,
            retracted_references_found=0,
            directly_cited_retracted=0,
            indirectly_connected_retracted=0,
            connecting_papers_count=0,
            unavailable_metadata_count=unavailable_metadata_count,
            is_submission_graph=is_submission_graph,
            data_coverage=empty_msg,
            last_verified=str(report.created_at) if getattr(report, "created_at", None) else None,
            providers_consulted=providers_consulted,
            provider_errors=provider_errors,
            hydrated=not bool(provider_errors),
        )
        return view

    node_ids: set[str] = set()
    seen_pids: set[int] = set()

    if is_submission_graph:
        root_nid = "node_submitted"
        node_ids.add(root_nid)
        view.nodes.append(ExplainableGraphNode(
            id=root_nid,
            paper_id=0,
            title=root_title or f"Submitted Paper ({report.public_id[:12]})",
            doi=None,
            pub_year=None,
            venue=f"{len(getattr(report, 'items', []))} submitted reference(s)",
            authors="Submitted Manuscript",
            depth=0,
            level_label="Submitted Paper (Level 0)",
            direction="root",
            verdict="SUBMITTED",
            color=VERDICT_COLORS["SUBMITTED"],
            is_retracted=False,
            retraction_date=None,
            retraction_reason="Not applicable — root submission.",
            retraction_nature=None,
            notice_doi=None,
            notice_url=None,
            sources_consulted=["Submission Bibliography", "Retraction Watch", "OpenAlex", "Crossref"],
            verification_timestamp=str(report.created_at) if getattr(report, "created_at", None) else None,
            retraction_explanation="Submitted paper / reference list under verification.",
            verification_explanation=(
                "Submitted paper / bibliography root (Level 0). Shows only confirmed retracted papers "
                "and the citation paths connecting them."
            ),
            connection_explanation="Submitted paper / evaluation root (Level 0).",
        ))

    for r in raw_nodes:
        pid = int(r["paper_id"])
        if pid in seen_pids:
            continue
        seen_pids.add(pid)
        nid = f"node_{pid}"
        node_ids.add(nid)
        depth = int(r.get("depth", 1))
        is_ret = pid in retracted_rows
        rep_it = report_items_by_pid.get(pid)

        if is_ret:
            verdict = "RETRACTED"
            direction = "direct_retracted" if (pid in direct_retracted_pids or (not is_submission_graph and depth == 0)) else "indirect_retracted"
        else:
            verdict = "CHAIN_RISK"
            direction = "root" if (not is_submission_graph and depth == 0) else "connecting_path"

        color = VERDICT_COLORS[verdict]
        author_list = authors_map.get(pid, [])
        if not author_list and rep_it and getattr(rep_it, "authors", None):
            author_list = list(rep_it.authors)
        authors_str = ", ".join(author_list) if author_list else "Unknown authors"

        reasons_list = reasons_map.get(pid, [])
        if reasons_list:
            retraction_reason = "; ".join(reasons_list)
        elif is_ret and r.get("retraction_notes"):
            retraction_reason = str(r["retraction_notes"])
        elif is_ret:
            retraction_reason = "Retraction reason not available in the consulted sources."
        else:
            retraction_reason = "Not retracted — included only as a connecting citation path."

        notice_doi = r.get("notice_doi")
        notice_url = f"https://doi.org/{notice_doi}" if notice_doi else None
        sources_consulted, last_verified_ts = _sources_for_report_item(
            rep_it, is_ret, r.get("retraction_checked_at")
        )
        if not last_verified_ts and getattr(report, "created_at", None):
            last_verified_ts = str(report.created_at)

        cited_ret_cnt = len(retracted_rows.intersection({cited for citing, cited in raw_edges if citing == pid}))
        ret_exp, ver_exp, conn_exp = _build_node_explanations(
            verdict=verdict,
            is_retracted=is_ret,
            reasons=reasons_list,
            retraction_nature=r.get("retraction_nature"),
            retraction_date=r.get("retraction_date"),
            notice_doi=notice_doi,
            sources_consulted=sources_consulted,
            depth=depth,
            direction=direction,
            root_title=root_title,
            cites_retracted_count=max(1, cited_ret_cnt) if not is_ret else 0,
            max_depth=max_depth,
            venue_name=r.get("venue_name"),
        )

        level_label = "Submitted Paper (Level 0)" if depth == 0 else (
            "Directly Cited Retracted (Level 1)" if direction == "direct_retracted" else
            "Connecting Paper (Level 1)" if direction == "connecting_path" and depth == 1 else
            f"Level {depth}"
        )

        view.nodes.append(ExplainableGraphNode(
            id=nid,
            paper_id=pid,
            title=r.get("title") or (rep_it.title if rep_it else None) or f"Paper {pid}",
            doi=r.get("doi") or (rep_it.doi if rep_it else None),
            pub_year=r.get("pub_year") or (rep_it.pub_year if rep_it else None),
            venue=r.get("venue_name") or (rep_it.venue_name if rep_it else None),
            authors=authors_str,
            depth=depth,
            level_label=level_label,
            direction=direction,
            verdict=verdict,
            color=color,
            is_retracted=is_ret,
            retraction_date=str(r["retraction_date"]) if r.get("retraction_date") else None,
            retraction_reason=retraction_reason,
            retraction_nature=r.get("retraction_nature"),
            notice_doi=notice_doi,
            notice_url=notice_url,
            sources_consulted=sources_consulted,
            verification_timestamp=last_verified_ts,
            retraction_explanation=ret_exp,
            verification_explanation=ver_exp,
            connection_explanation=conn_exp,
        ))

    seen_edges: set[tuple[str, str]] = set()
    if is_submission_graph:
        # Connect Submitted Paper (root) to every surviving direct Level 1 seed node
        for spid in sorted(seed_pids):
            snid = f"node_{spid}"
            if snid in node_ids and ("node_submitted", snid) not in seen_edges:
                seen_edges.add(("node_submitted", snid))
                is_direct_ret = spid in retracted_rows
                view.edges.append(ExplainableGraphEdge(
                    id=f"edge_submitted_{spid}",
                    source="node_submitted",
                    target=snid,
                    citing_paper_id=0,
                    cited_paper_id=spid,
                    direction="outgoing",
                    label="cites (retracted)" if is_direct_ret else "cites",
                    to_retracted=is_direct_ret,
                    citation_source="submission",
                ))

    for raw_edge in raw_edges:
        citing, cited = int(raw_edge[0]), int(raw_edge[1])
        if citing == cited:
            continue
        source_id = f"node_{citing}"
        target_id = f"node_{cited}"
        if source_id in node_ids and target_id in node_ids and (source_id, target_id) not in seen_edges:
            seen_edges.add((source_id, target_id))
            view.edges.append(ExplainableGraphEdge(
                id=f"edge_{citing}_{cited}",
                source=source_id,
                target=target_id,
                citing_paper_id=citing,
                cited_paper_id=cited,
                direction="outgoing",
                label="cites",
                to_retracted=cited in retracted_rows,
                citation_source=edge_sources_map.get((citing, cited)),
            ))

    retracted_nodes_in_graph = {n.paper_id for n in view.nodes if n.verdict == "RETRACTED"}
    direct_ret_cnt = len(retracted_nodes_in_graph.intersection(direct_retracted_pids))
    if not is_submission_graph and any(n.depth == 0 and n.verdict == "RETRACTED" for n in view.nodes):
        direct_ret_cnt = max(direct_ret_cnt, 1)
    indirect_ret_cnt = max(0, len(retracted_nodes_in_graph) - direct_ret_cnt)
    connecting_cnt = sum(1 for n in view.nodes if n.verdict == "CHAIN_RISK")

    coverage_msg = (
        f"Showing {len(retracted_nodes_in_graph)} confirmed retracted paper(s) "
        f"({direct_ret_cnt} directly cited, {indirect_ret_cnt} indirectly connected) "
        f"with {connecting_cnt} connecting intermediate paper(s)."
    )
    if unavailable_metadata_count > 0:
        coverage_msg += f" {unavailable_metadata_count} unverified/incomplete reference(s) omitted."

    view.summary = ExplainableGraphSummary(
        total_papers=len(view.nodes),
        retracted_references_found=len(retracted_nodes_in_graph),
        directly_cited_retracted=direct_ret_cnt,
        indirectly_connected_retracted=indirect_ret_cnt,
        connecting_papers_count=connecting_cnt,
        unavailable_metadata_count=unavailable_metadata_count,
        is_submission_graph=is_submission_graph,
        retracted_count=len(retracted_nodes_in_graph),
        chain_risk_count=connecting_cnt,
        connections_count=len(view.edges),
        outgoing_count=len(view.edges),
        max_depth=max((n.depth for n in view.nodes), default=0),
        data_coverage=coverage_msg,
        last_verified=str(report.created_at) if getattr(report, "created_at", None) else None,
        providers_consulted=providers_consulted,
        provider_errors=provider_errors,
        hydrated=not bool(provider_errors and len(view.edges) == 0),
    )
    return view


def build_report_retraction_graph(
    conn,
    report,
    max_depth: int = 3,
    node_cap: int = 200,
    edge_cap: int = 600,
    hydration_diag: dict[str, Any] | None = None,
) -> ExplainableGraphView:
    """Build the submission-level graph rooted at Submitted Paper showing ONLY retracted paths."""
    from app.repositories import citation_repo

    max_depth = max(1, min(3, int(max_depth)))
    items = getattr(report, "items", []) or []

    # Only traverse verified confident matches (do NOT promote <82% UNVERIFIABLE guesses)
    verified_seed_pids: list[int] = []
    direct_retracted_pids: set[int] = set()
    unavailable_cnt = 0

    for it in items:
        if it.verdict == "UNVERIFIABLE":
            unavailable_cnt += 1
            continue
        if it.verdict == "NOT_APPLICABLE" or it.paper_id is None:
            continue
        verified_seed_pids.append(int(it.paper_id))
        if it.verdict == "RETRACTED":
            direct_retracted_pids.add(int(it.paper_id))
        if not getattr(it, "refs_data_available", True):
            unavailable_cnt += 1

    raw_graph = (
        citation_repo.retraction_paths_raw(
            conn,
            verified_seed_pids,
            max_depth=max(1, max_depth - 1),
            node_cap=node_cap,
            edge_cap=edge_cap,
            base_depth=1,
        )
        if verified_seed_pids else
        {"nodes": [], "edges": [], "edge_sources": {}, "authors": {}, "reasons": {}}
    )

    root_title = getattr(report, "document_title", None) or f"Submitted Paper ({report.public_id[:12]})"
    overall_verdict = "RETRACTED" if direct_retracted_pids else ("CHAIN_RISK" if raw_graph.get("nodes") else "SUBMITTED")
    return _assemble_retraction_graph(
        report=report,
        seq=0,
        root_title=root_title,
        root_doi=None,
        root_verdict=overall_verdict,
        raw_graph=raw_graph,
        seed_pids=set(verified_seed_pids),
        direct_retracted_pids=direct_retracted_pids,
        is_submission_graph=True,
        unavailable_metadata_count=unavailable_cnt,
        hydration_diag=hydration_diag,
        max_depth=max_depth,
    )


def build_explainable_graph(
    conn,
    report,
    item,
    max_depth: int = 3,
    node_cap: int = 200,
    edge_cap: int = 600,
    hydration_diag: dict[str, Any] | None = None,
) -> ExplainableGraphView:
    """Build focused retraction-path graph for a single report reference item."""
    from app.repositories import citation_repo
    from app.services import citation_retrieval_service

    max_depth = max(1, min(3, int(max_depth)))
    paper_id = item.paper_id
    unavailable_cnt = 1 if (item.verdict == "UNVERIFIABLE" or not getattr(item, "refs_data_available", True)) else 0
    diag = hydration_diag
    if diag is None and conn is not None and paper_id is not None:
        diag = citation_retrieval_service.load_diagnostics_cache(paper_id, max_depth)

    if paper_id is None or item.verdict == "UNVERIFIABLE":
        raw_graph = {"nodes": [], "edges": [], "edge_sources": {}, "authors": {}, "reasons": {}}
        direct_pids: set[int] = set()
    else:
        raw_graph = citation_repo.retraction_paths_raw(
            conn,
            [int(paper_id)],
            max_depth=max_depth,
            node_cap=node_cap,
            edge_cap=edge_cap,
            base_depth=0,
        )
        direct_pids = {int(paper_id)} if item.verdict == "RETRACTED" else set()

    return _assemble_retraction_graph(
        report=report,
        seq=item.seq,
        root_title=item.title,
        root_doi=item.doi,
        root_verdict=item.verdict,
        raw_graph=raw_graph,
        seed_pids={int(paper_id)} if paper_id else set(),
        direct_retracted_pids=direct_pids,
        is_submission_graph=False,
        unavailable_metadata_count=unavailable_cnt,
        hydration_diag=diag,
        max_depth=max_depth,
    )


def _build_demo_explainable_graph(report, item=None, max_depth: int = 3) -> ExplainableGraphView:
    """Build an illustrative retraction-only multi-branch graph for demo/sample preview mode."""
    fake_raw = {
        "nodes": [
            {
                "paper_id": 9101,
                "doi": "10.1016/s0140-6736(97)11096-0",
                "title": "Ileal-lymphoid-nodular hyperplasia and colitis in children",
                "pub_year": 1998,
                "venue_name": "The Lancet",
                "is_retracted": True,
                "retraction_nature": "Retraction",
                "retraction_date": "2010-02-06",
                "notice_doi": "10.1016/S0140-6736(10)60175-4",
                "retraction_checked_at": "2026-12-01",
                "depth": 1,
            },
            {
                "paper_id": 9102,
                "doi": "10.1038/nature12373",
                "title": "Clinical Cell Therapy Review (Connecting Paper — Not Retracted)",
                "pub_year": 2019,
                "venue_name": "Nature Reviews",
                "is_retracted": False,
                "retraction_checked_at": "2026-12-01",
                "depth": 1,
            },
            {
                "paper_id": 9202,
                "doi": "10.1016/j.cell.2014.05.010",
                "title": "Retracted Downstream Experimental Protocol",
                "pub_year": 2014,
                "venue_name": "Cell",
                "is_retracted": True,
                "retraction_nature": "Retraction",
                "retraction_date": "2021-07-12",
                "notice_doi": "10.1016/j.cell.2021.07.001",
                "retraction_checked_at": "2026-12-01",
                "depth": 2,
            },
        ],
        "edges": [(9102, 9202)],
        "edge_sources": {(9102, 9202): "openalex"},
        "authors": {
            9101: ["Wakefield A. J."],
            9102: ["Kucsko G.", "Maurer P. C."],
            9202: ["Smith J.", "Lee M."],
        },
        "reasons": {
            9101: ["Falsification of data", "Ethical violations"],
            9202: ["Image duplication"],
        },
    }
    return _assemble_retraction_graph(
        report=report,
        seq=item.seq if item else 0,
        root_title=getattr(report, "document_title", None) or "Submitted Manuscript (Demo Report)",
        root_doi=None,
        root_verdict="RETRACTED",
        raw_graph=fake_raw,
        seed_pids={9101, 9102},
        direct_retracted_pids={9101},
        is_submission_graph=True,
        max_depth=max_depth,
    )


def _should_auto_hydrate(conn, public_id: str, hydrate: bool | None) -> bool:
    if conn is None or public_id in ("demo", "sample", "preview"):
        return False
    if hydrate is not None:
        return hydrate
    import os
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return False
    try:
        from flask import current_app, has_app_context
        if has_app_context():
            cfg = current_app.config.get("RIC")
            if current_app.config.get("TESTING") or (cfg and cfg.demo_mode):
                return False
    except Exception:
        pass
    return True


def load_report_retraction_graph(
    conn,
    public_id: str,
    *,
    viewer_user_id: int | None = None,
    max_depth: int = 3,
    node_cap: int = 200,
    hydrate: bool | None = None,
) -> ExplainableGraphView | None:
    """Load a submission report and build its submission-level retraction-only path graph."""
    from app.services.report_service import load_report
    from app.services import citation_retrieval_service

    report = load_report(conn, public_id, viewer_user_id=viewer_user_id)
    if report is None:
        return None
    if conn is None and public_id in ("demo", "sample", "preview"):
        return _build_demo_explainable_graph(report, max_depth=max_depth)

    diag_dict = None
    if _should_auto_hydrate(conn, public_id, hydrate):
        verified_pids = [
            int(it.paper_id) for it in report.items
            if it.paper_id and it.verdict in ("RETRACTED", "CHAIN_RISK", "CLEAN", "VENUE_FLAG")
        ][:10]
        all_errors: list[dict[str, str]] = []
        all_consulted: list[str] = []
        for pid in verified_pids:
            res = citation_retrieval_service.ensure_paper_hydrated(conn, pid, depth=max_depth)
            if res is not None:
                all_errors.extend(res.provider_errors)
                for p in res.providers_consulted:
                    if p not in all_consulted:
                        all_consulted.append(p)
        if all_errors or all_consulted:
            diag_dict = {"provider_errors": all_errors, "providers_consulted": all_consulted}

    return build_report_retraction_graph(
        conn, report, max_depth=max_depth, node_cap=node_cap, hydration_diag=diag_dict
    )


def load_explainable_graph(
    conn,
    public_id: str,
    seq: int,
    *,
    viewer_user_id: int | None = None,
    max_depth: int = 3,
    node_cap: int = 200,
    hydrate: bool | None = None,
) -> ExplainableGraphView | None:
    """Load a report and build the explainable citation graph for one of its references."""
    from app.services.report_service import load_report
    from app.services import citation_retrieval_service

    report = load_report(conn, public_id, viewer_user_id=viewer_user_id)
    if report is None:
        return None
    for item in report.items:
        if item.seq == seq:
            if conn is None and public_id in ("demo", "sample", "preview"):
                return _build_demo_explainable_graph(report, item, max_depth=max_depth)
            diag_dict = None
            if item.paper_id and _should_auto_hydrate(conn, public_id, hydrate):
                res = citation_retrieval_service.ensure_paper_hydrated(
                    conn, item.paper_id, depth=max_depth
                )
                if res is not None:
                    diag_dict = res.to_dict()
            return build_explainable_graph(
                conn, report, item, max_depth=max_depth, node_cap=node_cap, hydration_diag=diag_dict
            )
    return None


def load_chain_and_graph(
    conn,
    public_id: str,
    seq: int,
    *,
    viewer_user_id: int | None = None,
    max_depth: int = 3,
    node_cap: int = 200,
    hydrate: bool | None = None,
) -> tuple[ChainView | None, ExplainableGraphView | None]:
    """Single-pass loader for both the ring ChainView and ExplainableGraphView.

    Eliminates redundant database queries by loading the report and item once.
    """
    from app.services.report_service import load_report
    from app.services import citation_retrieval_service

    report = load_report(conn, public_id, viewer_user_id=viewer_user_id)
    if report is None:
        return None, None
    for item in report.items:
        if item.seq == seq:
            if conn is None and public_id in ("demo", "sample", "preview"):
                return None, _build_demo_explainable_graph(report, item, max_depth=max_depth)
            diag_dict = None
            if item.paper_id and _should_auto_hydrate(conn, public_id, hydrate):
                res = citation_retrieval_service.ensure_paper_hydrated(
                    conn, item.paper_id, depth=max_depth
                )
                if res is not None:
                    diag_dict = res.to_dict()
            c_view = build_chain(conn, report, item)
            g_view = build_explainable_graph(
                conn, report, item, max_depth=max_depth, node_cap=node_cap, hydration_diag=diag_dict
            )
            return c_view, g_view
    return None, None


def get_cached_graph_dict(
    public_id: str,
    seq: int,
    depth: int,
    node_cap: int = 200,
) -> dict[str, Any] | None:
    """Retrieve pre-built Cytoscape graph payload from Redis cache if available."""
    try:
        from app.repositories import db
        redis = db.redis_client()
        if redis is None:
            return None
        cache_key = f"ric:cache:graph:{public_id}:{seq}:{depth}:{node_cap}"
        cached = redis.get(cache_key)
        if cached:
            return json.loads(cached.decode("utf-8") if isinstance(cached, bytes) else cached)
    except Exception as exc:
        logger.debug("Redis graph cache read skipped (%s)", exc)
    return None


def set_cached_graph_dict(
    public_id: str,
    seq: int,
    depth: int,
    data: dict[str, Any],
    node_cap: int = 200,
    ttl: int = 3600,
) -> None:
    """Store built Cytoscape graph payload in Redis cache."""
    try:
        from app.repositories import db
        redis = db.redis_client()
        if redis is None:
            return
        cache_key = f"ric:cache:graph:{public_id}:{seq}:{depth}:{node_cap}"
        redis.setex(cache_key, ttl, json.dumps(data))
    except Exception as exc:
        logger.debug("Redis graph cache write skipped (%s)", exc)
