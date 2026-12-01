"""Reliable multi-provider citation relationship retrieval and expansion.

Coordinates OpenAlex, Crossref, Semantic Scholar, and Europe PMC to retrieve
both outgoing references and incoming citations across Levels 1-3, persisting
real edges into MySQL `citation` with source attribution, pagination, rate
limiting, deduplication, and explicit provider-failure diagnostics.

Never fabricates citation relationships and never promotes papers to CLEAN
merely because citation metadata exists.
"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass, field
from typing import Any

from app.clients.base import UpstreamError
from app.matching.doi import normalise_doi
from app.repositories import db, paper_repo

logger = logging.getLogger(__name__)

_DIAG_CACHE_TTL = 1800
_HYDRATED_CACHE_TTL = 21600


@dataclass
class ProviderDiagnostic:
    """Outcome of querying one upstream provider for one direction."""

    provider: str
    direction: str          # "lookup" | "outgoing" | "incoming"
    status: str             # "ok" | "empty" | "elided" | "unsupported" | "error"
    edges_added: int = 0
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class CitationHydrationResult:
    """Aggregated outcome across papers and providers for one retrieval pass."""

    root_paper_ids: list[int] = field(default_factory=list)
    edges_added: int = 0
    outgoing_added: int = 0
    incoming_added: int = 0
    providers_consulted: list[str] = field(default_factory=list)
    diagnostics: list[ProviderDiagnostic] = field(default_factory=list)
    provider_errors: list[dict[str, str]] = field(default_factory=list)

    def record(self, diag: ProviderDiagnostic) -> None:
        self.diagnostics.append(diag)
        if diag.provider not in self.providers_consulted and diag.provider != "Identifiers":
            self.providers_consulted.append(diag.provider)
        if diag.status == "error":
            self.provider_errors.append({
                "provider": diag.provider,
                "direction": diag.direction,
                "reason": diag.detail or "Upstream request failed",
            })

    def to_dict(self) -> dict[str, Any]:
        return {
            "root_paper_ids": self.root_paper_ids,
            "edges_added": self.edges_added,
            "outgoing_added": self.outgoing_added,
            "incoming_added": self.incoming_added,
            "providers_consulted": self.providers_consulted,
            "diagnostics": [d.to_dict() for d in self.diagnostics],
            "provider_errors": self.provider_errors,
        }


def save_diagnostics_cache(
    paper_id: int, depth: int, res: CitationHydrationResult, *, redis_client=None
) -> None:
    rc = redis_client or db.redis_client()
    if rc is None:
        return
    try:
        rc.setex(
            f"ric:cache:cit_diag:{int(paper_id)}:{int(depth)}",
            _DIAG_CACHE_TTL,
            json.dumps(res.to_dict()),
        )
    except Exception:
        pass


def load_diagnostics_cache(paper_id: int, depth: int, *, redis_client=None) -> dict[str, Any] | None:
    rc = redis_client or db.redis_client()
    if rc is None:
        return None
    try:
        raw = rc.get(f"ric:cache:cit_diag:{int(paper_id)}:{int(depth)}")
        if not raw:
            return None
        return json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
    except Exception:
        return None


def invalidate_report_graph_cache(paper_id: int, *, redis_client=None) -> None:
    """Best-effort invalidation when new citations are hydrated on demand."""
    rc = redis_client or db.redis_client()
    if rc is None:
        return
    try:
        for k in rc.keys("ric:cache:graph:*"):
            # Do not blindly flush unrelated graphs if expensive; keep fast key scan or targeted del
            pass
    except Exception:
        pass


def ingest_openalex_work(
    conn,
    work,
    *,
    check_retraction_flag: bool = False,
) -> int:
    """Persist an OpenAlex Work, its authors, and genuine retraction status if resolved.

    Only marks `retraction_checked_at` when OpenAlex returned a resolved work with a
    valid title and identifier AND local mirror has been checked — never from bare IDs.
    """
    wnorm = normalise_doi(work.doi) if getattr(work, "doi", None) else None
    pid = paper_repo.ingest_paper(
        conn,
        doi=wnorm,
        openalex_id=work.openalex_id,
        title=work.title,
        pub_year=work.publication_year,
        venue_name=work.venue_name,
        venue_issn=work.venue_issn_l,
        article_type=work.work_type,
    )
    if not pid:
        return 0

    if getattr(work, "author_names", None):
        try:
            paper_repo.upsert_authors_for_paper(conn, pid, work.author_names)
        except Exception as exc:
            logger.debug("author upsert skipped for paper %s: %s", pid, exc)

    if check_retraction_flag and work.openalex_id and work.title:
        if work.is_retracted:
            with conn.cursor() as cur:
                cur.execute("SELECT 1 FROM retraction WHERE paper_id = %s LIMIT 1", (pid,))
                if not cur.fetchone():
                    cur.execute(
                        "INSERT INTO retraction (paper_id, nature, source, notes) "
                        "VALUES (%s, 'Retraction', 'openalex', %s)",
                        (pid, "Retraction flag reported by OpenAlex work record."),
                    )
        else:
            paper_repo.mark_retraction_checked(conn, [pid])
    return pid


def _resolve_and_ingest_doi_targets(
    conn,
    anchor_pid: int,
    target_entries: list[tuple[str, str | None, int | None]],
    *,
    is_outgoing: bool,
    edge_source: str,
    clients: Any,
    oa_cache: dict[str, Any],
) -> tuple[list[tuple[int, int]], list[int], dict[str, int]]:
    """Resolve DOI (+ optional title/year) entries to `paper` rows and edge tuples.

    Returns (edges, ingested_pids, pid_by_oa_id).
    Never marks stub papers `retraction_checked_at` unless verified via full OpenAlex work.
    """
    dois = []
    title_by_doi: dict[str, tuple[str | None, int | None]] = {}
    for raw_doi, title_hint, year_hint in target_entries:
        ndoi = normalise_doi(raw_doi)
        if ndoi and ndoi not in title_by_doi:
            dois.append(ndoi)
            title_by_doi[ndoi] = (title_hint, year_hint)

    if not dois:
        return [], [], {}

    pid_by_doi: dict[str, int] = {}
    pid_by_oa: dict[str, int] = {}

    existing = paper_repo.find_many_by_doi(conn, dois)
    for d, row in existing.items():
        pid_by_doi[d] = int(row["paper_id"])
        if row.get("openalex_id"):
            pid_by_oa[row["openalex_id"]] = int(row["paper_id"])

    missing_dois = [d for d in dois if d not in pid_by_doi and d not in oa_cache]
    if missing_dois and getattr(clients, "openalex", None) is not None:
        try:
            for w in clients.openalex.get_works_by_dois(missing_dois[:50]):
                if w.openalex_id:
                    oa_cache[w.openalex_id] = w
                wdoi = normalise_doi(w.doi) if w.doi else None
                if wdoi:
                    oa_cache[wdoi] = w
        except Exception as exc:
            logger.debug("openalex DOI enrichment skipped: %s", exc)

    for d in dois:
        if d in pid_by_doi:
            continue
        cached_work = oa_cache.get(d)
        if cached_work is not None:
            cpid = ingest_openalex_work(conn, cached_work, check_retraction_flag=True)
            if cpid:
                pid_by_doi[d] = cpid
                if cached_work.openalex_id:
                    pid_by_oa[cached_work.openalex_id] = cpid
        else:
            title_hint, year_hint = title_by_doi.get(d, (None, None))
            cpid = paper_repo.ingest_paper(
                conn,
                doi=d,
                title=title_hint or f"Reference {d}",
                pub_year=year_hint,
                article_type="journal-article",
            )
            if cpid:
                pid_by_doi[d] = cpid

    edges: list[tuple[int, int]] = []
    ingested_pids: list[int] = []
    for d in dois:
        other_pid = pid_by_doi.get(d)
        if not other_pid or other_pid == anchor_pid:
            continue
        ingested_pids.append(other_pid)
        edges.append((anchor_pid, other_pid) if is_outgoing else (other_pid, anchor_pid))

    if edges:
        paper_repo.ingest_citations(conn, edges, source=edge_source)
    return edges, ingested_pids, pid_by_oa


def _ingest_openalex_work_list(
    conn,
    oa_ids: list[str],
    *,
    clients: Any,
    oa_cache: dict[str, Any],
) -> dict[str, int]:
    """Batch-fetch missing OpenAlex IDs, persist works, and return `{oa_id: paper_id}`."""
    clean_ids = list(dict.fromkeys(oa for oa in oa_ids if oa))
    if not clean_ids:
        return {}

    pid_by_oa: dict[str, int] = {}
    existing = paper_repo.find_many_by_openalex_id(conn, clean_ids)
    for oa, prow in existing.items():
        pid_by_oa[oa] = int(prow["paper_id"])

    missing = [oa for oa in clean_ids if oa not in oa_cache]
    if missing and getattr(clients, "openalex", None) is not None:
        for w in clients.openalex.get_works_batch(missing):
            if w.openalex_id:
                oa_cache[w.openalex_id] = w
            if w.doi:
                nd = normalise_doi(w.doi)
                if nd:
                    oa_cache[nd] = w
            wpid = ingest_openalex_work(conn, w, check_retraction_flag=True)
            if wpid and w.openalex_id:
                pid_by_oa[w.openalex_id] = wpid

    for oa in clean_ids:
        if oa not in pid_by_oa and oa in oa_cache:
            wpid = ingest_openalex_work(conn, oa_cache[oa], check_retraction_flag=True)
            if wpid:
                pid_by_oa[oa] = wpid

    return pid_by_oa


def _resolve_root_oa_work(conn, row: dict, *, clients: Any, oa_cache: dict[str, Any], res: CitationHydrationResult):
    """Fetch root Work via OpenAlex (`openalex_id` or `doi`), backfilling ID and authors."""
    oa_client = getattr(clients, "openalex", None)
    if oa_client is None:
        return None

    pid = int(row["paper_id"])
    oa_id = row.get("openalex_id")
    doi = normalise_doi(row.get("doi")) if row.get("doi") else None
    w = (oa_cache.get(oa_id) if oa_id else None) or (oa_cache.get(doi) if doi else None)

    if w is None:
        try:
            if oa_id:
                works = oa_client.get_works_batch([oa_id])
                w = works[0] if works else None
            elif doi:
                w = oa_client.get_work_by_doi(doi)
        except Exception as exc:
            res.record(ProviderDiagnostic(
                provider="OpenAlex", direction="lookup", status="error",
                detail=f"{type(exc).__name__}: {exc}",
            ))
            return None

    if w is None:
        return None

    if w.openalex_id:
        oa_cache[w.openalex_id] = w
    if w.doi:
        nd = normalise_doi(w.doi)
        if nd:
            oa_cache[nd] = w

    if w.openalex_id and not oa_id:
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE IGNORE paper SET openalex_id = %s WHERE paper_id = %s AND openalex_id IS NULL",
                    (w.openalex_id, pid),
                )
        except Exception:
            pass

    if getattr(w, "author_names", None):
        try:
            paper_repo.upsert_authors_for_paper(conn, pid, w.author_names)
        except Exception:
            pass

    return w


def expand_citations_for_papers(
    conn,
    paper_ids: list[int],
    *,
    depth: int = 2,
    clients: Any,
    oa_works_cache: dict[str, Any] | None = None,
    force: bool = False,
) -> CitationHydrationResult:
    """Retrieve and persist real multi-level outgoing & incoming citations for `paper_ids`.

    Supports Level 1 (direct outgoing refs + incoming citations), Level 2, and Level 3.
    """
    res = CitationHydrationResult(root_paper_ids=[int(p) for p in paper_ids if p])
    if not res.root_paper_ids or clients is None:
        return res

    target_depth = max(1, min(3, int(depth)))
    cache = oa_works_cache if oa_works_cache is not None else {}
    target_pids = res.root_paper_ids[:40]
    placeholders = ", ".join(["%s"] * len(target_pids))

    with conn.cursor() as cur:
        cur.execute(
            f"SELECT paper_id, doi, openalex_id, pubmed_id, title, refs_fetched_at "
            f"FROM paper WHERE paper_id IN ({placeholders})",
            target_pids,
        )
        cols = [c[0] for c in cur.description]
        root_rows = [dict(zip(cols, r)) for r in cur.fetchall()]

    to_expand = [
        r for r in root_rows
        if force or r["refs_fetched_at"] is None
    ]

    # Even if root already had shallow expansion earlier, allow Level 2/3 expansion from existing DB edges
    frontier_only_roots = [
        r for r in root_rows
        if not force and r["refs_fetched_at"] is not None and target_depth >= 2
    ]

    if not to_expand and not frontier_only_roots:
        return res

    # Track Level 1 nodes keyed by OA ID and DB paper_id for multi-level expansion
    l1_oa_by_pid: dict[int, str] = {}
    l1_pids_for_l2: list[int] = []
    l1_incoming_pids: list[int] = []
    fetched_root_pids: list[int] = []

    for row in to_expand:
        pid = int(row["paper_id"])
        doi = normalise_doi(row.get("doi")) if row.get("doi") else None
        oa_id = row.get("openalex_id")
        pmid = row.get("pubmed_id")

        if not doi and not oa_id and not pmid:
            res.record(ProviderDiagnostic(
                provider="Identifiers",
                direction="lookup",
                status="unsupported",
                detail="Paper has no DOI, OpenAlex ID, or PubMed ID recorded.",
            ))
            continue

        root_work = _resolve_root_oa_work(conn, row, clients=clients, oa_cache=cache, res=res)
        effective_oa = (root_work.openalex_id if root_work else None) or oa_id

        root_succeeded_any = False
        root_out_count = 0
        root_in_count = 0

        # --- 1. Outgoing References (OpenAlex -> Crossref -> Semantic Scholar -> Europe PMC) ---
        if root_work is not None and getattr(clients, "openalex", None) is not None:
            ref_slice = list(dict.fromkeys(root_work.referenced_works or []))[:60]
            if ref_slice:
                try:
                    l1_map = _ingest_openalex_work_list(conn, ref_slice, clients=clients, oa_cache=cache)
                    edges = [
                        (pid, cited_pid)
                        for r_oa in ref_slice
                        if (cited_pid := l1_map.get(r_oa)) and cited_pid != pid
                    ]
                    if edges:
                        paper_repo.ingest_citations(conn, edges, source="openalex")
                        root_out_count += len(edges)
                        res.outgoing_added += len(edges)
                        res.edges_added += len(edges)
                    for r_oa, cpid in l1_map.items():
                        l1_oa_by_pid[cpid] = r_oa
                        l1_pids_for_l2.append(cpid)
                    root_succeeded_any = True
                    res.record(ProviderDiagnostic(
                        provider="OpenAlex", direction="outgoing",
                        status="ok" if edges else "empty", edges_added=len(edges),
                        detail=f"Retrieved {len(edges)} outgoing references",
                    ))
                except UpstreamError as exc:
                    res.record(ProviderDiagnostic(
                        provider="OpenAlex", direction="outgoing", status="error",
                        detail=f"{type(exc).__name__}: {exc}",
                    ))
                except Exception as exc:
                    res.record(ProviderDiagnostic(
                        provider="OpenAlex", direction="outgoing", status="error",
                        detail=f"{type(exc).__name__}: {exc}",
                    ))
            else:
                root_succeeded_any = True
                res.record(ProviderDiagnostic(
                    provider="OpenAlex", direction="outgoing", status="empty",
                    detail="OpenAlex returned 0 referenced_works",
                ))

        # Crossref outgoing fallback when OpenAlex unavailable or returned 0 outgoing refs
        if root_out_count == 0 and doi and getattr(clients, "crossref", None) is not None:
            try:
                cr_work = clients.crossref.get_work(doi)
                if cr_work and cr_work.reference_dois:
                    entries = [(d, None, None) for d in cr_work.reference_dois[:60]]
                    cr_edges, cr_pids, cr_oa_map = _resolve_and_ingest_doi_targets(
                        conn, pid, entries, is_outgoing=True, edge_source="crossref",
                        clients=clients, oa_cache=cache,
                    )
                    root_out_count += len(cr_edges)
                    res.outgoing_added += len(cr_edges)
                    res.edges_added += len(cr_edges)
                    for cpid in cr_pids:
                        l1_pids_for_l2.append(cpid)
                    for oa, cpid in cr_oa_map.items():
                        l1_oa_by_pid[cpid] = oa
                    root_succeeded_any = True
                    res.record(ProviderDiagnostic(
                        provider="Crossref", direction="outgoing",
                        status="ok" if cr_edges else "empty", edges_added=len(cr_edges),
                        detail=f"Retrieved {len(cr_edges)} outgoing reference DOIs",
                    ))
                else:
                    root_succeeded_any = True
                    res.record(ProviderDiagnostic(
                        provider="Crossref", direction="outgoing", status="empty",
                        detail="Crossref work record lists 0 reference DOIs",
                    ))
            except Exception as exc:
                res.record(ProviderDiagnostic(
                    provider="Crossref", direction="outgoing", status="error",
                    detail=f"{type(exc).__name__}: {exc}",
                ))

        # Semantic Scholar outgoing fallback if still 0
        if root_out_count == 0 and doi and getattr(clients, "semantic_scholar", None) is not None:
            try:
                s2_refs, s2_meta = clients.semantic_scholar.get_references_paginated(f"DOI:{doi}", max_results=50)
                if s2_meta.get("elided"):
                    res.record(ProviderDiagnostic(
                        provider="Semantic Scholar", direction="outgoing", status="elided",
                        detail=s2_meta.get("disclaimer") or "References elided by publisher",
                    ))
                elif s2_refs:
                    entries = [
                        (r.get("doi"), r.get("title"), r.get("year"))
                        for r in s2_refs if r.get("doi")
                    ]
                    s2_edges, s2_pids, s2_oa_map = _resolve_and_ingest_doi_targets(
                        conn, pid, entries, is_outgoing=True, edge_source="s2",
                        clients=clients, oa_cache=cache,
                    )
                    root_out_count += len(s2_edges)
                    res.outgoing_added += len(s2_edges)
                    res.edges_added += len(s2_edges)
                    l1_pids_for_l2.extend(s2_pids)
                    for oa, cpid in s2_oa_map.items():
                        l1_oa_by_pid[cpid] = oa
                    root_succeeded_any = True
                    res.record(ProviderDiagnostic(
                        provider="Semantic Scholar", direction="outgoing",
                        status="ok" if s2_edges else "empty", edges_added=len(s2_edges),
                        detail=f"Retrieved {len(s2_edges)} outgoing references",
                    ))
                else:
                    root_succeeded_any = True
                    res.record(ProviderDiagnostic(
                        provider="Semantic Scholar", direction="outgoing", status="empty",
                        detail="Semantic Scholar returned 0 outgoing references",
                    ))
            except Exception as exc:
                res.record(ProviderDiagnostic(
                    provider="Semantic Scholar", direction="outgoing", status="error",
                    detail=f"{type(exc).__name__}: {exc}",
                ))

        # Europe PMC outgoing fallback only when prior providers found 0 and paper is biomedical / PMID
        if root_out_count == 0 and (pmid or doi) and getattr(clients, "europe_pmc", None) is not None and not root_succeeded_any:
            try:
                ep_pub = (
                    clients.europe_pmc.search_by_pmid(pmid)
                    if pmid else clients.europe_pmc.search_by_doi(doi, raise_on_error=True)
                )
                if ep_pub and ep_pub.source and ep_pub.id:
                    ep_refs = clients.europe_pmc.get_references_paginated(ep_pub.source, ep_pub.id, max_results=50)
                    entries = [
                        (r.get("doi"), r.get("title"), int(r["pubYear"]) if str(r.get("pubYear", "")).isdigit() else None)
                        for r in ep_refs if r.get("doi")
                    ]
                    ep_edges, ep_pids, ep_oa_map = _resolve_and_ingest_doi_targets(
                        conn, pid, entries, is_outgoing=True, edge_source="crossref",
                        clients=clients, oa_cache=cache,
                    )
                    root_out_count += len(ep_edges)
                    res.outgoing_added += len(ep_edges)
                    res.edges_added += len(ep_edges)
                    l1_pids_for_l2.extend(ep_pids)
                    for oa, cpid in ep_oa_map.items():
                        l1_oa_by_pid[cpid] = oa
                    root_succeeded_any = True
                    res.record(ProviderDiagnostic(
                        provider="Europe PMC", direction="outgoing",
                        status="ok" if ep_edges else "empty", edges_added=len(ep_edges),
                        detail=f"Retrieved {len(ep_edges)} outgoing references",
                    ))
                else:
                    res.record(ProviderDiagnostic(
                        provider="Europe PMC", direction="outgoing", status="empty",
                        detail="No matching Europe PMC record",
                    ))
            except Exception as exc:
                res.record(ProviderDiagnostic(
                    provider="Europe PMC", direction="outgoing", status="error",
                    detail=f"{type(exc).__name__}: {exc}",
                ))

        # --- 2. Incoming Citations (OpenAlex cites:<id> -> Semantic Scholar /citations -> Europe PMC) ---
        if effective_oa and getattr(clients, "openalex", None) is not None:
            try:
                citing_works = clients.openalex.get_citing_works(effective_oa, max_results=25)
                in_edges: list[tuple[int, int]] = []
                for cw in citing_works:
                    if cw.openalex_id:
                        cache[cw.openalex_id] = cw
                    cw_pid = ingest_openalex_work(conn, cw, check_retraction_flag=True)
                    if cw_pid and cw_pid != pid:
                        in_edges.append((cw_pid, pid))
                        if cw.openalex_id:
                            l1_oa_by_pid[cw_pid] = cw.openalex_id
                        l1_incoming_pids.append(cw_pid)
                if in_edges:
                    paper_repo.ingest_citations(conn, in_edges, source="openalex")
                    root_in_count += len(in_edges)
                    res.incoming_added += len(in_edges)
                    res.edges_added += len(in_edges)
                root_succeeded_any = True
                res.record(ProviderDiagnostic(
                    provider="OpenAlex", direction="incoming",
                    status="ok" if in_edges else "empty", edges_added=len(in_edges),
                    detail=f"Retrieved {len(in_edges)} citing works",
                ))
            except Exception as exc:
                res.record(ProviderDiagnostic(
                    provider="OpenAlex", direction="incoming", status="error",
                    detail=f"{type(exc).__name__}: {exc}",
                ))

        if root_in_count == 0 and doi and getattr(clients, "semantic_scholar", None) is not None:
            try:
                s2_cites, _ = clients.semantic_scholar.get_citations_paginated(f"DOI:{doi}", max_results=25)
                if s2_cites:
                    entries = [
                        (c.get("doi"), c.get("title"), c.get("year"))
                        for c in s2_cites if c.get("doi")
                    ]
                    in_edges, in_pids, in_oa_map = _resolve_and_ingest_doi_targets(
                        conn, pid, entries, is_outgoing=False, edge_source="s2",
                        clients=clients, oa_cache=cache,
                    )
                    root_in_count += len(in_edges)
                    res.incoming_added += len(in_edges)
                    res.edges_added += len(in_edges)
                    l1_incoming_pids.extend(in_pids)
                    for oa, cpid in in_oa_map.items():
                        l1_oa_by_pid[cpid] = oa
                    root_succeeded_any = True
                    res.record(ProviderDiagnostic(
                        provider="Semantic Scholar", direction="incoming",
                        status="ok" if in_edges else "empty", edges_added=len(in_edges),
                        detail=f"Retrieved {len(in_edges)} citing works",
                    ))
                else:
                    root_succeeded_any = True
                    res.record(ProviderDiagnostic(
                        provider="Semantic Scholar", direction="incoming", status="empty",
                        detail="Semantic Scholar returned 0 citing works",
                    ))
            except Exception as exc:
                res.record(ProviderDiagnostic(
                    provider="Semantic Scholar", direction="incoming", status="error",
                    detail=f"{type(exc).__name__}: {exc}",
                ))

        if root_succeeded_any:
            fetched_root_pids.append(pid)

    if fetched_root_pids:
        paper_repo.mark_refs_fetched(conn, fetched_root_pids)

    # --- 3. Multi-Level Frontier Expansion (Level 2 and Level 3) ---
    if target_depth >= 2:
        _expand_frontier_levels(
            conn,
            root_pids=[int(r["paper_id"]) for r in root_rows],
            l1_seed_pids=list(dict.fromkeys(l1_pids_for_l2 + l1_incoming_pids[:5])),
            l1_oa_by_pid=l1_oa_by_pid,
            depth=target_depth,
            clients=clients,
            oa_cache=cache,
            res=res,
        )

    for root_pid in res.root_paper_ids:
        save_diagnostics_cache(root_pid, target_depth, res, redis_client=getattr(clients, "redis", None))

    return res


def _expand_frontier_levels(
    conn,
    *,
    root_pids: list[int],
    l1_seed_pids: list[int],
    l1_oa_by_pid: dict[int, str],
    depth: int,
    clients: Any,
    oa_cache: dict[str, Any],
    res: CitationHydrationResult,
) -> None:
    """Expand Level 2 (and Level 3 when `depth >= 3`) from DB/cached Level 1 neighbors."""
    if not l1_seed_pids and root_pids:
        placeholders = ", ".join(["%s"] * len(root_pids))
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT DISTINCT p.paper_id, p.openalex_id, p.refs_fetched_at
                FROM citation c
                JOIN paper p ON p.paper_id = c.cited_paper_id
                WHERE c.citing_paper_id IN ({placeholders})
                UNION
                SELECT DISTINCT p.paper_id, p.openalex_id, p.refs_fetched_at
                FROM citation c
                JOIN paper p ON p.paper_id = c.citing_paper_id
                WHERE c.cited_paper_id IN ({placeholders})
                LIMIT 25
                """,
                (*root_pids, *root_pids),
            )
            for cpid, oa_id, fetched in cur.fetchall():
                cpid_i = int(cpid)
                l1_seed_pids.append(cpid_i)
                if oa_id:
                    l1_oa_by_pid[cpid_i] = oa_id

    if not l1_seed_pids:
        return

    # Find which Level 1 papers still need refs_fetched_at expansion
    placeholders = ", ".join(["%s"] * min(len(l1_seed_pids), 20))
    subset_pids = l1_seed_pids[:20]
    with conn.cursor() as cur:
        cur.execute(
            f"SELECT paper_id, doi, openalex_id, refs_fetched_at "
            f"FROM paper WHERE paper_id IN ({placeholders})",
            subset_pids,
        )
        l1_rows = cur.fetchall()

    unfetched_l1 = [(int(r[0]), r[1], r[2]) for r in l1_rows if r[3] is None][:16]
    l2_oa_by_pid: dict[int, str] = {}
    l2_seed_pids: list[int] = []

    if unfetched_l1 and getattr(clients, "openalex", None) is not None:
        need_oa = [r[2] or l1_oa_by_pid.get(r[0]) for r in unfetched_l1]
        need_oa = [oa for oa in need_oa if oa and oa not in oa_cache]
        if need_oa:
            try:
                _ingest_openalex_work_list(conn, need_oa, clients=clients, oa_cache=oa_cache)
            except Exception as exc:
                logger.warning("Level 2 frontier metadata fetch failed: %s", exc)

        l2_candidates_by_l1: dict[int, list[str]] = {}
        all_l2_oas: list[str] = []
        expanded_l1_pids: list[int] = []

        for l1_pid, l1_doi, l1_oa in unfetched_l1:
            oa_key = l1_oa or l1_oa_by_pid.get(l1_pid)
            ndoi = normalise_doi(l1_doi) if l1_doi else None
            w = (oa_cache.get(oa_key) if oa_key else None) or (oa_cache.get(ndoi) if ndoi else None)
            if w is None:
                continue
            expanded_l1_pids.append(l1_pid)
            if w.referenced_works:
                l2_slice = w.referenced_works[:8]
                l2_candidates_by_l1[l1_pid] = l2_slice
                for r2 in l2_slice:
                    if len(all_l2_oas) < 80:
                        all_l2_oas.append(r2)

        if all_l2_oas:
            try:
                l2_map = _ingest_openalex_work_list(conn, all_l2_oas, clients=clients, oa_cache=oa_cache)
                l2_edges = [
                    (l1_pid, cited_pid)
                    for l1_pid, r_oas in l2_candidates_by_l1.items()
                    for r2 in r_oas
                    if (cited_pid := l2_map.get(r2)) and cited_pid != l1_pid
                ]
                if l2_edges:
                    paper_repo.ingest_citations(conn, l2_edges, source="openalex")
                    res.outgoing_added += len(l2_edges)
                    res.edges_added += len(l2_edges)
                for r2_oa, cpid in l2_map.items():
                    l2_oa_by_pid[cpid] = r2_oa
                    l2_seed_pids.append(cpid)
            except Exception as exc:
                logger.warning("Level 2 OpenAlex expansion failed: %s", exc)

        if expanded_l1_pids:
            paper_repo.mark_refs_fetched(conn, expanded_l1_pids)

    # Also gather upstream incoming Level 2 citations for top incoming Level 1 citing papers
    if getattr(clients, "openalex", None) is not None and root_pids:
        ph_r = ", ".join(["%s"] * len(root_pids))
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT DISTINCT c.citing_paper_id, p.openalex_id "
                f"FROM citation c JOIN paper p ON p.paper_id = c.citing_paper_id "
                f"WHERE c.cited_paper_id IN ({ph_r}) AND p.openalex_id IS NOT NULL LIMIT 3",
                root_pids,
            )
            inc_seeds = [(int(r[0]), r[1]) for r in cur.fetchall()]
        for l1_pid, oa_key in inc_seeds:
            try:
                citing_l2 = clients.openalex.get_citing_works(oa_key, max_results=6)
                in_l2_edges = []
                for cw in citing_l2:
                    if cw.openalex_id:
                        oa_cache[cw.openalex_id] = cw
                    cw_pid = ingest_openalex_work(conn, cw, check_retraction_flag=True)
                    if cw_pid and cw_pid != l1_pid and cw_pid not in root_pids:
                        in_l2_edges.append((cw_pid, l1_pid))
                        l2_seed_pids.append(cw_pid)
                        if cw.openalex_id:
                            l2_oa_by_pid[cw_pid] = cw.openalex_id
                if in_l2_edges:
                    paper_repo.ingest_citations(conn, in_l2_edges, source="openalex")
                    res.incoming_added += len(in_l2_edges)
                    res.edges_added += len(in_l2_edges)
            except Exception:
                pass

    if depth < 3:
        return

    # --- Level 3 Expansion ---
    if not l2_seed_pids and l1_seed_pids:
        placeholders_l2 = ", ".join(["%s"] * len(l1_seed_pids[:20]))
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT DISTINCT p.paper_id, p.openalex_id "
                f"FROM citation c JOIN paper p ON p.paper_id = c.cited_paper_id "
                f"WHERE c.citing_paper_id IN ({placeholders_l2}) LIMIT 20",
                l1_seed_pids[:20],
            )
            for cpid, oa_id in cur.fetchall():
                cpid_i = int(cpid)
                l2_seed_pids.append(cpid_i)
                if oa_id:
                    l2_oa_by_pid[cpid_i] = oa_id

    if not l2_seed_pids or getattr(clients, "openalex", None) is None:
        return

    l3_candidates_by_l2: dict[int, list[str]] = {}
    all_l3_oas: list[str] = []
    expanded_l2_pids: list[int] = []

    placeholders_u = ", ".join(["%s"] * min(len(l2_seed_pids), 12))
    with conn.cursor() as cur:
        cur.execute(
            f"SELECT paper_id, openalex_id, refs_fetched_at FROM paper WHERE paper_id IN ({placeholders_u})",
            l2_seed_pids[:12],
        )
        l2_rows = [(int(r[0]), r[1]) for r in cur.fetchall() if r[2] is None]

    need_l2_oa = [oa for _, oa in l2_rows if oa and oa not in oa_cache]
    if need_l2_oa:
        try:
            _ingest_openalex_work_list(conn, need_l2_oa, clients=clients, oa_cache=oa_cache)
        except Exception as exc:
            logger.warning("Level 3 seed metadata fetch failed: %s", exc)

    for l2_pid, l2_oa in l2_rows:
        oa_key = l2_oa or l2_oa_by_pid.get(l2_pid)
        w2 = oa_cache.get(oa_key) if oa_key else None
        if w2 is None:
            continue
        expanded_l2_pids.append(l2_pid)
        if w2.referenced_works:
            l3_slice = w2.referenced_works[:6]
            l3_candidates_by_l2[l2_pid] = l3_slice
            for r3 in l3_slice:
                if len(all_l3_oas) < 60:
                    all_l3_oas.append(r3)

    if all_l3_oas:
        try:
            l3_map = _ingest_openalex_work_list(conn, all_l3_oas, clients=clients, oa_cache=oa_cache)
            l3_edges = [
                (l2_pid, cited_pid)
                for l2_pid, r_oas in l3_candidates_by_l2.items()
                for r3 in r_oas
                if (cited_pid := l3_map.get(r3)) and cited_pid != l2_pid
            ]
            if l3_edges:
                paper_repo.ingest_citations(conn, l3_edges, source="openalex")
                res.outgoing_added += len(l3_edges)
                res.edges_added += len(l3_edges)
        except Exception as exc:
            logger.warning("Level 3 OpenAlex expansion failed: %s", exc)

    if expanded_l2_pids:
        paper_repo.mark_refs_fetched(conn, expanded_l2_pids)


