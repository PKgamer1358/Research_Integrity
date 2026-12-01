"""SQL for resolving references to papers.

Per docs/04 §3 the only place these queries live.

Everything here is LOCAL and costs zero API credits, which is what makes
docs/03 §4.2 rule 3 ("always check local DB first") and DEMO_MODE both
achievable: a node already in `paper` needs no network at all.
"""

from __future__ import annotations

import re


def _rows(cur) -> list[dict]:
    columns = [c[0] for c in cur.description]
    return [dict(zip(columns, row)) for row in cur.fetchall()]


_SELECT = """
    SELECT p.paper_id, p.doi, p.openalex_id, p.title, p.pub_year,
           p.is_retracted, p.article_type, p.refs_fetched_at,
           v.name AS venue_name
      FROM paper p
      LEFT JOIN venue v ON v.venue_id = p.venue_id
"""


def find_by_doi(conn, doi: str) -> dict | None:
    """Exact DOI lookup — the hot path, served by uq_paper_doi."""
    with conn.cursor() as cur:
        cur.execute(_SELECT + " WHERE p.doi = %s LIMIT 1", (doi,))
        found = _rows(cur)
    return found[0] if found else None


def ingest_paper(
    conn,
    *,
    doi: str | None = None,
    openalex_id: str | None = None,
    title: str | None = None,
    pub_year: int | None = None,
    venue_name: str | None = None,
    venue_issn: str | None = None,
    article_type: str | None = None,
) -> int:
    """Upsert a paper using sp_ingest_paper and return its paper_id."""
    from app.matching.matcher import canonical_venue_name

    clean_venue = canonical_venue_name(venue_name)[:512] if venue_name else None
    clean_venue = clean_venue or None
    with conn.cursor() as cur:
        cur.execute(
            "CALL sp_ingest_paper(%s, %s, %s, %s, %s, %s, %s, @paper_id)",
            (
                doi,
                openalex_id,
                title[:1000] if title else None,
                pub_year,
                clean_venue,
                venue_issn[:9] if venue_issn else None,
                article_type[:64] if article_type else None,
            ),
        )
        cur.execute("SELECT @paper_id")
        row = cur.fetchone()
        return int(row[0]) if row and row[0] is not None else 0


def find_many_by_doi(conn, dois: list[str]) -> dict[str, dict]:
    """Batch DOI lookup, keyed by DOI.

    One query for a whole submission rather than one per reference: a
    300-reference paste would otherwise fire 300 round trips before any
    matching work began.
    """
    if not dois:
        return {}
    placeholders = ", ".join(["%s"] * len(dois))
    with conn.cursor() as cur:
        cur.execute(_SELECT + f" WHERE p.doi IN ({placeholders})", dois)
        return {row["doi"]: row for row in _rows(cur) if row.get("doi")}


def find_many_by_openalex_id(conn, oa_ids: list[str]) -> dict[str, dict]:
    """Batch OpenAlex ID lookup, keyed by openalex_id."""
    clean = [o for o in oa_ids if o]
    if not clean:
        return {}
    placeholders = ", ".join(["%s"] * len(clean))
    with conn.cursor() as cur:
        cur.execute(_SELECT + f" WHERE p.openalex_id IN ({placeholders})", clean)
        return {row["openalex_id"]: row for row in _rows(cur) if row.get("openalex_id")}


def ingest_citations(
    conn,
    edges: list[tuple[int, int]],
    *,
    source: str = "openalex",
) -> int:
    """Persist directed citation edges (citing_paper_id -> cited_paper_id)."""
    clean_edges = [
        (int(citing), int(cited), source)
        for citing, cited in edges
        if citing and cited and int(citing) != int(cited)
    ]
    if not clean_edges:
        return 0
    with conn.cursor() as cur:
        cur.executemany(
            "INSERT IGNORE INTO citation (citing_paper_id, cited_paper_id, source) "
            "VALUES (%s, %s, %s)",
            clean_edges,
        )
        return cur.rowcount


def mark_refs_fetched(conn, paper_ids: list[int]) -> None:
    """Mark papers whose outgoing reference lists were explicitly fetched upstream."""
    clean = list({int(pid) for pid in paper_ids if pid})
    if not clean:
        return
    placeholders = ", ".join(["%s"] * len(clean))
    with conn.cursor() as cur:
        cur.execute(
            f"UPDATE paper SET refs_fetched_at = NOW() WHERE paper_id IN ({placeholders})",
            clean,
        )


