"""Generate a synthetic citation graph for performance benchmarking.

docs/05 §5 requires EXPLAIN evidence for the recursive CTE on at least 50,000
citation rows. The real citation table holds only the 8-edge correctness fixture,
because populating it from OpenAlex would cost credits and would not be
reproducible later.

WHY SYNTHETIC IS THE DEFENSIBLE CHOICE HERE: the edge-count distribution is not
invented, it is drawn from the one measured against 100 real OpenAlex works in
docs/design/data-inspection.md §10.1 — mean 19.5, median 7, max 143, and 41% of
works with no outgoing references at all. The graph is therefore shaped like real
data while costing no credits and regenerating identically from a fixed seed.

ACYCLIC BY CONSTRUCTION: paper i may only cite papers with a lower index, which is
how real citation graphs behave (you cannot cite work published after yours) and
which keeps the benchmark from being dominated by pathological cycle traversal.
Cycle CORRECTNESS is tested separately and deliberately by the 8-node fixture in
docs/13 §3, which contains one on purpose. Correctness and performance are
different questions and are measured on different graphs.

Usage:
    python scripts/generate_synthetic_graph.py              # ~5,000 papers
    python scripts/generate_synthetic_graph.py --papers 2000
    python scripts/generate_synthetic_graph.py --remove
    python scripts/generate_synthetic_graph.py --stats      # report what exists
"""

from __future__ import annotations

import argparse
import math
import random
import statistics
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from app.repositories import db  # noqa: E402

DOI_PREFIX = "10.8888/synth."
DEFAULT_PAPERS = 5000
BATCH_SIZE = 5000
SEED = 20261002

# Measured against 100 real OpenAlex CS works (data-inspection.md §10.1).
# These are the targets the generated graph is calibrated against and reported
# alongside, so any divergence is visible rather than assumed away.
MEASURED = {
    "zero_fraction": 0.41,
    "mean": 19.5,
    "median": 7.0,
    "max": 143,
}

# Log-normal parameters for the NON-ZERO portion of the distribution.
# Derived from the measured figures: with 41% of works at zero, the remaining 59%
# must average 19.5 / 0.59 = 33.1 to reproduce the overall mean of 19.5.
# For a log-normal, median = exp(mu) and mean = exp(mu + sigma^2 / 2), so
# targeting a non-zero median near 12 and mean near 33 gives:
#   mu    = ln(12)                    = 2.485
#   sigma = sqrt(2 * (ln(33) - mu))   = 1.42
NONZERO_LOG_MU = 2.485
NONZERO_LOG_SIGMA = 1.42
MAX_REFS = MEASURED["max"]

# Roughly the share of papers in a general corpus carrying a retraction notice.
# Deliberately NOT the 100% rate of the Retraction Watch corpus, which is a
# retraction database and therefore unrepresentative of a citation neighbourhood.
RETRACTED_FRACTION = 0.03


def draw_ref_count(rng: random.Random) -> int:
    """Draw one paper's outgoing-reference count from the measured distribution."""
    if rng.random() < MEASURED["zero_fraction"]:
        return 0
    value = math.exp(rng.gauss(NONZERO_LOG_MU, NONZERO_LOG_SIGMA))
    return max(1, min(MAX_REFS, int(round(value))))


def generate_edges(paper_count: int, rng: random.Random) -> list[tuple[int, int]]:
    """Build (citing_index, cited_index) pairs. Acyclic: cited index < citing."""
    edges: set[tuple[int, int]] = set()
    counts: list[int] = []

    for citing in range(paper_count):
        wanted = draw_ref_count(rng)
        # A paper can only cite work that already exists, so early papers are
        # naturally reference-poor — which is also true of real corpora.
        available = citing
        actual = min(wanted, available)
        counts.append(actual)
        if actual == 0:
            continue

        # Bias towards recent work: sample from the most recent 40% of earlier
        # papers most of the time. Real bibliographies cluster on recent
        # literature rather than sampling uniformly across all history.
        for _ in range(actual):
            if rng.random() < 0.7 and available > 10:
                low = int(available * 0.6)
                cited = rng.randrange(low, available)
            else:
                cited = rng.randrange(0, available)
            if cited != citing:
                edges.add((citing, cited))

    return sorted(edges), counts


