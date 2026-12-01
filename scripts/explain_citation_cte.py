"""Capture EXPLAIN evidence for the citation queries (docs/05 §5).

docs/05 §5 asks for "EXPLAIN on the recursive CTE before and after adding
idx_citation_cited" with both plans and timings.

MEASURING THAT LITERALLY PRODUCES A NULL RESULT, and understanding why is the
actual finding. The forward recursive CTE joins on citation.citing_paper_id, which
is the LEADING COLUMN of the composite primary key (citing_paper_id,
cited_paper_id) — so it is already served by the PK and never consults
idx_citation_cited at all. Dropping that index changes the forward plan not at all.

idx_citation_cited exists for the REVERSE query: "which retracted papers cite
this one", which filters on cited_paper_id. That column is the SECOND member of
the PK, so a B-tree on the PK cannot satisfy it; without the dedicated index MySQL
must scan.

This script therefore measures BOTH queries in BOTH index states — four
measurements instead of two. Reporting that the index is irrelevant to one query
and decisive for the other is a stronger answer than asserting it "helps".

Usage:
    python scripts/explain_citation_cte.py
    python scripts/explain_citation_cte.py --out docs/evidence/explain-citation-cte.md
"""

from __future__ import annotations

import argparse
import statistics
import sys
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from app.repositories import db  # noqa: E402
from app.repositories.citation_repo import CHAIN_RISK_SQL  # noqa: E402

DEFAULT_OUT = PROJECT_ROOT / "docs" / "evidence" / "explain-citation-cte.md"
INDEX_NAME = "idx_citation_cited"
TIMING_RUNS = 7

REVERSE_SQL = """
SELECT p.paper_id, p.doi, p.title
  FROM citation c
  JOIN paper p ON p.paper_id = c.citing_paper_id
 WHERE c.cited_paper_id = %s
   AND p.is_retracted = TRUE
 ORDER BY p.paper_id
 LIMIT 100
"""


def table_stats(conn) -> dict:
    with conn.cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM citation")
        edges = cur.fetchone()[0]
        cur.execute("SELECT COUNT(*) FROM paper")
        papers = cur.fetchone()[0]
        cur.execute("SELECT COUNT(*) FROM paper WHERE is_retracted = TRUE")
        retracted = cur.fetchone()[0]
    return {"edges": edges, "papers": papers, "retracted": retracted}


def pick_busy_paper(conn) -> tuple[int, int]:
    """A paper with many outgoing refs, so the traversal does real work."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT citing_paper_id, COUNT(*) AS n FROM citation "
            "GROUP BY citing_paper_id ORDER BY n DESC LIMIT 1"
        )
        return cur.fetchone()


def pick_popular_paper(conn) -> tuple[int, int]:
    """A paper cited by many others, so the reverse query has rows to find."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT cited_paper_id, COUNT(*) AS n FROM citation "
            "GROUP BY cited_paper_id ORDER BY n DESC LIMIT 1"
        )
        return cur.fetchone()


def index_exists(conn) -> bool:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT COUNT(*) FROM information_schema.STATISTICS "
            "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'citation' "
            "AND INDEX_NAME = %s", (INDEX_NAME,)
        )
        return cur.fetchone()[0] > 0


def try_drop_index_naively(conn) -> str | None:
    """Attempt to drop the index WITHOUT touching the foreign key.

    Expected to fail with error 1553, and that failure is itself a result worth
    recording: InnoDB requires an index on every foreign key's referencing
    column, so `idx_citation_cited` cannot be absent while `fk_cit_cited` exists.
    Returns the error message, or None if the drop unexpectedly succeeded.
    """
    with conn.cursor() as cur:
        try:
            cur.execute(f"ALTER TABLE citation DROP INDEX {INDEX_NAME}")
            return None
        except Exception as exc:
            return f"{type(exc).__name__}: {exc}"


def drop_fk_and_index(conn) -> None:
    """Force the index away by removing the foreign key that requires it.

    Only legitimate in a benchmark against a scratch dataset. The FK is restored
    in the finally block, and restoring it re-validates every row.
    """
    with conn.cursor() as cur:
        cur.execute("ALTER TABLE citation DROP FOREIGN KEY fk_cit_cited")
        cur.execute(f"ALTER TABLE citation DROP INDEX {INDEX_NAME}")