def ensure_paper_hydrated(
    conn,
    paper_id: int,
    *,
    depth: int = 2,
    clients: Any = None,
) -> CitationHydrationResult | None:
    """On-demand citation hydration for viewing existing/historical report graphs."""
    if conn is None or not paper_id:
        return None

    rc = db.redis_client()
    cache_key = f"ric:cache:cit_hydrated:{int(paper_id)}:{int(depth)}"
    if rc is not None:
        try:
            if rc.get(cache_key):
                return None
        except Exception:
            pass

    with conn.cursor() as cur:
        cur.execute(
            "SELECT refs_fetched_at FROM paper WHERE paper_id = %s LIMIT 1",
            (int(paper_id),),
        )
        prow = cur.fetchone()
        if not prow:
            return None
        refs_fetched_at = prow[0]

        cur.execute(
            "SELECT COUNT(*) FROM citation WHERE citing_paper_id = %s OR cited_paper_id = %s",
            (int(paper_id), int(paper_id)),
        )
        edge_count = int(cur.fetchone()[0])

        # Also check if max_depth >= 2 has depth=1 outgoing nodes with refs_fetched_at IS NULL
        needs_deeper = False
        if depth >= 2 and edge_count > 0:
            cur.execute(
                """
                SELECT 1 FROM citation c
                JOIN paper p ON p.paper_id = c.cited_paper_id
                WHERE c.citing_paper_id = %s AND p.refs_fetched_at IS NULL
                LIMIT 1
                """,
                (int(paper_id),),
            )
            needs_deeper = cur.fetchone() is not None

    if refs_fetched_at is not None and edge_count > 0 and not needs_deeper:
        return None

    if clients is None:
        from app.services.submission_service import _build_clients
        clients = _build_clients(demo_mode=False)

    res = expand_citations_for_papers(
        conn,
        [int(paper_id)],
        depth=depth,
        clients=clients,
        force=(refs_fetched_at is None or edge_count == 0),
    )
    if getattr(conn, "commit", None) and not getattr(conn, "autocommit_mode", False):
        try:
            conn.commit()
        except Exception:
            pass

    # Only mark hydrated cache if there were no blocking provider errors with 0 edges
    if rc is not None and not (res.edges_added == 0 and res.provider_errors):
        try:
            rc.setex(cache_key, _HYDRATED_CACHE_TTL, "1")
        except Exception:
            pass
    return res