def mark_retraction_checked(conn, paper_ids: list[int]) -> None:
    """Record that retraction verification ran for these paper records."""
    clean = list({int(pid) for pid in paper_ids if pid})
    if not clean:
        return
    placeholders = ", ".join(["%s"] * len(clean))
    with conn.cursor() as cur:
        cur.execute(
            f"UPDATE paper SET retraction_checked_at = NOW() WHERE paper_id IN ({placeholders})",
            clean,
        )


def upsert_authors_for_paper(conn, paper_id: int, author_names: list[str]) -> None:
    """Persist ordered canonicalized authors for a paper if no authorship rows exist."""
    from app.matching.matcher import canonical_author_name
    from app.repositories import retraction_repo

    clean_names = [
        canonical_author_name(a)[:255]
        for a in (author_names or [])
        if a and canonical_author_name(a)
    ]
    if not paper_id or not clean_names:
        return
    with conn.cursor() as cur:
        cur.execute("SELECT 1 FROM authorship WHERE paper_id = %s LIMIT 1", (paper_id,))
        if cur.fetchone():
            return
    unique_ordered = list(dict.fromkeys(clean_names))[:20]
    author_ids = retraction_repo.upsert_authors(conn, unique_ordered)
    triples = [
        (paper_id, author_ids[name], idx)
        for idx, name in enumerate(unique_ordered, start=1)
        if name in author_ids
    ]
    retraction_repo.link_authorships(conn, triples)


# MySQL's InnoDB full-text index ignores tokens shorter than
# ft_min_token_size (3 by default) and its stopword list. Stripping them here
# keeps the query from being built around terms the index cannot serve.
_WORD_RE = re.compile(r"[A-Za-z][A-Za-z0-9\-]{2,}")
_FT_STOPWORDS = frozenset({
    "the", "and", "for", "with", "from", "that", "this", "using", "based",
    "into", "over", "under", "between", "their", "there", "which", "study",
    "analysis", "approach", "method", "methods", "results", "new", "via",
})


def search_by_title(conn, title: str, *, limit: int = 8) -> list[dict]:
    """Full-text candidate search on paper.title.

    Uses the ft_paper_title index. docs/05 §5 is explicit about why it exists:
    "pairwise Levenshtein over the whole table does not scale". This returns a
    small candidate set which the caller then scores precisely with rapidfuzz —
    the index narrows, the scorer decides.

    Returns [] when the title yields no indexable terms, which happens for very
    short or wholly stopword titles. That is a legitimate miss resolving to
    UNVERIFIABLE, not an error.
    """
    terms = [
        w for w in _WORD_RE.findall(title or "")
        if w.lower() not in _FT_STOPWORDS
    ][:12]
    if not terms:
        return []

    # NATURAL LANGUAGE MODE rather than BOOLEAN: the terms come from a
    # user-supplied reference string, and boolean mode would treat characters
    # like + - * > < ( ) ~ as operators. The terms are a bound parameter
    # either way, so this is about meaning rather than safety.
    query = " ".join(terms)
    with conn.cursor() as cur:
        cur.execute(
            _SELECT + """
             WHERE MATCH (p.title) AGAINST (%s IN NATURAL LANGUAGE MODE)
             ORDER BY MATCH (p.title) AGAINST (%s IN NATURAL LANGUAGE MODE) DESC
             LIMIT %s
            """,
            (query, query, limit),
        )
        return _rows(cur)


def authors_for_papers(conn, paper_ids: list[int]) -> dict[int, list[str]]:
    """Author surnames per paper, for the author-overlap term in the
    confidence formula (docs/06 §3.2)."""
    if not paper_ids:
        return {}
    placeholders = ", ".join(["%s"] * len(paper_ids))
    with conn.cursor() as cur:
        cur.execute(
            f"""
            SELECT a.display_name, ap.paper_id
              FROM authorship ap
              JOIN author a ON a.author_id = ap.author_id
             WHERE ap.paper_id IN ({placeholders})
             ORDER BY ap.paper_id, ap.author_order
            """,
            paper_ids,
        )
        grouped: dict[int, list[str]] = {}
        for row in _rows(cur):
            grouped.setdefault(row["paper_id"], []).append(row["display_name"])
    return grouped