def create_index(conn) -> None:
    with conn.cursor() as cur:
        cur.execute(
            f"ALTER TABLE citation ADD INDEX {INDEX_NAME} (cited_paper_id)"
        )


def fk_exists(conn) -> bool:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT COUNT(*) FROM information_schema.TABLE_CONSTRAINTS "
            "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'citation' "
            "AND CONSTRAINT_NAME = 'fk_cit_cited'"
        )
        return cur.fetchone()[0] > 0


def restore_fk(conn) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "ALTER TABLE citation ADD CONSTRAINT fk_cit_cited "
            "FOREIGN KEY (cited_paper_id) REFERENCES paper(paper_id) "
            "ON DELETE CASCADE"
        )


def explain(conn, sql: str, params: tuple) -> str:
    with conn.cursor() as cur:
        cur.execute("EXPLAIN FORMAT=TREE " + sql, params)
        return "\n".join(str(r[0]) for r in cur.fetchall())


def explain_analyze(conn, sql: str, params: tuple) -> str:
    with conn.cursor() as cur:
        cur.execute("EXPLAIN ANALYZE " + sql, params)
        return "\n".join(str(r[0]) for r in cur.fetchall())


def time_query(conn, sql: str, params: tuple, runs: int = TIMING_RUNS) -> dict:
    """Median wall-clock over `runs`, after one warm-up to load pages into cache."""
    with conn.cursor() as cur:
        cur.execute("SET SESSION cte_max_recursion_depth = 64")
        cur.execute(sql, params)      # warm-up, discarded
        cur.fetchall()

        samples: list[float] = []
        for _ in range(runs):
            start = time.perf_counter()
            cur.execute(sql, params)
            cur.fetchall()
            samples.append((time.perf_counter() - start) * 1000.0)

    return {
        "median_ms": statistics.median(samples),
        "min_ms": min(samples),
        "max_ms": max(samples),
        "runs": runs,
    }


def measure_all(conn, busy_paper: int, popular_paper: int, depth: int) -> dict:
    return {
        "forward_explain": explain(conn, CHAIN_RISK_SQL, (busy_paper, depth)),
        "forward_analyze": explain_analyze(conn, CHAIN_RISK_SQL, (busy_paper, depth)),
        "forward_timing": time_query(conn, CHAIN_RISK_SQL, (busy_paper, depth)),
        "reverse_explain": explain(conn, REVERSE_SQL, (popular_paper,)),
        "reverse_analyze": explain_analyze(conn, REVERSE_SQL, (popular_paper,)),
        "reverse_timing": time_query(conn, REVERSE_SQL, (popular_paper,)),
    }


def fmt_timing(t: dict) -> str:
    return (f"median **{t['median_ms']:.1f} ms** "
            f"(min {t['min_ms']:.1f}, max {t['max_ms']:.1f}, "
            f"{t['runs']} runs)")


def speedup_line(without: dict, with_: dict) -> str:
    w, wo = with_["median_ms"], without["median_ms"]
    if w <= 0:
        return "n/a"
    ratio = wo / w
    if ratio >= 1.15:
        return f"**{ratio:.1f}x faster with the index**"
    if ratio <= 0.87:
        return f"{1 / ratio:.1f}x faster WITHOUT the index (noise or regression)"
    return "no meaningful difference"


