"""Seed (or remove) the hand-verified 8-node citation graph from docs/13 §3.

Unlike the pytest fixture — which rolls back — this writes the graph PERSISTENTLY
so it can be demoed live in MySQL Workbench or the mysql CLI during the viva.

The graph and the full derivation of its expected numbers are documented in
tests/fixtures/eight_node_graph.sql.

Usage:
    python scripts/seed_demo_graph.py            # seed, then print the CTE result
    python scripts/seed_demo_graph.py --verify   # just run the CTE and check
    python scripts/seed_demo_graph.py --remove   # tear the fixture down
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from app.repositories import db  # noqa: E402
from app.repositories.citation_repo import (  # noqa: E402
    chain_nodes_for_paper,
    chain_risk_for_paper,
)

DOI_PREFIX = "10.9999/fixture."

# name: (is_retracted, expected_depth_from_A)
NODES: dict[str, tuple[bool, int]] = {
    "A": (False, 0),
    "B": (False, 1),
    "C": (True, 1),
    "D": (False, 1),
    "E": (False, 2),
    "F": (True, 2),
    "G": (True, 3),
    "H": (False, 3),
}

EDGES: list[tuple[str, str]] = [
    ("A", "B"), ("A", "C"), ("A", "D"),
    ("B", "E"), ("C", "F"),
    ("E", "G"), ("E", "H"),
    ("F", "B"),  # the deliberate cycle, back to a depth-1 node
]

# Hand-computed in docs/13 §3. Not copied from a previous run.
EXPECTED = {
    "retracted_d1": 1, "total_d1": 3,
    "retracted_d2": 1, "total_d2": 2,
    "retracted_d3": 1, "total_d3": 2,
    "chain_risk_raw": 1.55,
}


def doi_for(name: str) -> str:
    return f"{DOI_PREFIX}{name.lower()}"


def seed(conn) -> dict[str, int]:
    """Insert nodes and edges idempotently. Returns {name: paper_id}."""
    with conn.cursor() as cur:
        for name, (is_retracted, _) in NODES.items():
            cur.execute(
                """
                INSERT INTO paper (doi, title, pub_year, is_retracted)
                VALUES (%s, %s, %s, %s)
                ON DUPLICATE KEY UPDATE
                    title = VALUES(title),
                    is_retracted = VALUES(is_retracted)
                """,
                (doi_for(name), f"FIXTURE {name}", 2024, is_retracted),
            )

        placeholders = ", ".join(["%s"] * len(NODES))
        cur.execute(
            f"SELECT doi, paper_id FROM paper WHERE doi IN ({placeholders})",
            [doi_for(n) for n in NODES],
        )
        ids = {doi.removeprefix(DOI_PREFIX).upper(): pid
               for doi, pid in cur.fetchall()}

        cur.executemany(
            "INSERT INTO citation (citing_paper_id, cited_paper_id, source) "
            "VALUES (%s, %s, 'openalex') "
            "ON DUPLICATE KEY UPDATE source = VALUES(source)",
            [(ids[a], ids[b]) for a, b in EDGES],
        )
    return ids


def remove(conn) -> int:
    """Delete the fixture. Citation edges go via ON DELETE CASCADE."""
    with conn.cursor() as cur:
        cur.execute("DELETE FROM paper WHERE doi LIKE %s", (f"{DOI_PREFIX}%",))
        return cur.rowcount


def lookup_ids(conn) -> dict[str, int]:
    with conn.cursor() as cur:
        placeholders = ", ".join(["%s"] * len(NODES))
        cur.execute(
            f"SELECT doi, paper_id FROM paper WHERE doi IN ({placeholders})",
            [doi_for(n) for n in NODES],
        )
        return {doi.removeprefix(DOI_PREFIX).upper(): pid
                for doi, pid in cur.fetchall()}


def verify(conn, ids: dict[str, int]) -> bool:
    """Run the CTE against node A and compare with the hand-computed numbers."""
    if "A" not in ids:
        print("Fixture is not seeded. Run without --verify first.")
        return False

    counts = chain_risk_for_paper(conn, ids["A"], max_depth=3)

    rows = [
        ("retracted_d1", counts.retracted_d1, EXPECTED["retracted_d1"]),
        ("retracted_d2", counts.retracted_d2, EXPECTED["retracted_d2"]),
        ("retracted_d3", counts.retracted_d3, EXPECTED["retracted_d3"]),
        ("total_d1", counts.total_d1, EXPECTED["total_d1"]),
        ("total_d2", counts.total_d2, EXPECTED["total_d2"]),
        ("total_d3", counts.total_d3, EXPECTED["total_d3"]),
    ]

    print()
    print("=" * 58)
    print("RECURSIVE CTE vs HAND-COMPUTED EXPECTATIONS (docs/13 §3)")
    print("=" * 58)
    print(f"  {'measure':<16} {'actual':>8} {'expected':>10}   ")
    print("  " + "-" * 44)
    ok = True
    for label, actual, expected in rows:
        mark = "OK" if actual == expected else "MISMATCH"
        if actual != expected:
            ok = False
        print(f"  {label:<16} {actual:>8} {expected:>10}   {mark}")

    risk_ok = abs(counts.chain_risk_raw - EXPECTED["chain_risk_raw"]) < 1e-9
    ok = ok and risk_ok
    print(f"  {'chain_risk_raw':<16} {counts.chain_risk_raw:>8.2f} "
          f"{EXPECTED['chain_risk_raw']:>10.2f}   {'OK' if risk_ok else 'MISMATCH'}")
    print("=" * 58)

    # The dedup rule, made visible rather than asserted.
    nodes = chain_nodes_for_paper(conn, ids["A"], max_depth=3)
    depth_by_id = {n["paper_id"]: n["depth"] for n in nodes}
    print()
    print("  Node depths (each node counted ONCE, at its shallowest depth):")
    for name in NODES:
        pid = ids.get(name)
        actual_depth = depth_by_id.get(pid)
        expected_depth = NODES[name][1]
        retracted = " RETRACTED" if NODES[name][0] else ""
        mark = "" if actual_depth == expected_depth else "  <- MISMATCH"
        print(f"    {name}  depth {actual_depth}  (expected {expected_depth})"
              f"{retracted}{mark}")

    print()
    print("  Note B: reachable at depth 1 (A->B) AND depth 3 (A->C->F->B).")
    print("  It is recorded at depth 1 only, which is why total_d3 is 2, not 3.")
    print()
    print("RESULT:", "ALL NUMBERS MATCH" if ok else "MISMATCH - investigate")
    return ok


def main() -> int:
    parser = argparse.ArgumentParser(description="Seed the docs/13 §3 demo graph")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--remove", action="store_true", help="delete the fixture")
    group.add_argument("--verify", action="store_true", help="verify without seeding")
    args = parser.parse_args()

    if args.remove:
        # Deleting from `paper` needs more than the application is allowed:
        # migration 004 grants ric_app DELETE on `submission` only, so a developer
        # tool that tears down a fixture must ask for an admin connection rather
        # than widening ric_app's grants to suit a script.
        conn = db.connect_admin(autocommit=True)
        try:
            deleted = remove(conn)
            print(f"Removed {deleted} fixture paper(s) (edges cascaded).")
            return 0
        finally:
            conn.close()

    with db.transaction() as conn:
        if args.verify:
            return 0 if verify(conn, lookup_ids(conn)) else 1

        ids = seed(conn)
        print(f"Seeded {len(ids)} nodes and {len(EDGES)} edges.")
        print(f"Node A is paper_id = {ids['A']}  (doi {doi_for('A')})")
        return 0 if verify(conn, ids) else 1


if __name__ == "__main__":
    sys.exit(main())