def seed_graph(conn, paper_count: int) -> dict:
    rng = random.Random(SEED)

    print(f"Generating {paper_count:,} papers...")
    retracted_flags = [rng.random() < RETRACTED_FRACTION for _ in range(paper_count)]

    with conn.cursor() as cur:
        rows = [
            (f"{DOI_PREFIX}{i}", f"SYNTHETIC paper {i}", 2000 + (i % 25),
             retracted_flags[i])
            for i in range(paper_count)
        ]
        for start in range(0, len(rows), BATCH_SIZE):
            cur.executemany(
                "INSERT INTO paper (doi, title, pub_year, is_retracted) "
                "VALUES (%s, %s, %s, %s) "
                "ON DUPLICATE KEY UPDATE is_retracted = VALUES(is_retracted)",
                rows[start:start + BATCH_SIZE],
            )

        placeholders_needed = [f"{DOI_PREFIX}{i}" for i in range(paper_count)]
        id_by_index: dict[int, int] = {}
        for start in range(0, len(placeholders_needed), BATCH_SIZE):
            chunk = placeholders_needed[start:start + BATCH_SIZE]
            marks = ", ".join(["%s"] * len(chunk))
            cur.execute(
                f"SELECT doi, paper_id FROM paper WHERE doi IN ({marks})", chunk
            )
            for doi, paper_id in cur.fetchall():
                id_by_index[int(doi.removeprefix(DOI_PREFIX))] = paper_id

    print("Generating citation edges...")
    edges, counts = generate_edges(paper_count, rng)

    print(f"Inserting {len(edges):,} edges...")
    with conn.cursor() as cur:
        edge_rows = [
            (id_by_index[citing], id_by_index[cited]) for citing, cited in edges
        ]
        for start in range(0, len(edge_rows), BATCH_SIZE):
            cur.executemany(
                "INSERT INTO citation (citing_paper_id, cited_paper_id, source) "
                "VALUES (%s, %s, 'openalex') "
                "ON DUPLICATE KEY UPDATE source = VALUES(source)",
                edge_rows[start:start + BATCH_SIZE],
            )

    nonzero = [c for c in counts if c > 0]
    return {
        "papers": paper_count,
        "edges": len(edges),
        "retracted": sum(retracted_flags),
        "zero_fraction": counts.count(0) / len(counts),
        "mean": statistics.mean(counts),
        "median": statistics.median(counts),
        "max": max(counts) if counts else 0,
        "nonzero_mean": statistics.mean(nonzero) if nonzero else 0,
        "nonzero_median": statistics.median(nonzero) if nonzero else 0,
    }


def remove_graph(conn) -> int:
    with conn.cursor() as cur:
        cur.execute("DELETE FROM paper WHERE doi LIKE %s", (f"{DOI_PREFIX}%",))
        return cur.rowcount


def report_stats(conn) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT COUNT(*) FROM paper WHERE doi LIKE %s", (f"{DOI_PREFIX}%",)
        )
        papers = cur.fetchone()[0]
        cur.execute("SELECT COUNT(*) FROM citation")
        edges = cur.fetchone()[0]
        cur.execute("SELECT COUNT(*) FROM paper WHERE is_retracted = TRUE")
        retracted = cur.fetchone()[0]

    print(f"  Synthetic papers in database : {papers:,}")
    print(f"  Total citation edges         : {edges:,}")
    print(f"  Papers flagged retracted     : {retracted:,}")


def print_distribution(stats: dict) -> None:
    print()
    print("=" * 66)
    print("GENERATED DISTRIBUTION vs MEASURED OpenAlex SAMPLE")
    print("=" * 66)
    print(f"  {'metric':<22} {'generated':>12} {'measured':>12}")
    print("  " + "-" * 48)
    print(f"  {'zero-reference share':<22} "
          f"{stats['zero_fraction']:>11.1%} {MEASURED['zero_fraction']:>11.1%}")
    print(f"  {'mean refs/paper':<22} "
          f"{stats['mean']:>12.1f} {MEASURED['mean']:>12.1f}")
    print(f"  {'median refs/paper':<22} "
          f"{stats['median']:>12.1f} {MEASURED['median']:>12.1f}")
    print(f"  {'max refs/paper':<22} "
          f"{stats['max']:>12,} {MEASURED['max']:>12,}")
    print("  " + "-" * 48)
    print(f"  {'papers':<22} {stats['papers']:>12,}")
    print(f"  {'edges':<22} {stats['edges']:>12,}")
    print(f"  {'retracted papers':<22} {stats['retracted']:>12,}")
    print("=" * 66)
    if stats["edges"] < 50_000:
        print()
        print(f"  NOTE: {stats['edges']:,} edges is below the 50,000 that "
              "docs/05 §5 asks for.")
        print("  Re-run with a larger --papers value.")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Generate a synthetic citation graph for benchmarking"
    )
    parser.add_argument("--papers", type=int, default=DEFAULT_PAPERS)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--remove", action="store_true")
    group.add_argument("--stats", action="store_true")
    args = parser.parse_args()

    if args.remove:
        # DELETE on paper is not granted to ric_app (migration 004), so this
        # developer tool asks for an admin connection explicitly.
        conn = db.connect_admin(autocommit=True)
        try:
            deleted = remove_graph(conn)
            print(f"Removed {deleted:,} synthetic paper(s); edges cascaded.")
        finally:
            conn.close()
        return 0

    if args.stats:
        with db.transaction() as conn:
            report_stats(conn)
        return 0

    with db.transaction() as conn:
        stats = seed_graph(conn, args.papers)
    print_distribution(stats)
    return 0


if __name__ == "__main__":
    sys.exit(main())