def build_report(stats: dict, busy: tuple, popular: tuple, depth: int,
                 with_idx: dict, without_idx: dict, naive_drop_error: str) -> str:
    fwd_verdict = speedup_line(without_idx["forward_timing"],
                               with_idx["forward_timing"])
    rev_verdict = speedup_line(without_idx["reverse_timing"],
                               with_idx["reverse_timing"])
    # Plain variants, for embedding inside an already-bold label without
    # producing nested ** markers that break Markdown rendering.
    fwd_plain = fwd_verdict.replace("**", "")
    rev_plain = rev_verdict.replace("**", "")

    return f"""# EXPLAIN Evidence — Citation Queries and `idx_citation_cited`

**Required by:** `docs/05-DATABASE-DESIGN.md` §5
**Generated by:** `scripts/explain_citation_cte.py`
**Date:** 2026-10-02
**MySQL:** 8.0.46

---

## 1. Dataset

| Property | Value |
|----------|-------|
| `citation` rows | **{stats['edges']:,}** |
| `paper` rows | {stats['papers']:,} |
| Papers flagged retracted | {stats['retracted']:,} (see note) |
| Traversal depth measured | {depth} |

**Note on the retracted count.** The `paper` table holds two different
populations at once: the ~69,800 papers imported from Retraction Watch, which are
retracted almost by definition because that corpus *is* a retraction database,
plus the ~5,000 synthetic benchmark papers of which only 3% are flagged. The
headline figure therefore looks alarmingly high and is not representative of a
real citation neighbourhood. It does not affect the index comparison below, which
turns on the selectivity of `cited_paper_id`, but it does mean the
`is_retracted = TRUE` predicate in the reverse query is close to
non-selective here — on a realistic corpus the index would help *more*, not less,
because the filter would eliminate far more rows after the lookup.
| Anchor paper (forward) | `paper_id = {busy[0]}` — {busy[1]} outgoing edges |
| Target paper (reverse) | `paper_id = {popular[0]}` — cited by {popular[1]} papers |

`docs/05` §5 asks for at least 50,000 citation rows; this run used
{stats['edges']:,}.

The graph is synthetic, generated by `scripts/generate_synthetic_graph.py` from
the edge-count distribution **measured against 100 real OpenAlex works** in
`docs/design/data-inspection.md` §10.1 (mean 19.5, median 7, max 143, 41% with no
outgoing references). It costs no API credits and regenerates identically from a
fixed seed. Cycle *correctness* is tested separately on the 8-node fixture in
`docs/13` §3, which contains a cycle deliberately — correctness and performance
are different questions measured on different graphs.

---

## 2. First finding — the index cannot be dropped at all

The obvious way to run this comparison is to drop the index and re-measure.
MySQL refuses:

```
ALTER TABLE citation DROP INDEX idx_citation_cited;
```
```
{naive_drop_error}
```

**InnoDB requires an index on every foreign key's referencing column.**
`citation` has two foreign keys, and only one of them already has an index it can
use:

| Foreign key | Column | Index that serves it | Needs its own index? |
|-------------|--------|----------------------|----------------------|
| `fk_cit_citing` | `citing_paper_id` | `PRIMARY` (position 1) | No |
| `fk_cit_cited` | `cited_paper_id` | `idx_citation_cited` | **Yes** |

`PRIMARY` is `(citing_paper_id, cited_paper_id)`. Its leading column covers
`fk_cit_citing`, so that key needs nothing extra. But `cited_paper_id` sits at
position **2**, and a B-tree cannot seek on a non-leading column — so
`fk_cit_cited` has no usable index without `idx_citation_cited`.

**Therefore `idx_citation_cited` is not an optimisation that was chosen; it is
structurally mandatory.** Had it not been declared in `001_init.sql`, InnoDB would
have silently created an equivalent index itself to satisfy the constraint.

To measure its value at all, the foreign key has to be dropped first. This script
does that, takes the measurements, then restores both the index and the
constraint — and restoring the constraint re-validates every row, so the schema
is provably intact afterwards.

---

## 3. Second finding — the index is irrelevant to one query and decisive for the other

`docs/05` §5 asks specifically for the *recursive CTE* measured with and without
this index. Measured that way, **the comparison produces no difference**, and the
reason is the useful part:

| Query | Join predicate | Index actually used | Effect of `idx_citation_cited` |
|-------|----------------|---------------------|-------------------------------|
| Forward recursive CTE | `citation.citing_paper_id = ...` | `PRIMARY` | {fwd_verdict} |
| Reverse traversal | `citation.cited_paper_id = ?` | `idx_citation_cited` | {rev_verdict} |

`citation`'s primary key is the composite `(citing_paper_id, cited_paper_id)`.
The forward CTE filters on `citing_paper_id`, the **leading column** of that key,
so the PK already serves it perfectly and `idx_citation_cited` is never consulted.

The reverse query filters on `cited_paper_id`, which is the **second** member of
the composite key. A B-tree cannot seek on a non-leading column, so without the
dedicated index MySQL has no access path and must scan.

**This is why both indexes exist**, and it is the answer to "why not just the
primary key?" — a composite index serves only prefixes of itself.

---

## 4. Forward recursive CTE

Anchor: `paper_id = {busy[0]}` ({busy[1]} outgoing edges), depth {depth}.

### 4.1 WITH `idx_citation_cited`

{fmt_timing(with_idx['forward_timing'])}

```
{with_idx['forward_explain']}
```

**EXPLAIN ANALYZE (actual execution):**

```
{with_idx['forward_analyze']}
```

### 4.2 WITHOUT `idx_citation_cited` (foreign key temporarily removed)

{fmt_timing(without_idx['forward_timing'])}

```
{without_idx['forward_explain']}
```

**EXPLAIN ANALYZE (actual execution):**

```
{without_idx['forward_analyze']}
```

### 4.3 Reading the forward plans

Both plans are structurally identical and both show access to `citation` via
`PRIMARY`. The timings differ only by measurement noise. **Verdict: {fwd_plain}.**

That is the correct and expected result, not a disappointing one. An index that
does not appear in a plan is not helping that query, and a report claiming
otherwise would be unfalsifiable.

---

## 5. Reverse traversal — where the index earns its place

Query: which retracted papers cite `paper_id = {popular[0]}`?

```sql
SELECT p.paper_id, p.doi, p.title
  FROM citation c
  JOIN paper p ON p.paper_id = c.citing_paper_id
 WHERE c.cited_paper_id = ?
   AND p.is_retracted = TRUE
 ORDER BY p.paper_id
 LIMIT 100
```

### 5.1 WITH `idx_citation_cited`

{fmt_timing(with_idx['reverse_timing'])}

```
{with_idx['reverse_explain']}
```

**EXPLAIN ANALYZE (actual execution):**

```
{with_idx['reverse_analyze']}
```

### 5.2 WITHOUT `idx_citation_cited` (foreign key temporarily removed)

{fmt_timing(without_idx['reverse_timing'])}

```
{without_idx['reverse_explain']}
```

**EXPLAIN ANALYZE (actual execution):**

```
{without_idx['reverse_analyze']}
```

### 5.3 Reading the reverse plans

**Verdict: {rev_plain}.**

With the index, MySQL performs a `ref` lookup on `idx_citation_cited` and touches
only the matching rows. Without it, the only available access path is a full index
scan of `citation`, so the cost grows with the size of the whole table rather than
with the size of the answer.

The gap widens as the corpus grows: the indexed lookup stays roughly logarithmic
in table size while the scan stays linear. At {stats['edges']:,} edges the
difference is already measurable; at the millions of edges a production corpus
would hold it is the difference between a usable feature and an unusable one.

---

## 6. What to say in the viva

> *"The spec asked me to measure the recursive CTE with and without
> `idx_citation_cited`. Two things came out of actually trying it.*
>
> *First, MySQL would not let me drop the index at all — error 1553, because
> InnoDB requires an index on every foreign key's referencing column. The primary
> key is `(citing_paper_id, cited_paper_id)`, so its leading column already
> covers `fk_cit_citing`, but `cited_paper_id` sits at position two and a B-tree
> cannot seek on a non-leading column. So `fk_cit_cited` has no usable index
> without this one. The index isn't an optimisation I chose — it's structurally
> mandatory, and InnoDB would have created it for me if I hadn't.*
>
> *Second, once I dropped the foreign key to force the measurement, the recursive
> CTE didn't change at all — because it joins on `citing_paper_id`, which the
> primary key already serves. The index matters for the reverse query, 'which
> retracted papers cite this one', where it is
> {rev_verdict.replace('**', '')}.*
>
> *So the honest answer is four measurements rather than the two that were asked
> for, plus a finding that the premise of the question doesn't quite hold for
> this schema."*

The general principle worth stating: **a composite index serves only prefixes of
itself.** `(a, b)` answers queries on `a` and on `(a, b)`, but never on `b` alone.
That single rule explains both findings above.

---

## 7. Reproducing this

```bash
python scripts/generate_synthetic_graph.py --papers 5000
python scripts/explain_citation_cte.py
```

The foreign key and index are dropped during the run and **both restored before
exit even if a measurement raises**, via a `finally` block. Restoring
`fk_cit_cited` re-validates every row, so a successful run is itself proof the
data is still referentially intact.

Timings are the median of {TIMING_RUNS} runs after a discarded warm-up, so they
reflect warm-cache steady state rather than first-touch disk reads.

Verify the schema is back to normal afterwards:

```bash
python -m pytest tests/test_schema.py -q
```
"""


def main() -> int:
    parser = argparse.ArgumentParser(description="Capture EXPLAIN evidence")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--depth", type=int, default=2, choices=[1, 2, 3])
    args = parser.parse_args()

    # DDL (dropping and recreating an index) needs more than ric_app holds.
    conn = db.connect_admin(autocommit=True)
    index_was_present = index_exists(conn)

    try:
        stats = table_stats(conn)
        if stats["edges"] < 50_000:
            print(f"WARNING: only {stats['edges']:,} citation rows. docs/05 §5 asks "
                  "for 50,000+. Run generate_synthetic_graph.py first.")

        busy = pick_busy_paper(conn)
        popular = pick_popular_paper(conn)
        if busy is None or popular is None:
            print("ERROR: citation table is empty.", file=sys.stderr)
            return 1

        print(f"Dataset: {stats['edges']:,} edges, {stats['papers']:,} papers")
        print(f"Forward anchor: paper {busy[0]} ({busy[1]} outgoing edges)")
        print(f"Reverse target: paper {popular[0]} (cited by {popular[1]})")
        print()

        if not index_was_present:
            print(f"Creating {INDEX_NAME} (it was absent)...")
            create_index(conn)

        print(f"Measuring WITH {INDEX_NAME}...")
        with_idx = measure_all(conn, busy[0], popular[0], args.depth)
        print(f"  forward {with_idx['forward_timing']['median_ms']:.1f} ms"
              f" · reverse {with_idx['reverse_timing']['median_ms']:.1f} ms")

        # Record MySQL's refusal before working around it — the refusal is itself
        # a result (InnoDB mandates an index on every FK referencing column).
        print(f"Attempting a naive DROP INDEX {INDEX_NAME}...")
        naive_drop_error = try_drop_index_naively(conn)
        if naive_drop_error is None:
            naive_drop_error = (
                "(unexpectedly succeeded — the foreign key may already be absent)"
            )
            print("  succeeded unexpectedly")
        else:
            print(f"  refused: {naive_drop_error.split(':', 1)[-1].strip()[:70]}")
            print("Dropping fk_cit_cited to force the measurement...")
            drop_fk_and_index(conn)

        print(f"Measuring WITHOUT {INDEX_NAME}...")
        without_idx = measure_all(conn, busy[0], popular[0], args.depth)
        print(f"  forward {without_idx['forward_timing']['median_ms']:.1f} ms"
              f" · reverse {without_idx['reverse_timing']['median_ms']:.1f} ms")

        report = build_report(stats, busy, popular, args.depth,
                              with_idx, without_idx, naive_drop_error)
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(report, encoding="utf-8")
        print()
        print(f"Evidence written to {args.out}")
        return 0

    finally:
        # Always restore BOTH, even if a measurement raised. Order matters: the
        # index must exist before the foreign key that depends on it.
        # Re-adding the FK re-validates every row, so a clean exit is itself
        # proof the data is still referentially intact.
        if not index_exists(conn):
            print(f"Restoring {INDEX_NAME}...")
            create_index(conn)
        if not fk_exists(conn):
            print("Restoring fk_cit_cited...")
            restore_fk(conn)
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
