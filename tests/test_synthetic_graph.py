"""Tests for the synthetic graph generator's pure logic.

The generator is benchmark tooling rather than product code, so it is not tested
exhaustively. But two of its claims are load-bearing for the argument in
docs/evidence/explain-citation-cte.md, and those are tested here:

  1. The graph is ACYCLIC by construction. The evidence file uses that to argue
     the benchmark measures index behaviour rather than pathological cycle
     traversal.
  2. Edge counts come from the distribution MEASURED in data-inspection.md §10.1,
     not from invented numbers. That is what makes a synthetic benchmark
     defensible at all.

No database required.
"""

from __future__ import annotations

import random
import statistics
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from scripts.generate_synthetic_graph import (  # noqa: E402
    MAX_REFS,
    MEASURED,
    SEED,
    draw_ref_count,
    generate_edges,
)


class TestRefCountDistribution:
    def test_never_exceeds_the_measured_maximum(self):
        """143 is the largest referenced_works count observed in the real sample."""
        rng = random.Random(SEED)
        counts = [draw_ref_count(rng) for _ in range(20_000)]
        assert max(counts) <= MAX_REFS
        assert MAX_REFS == MEASURED["max"]

    def test_never_negative(self):
        rng = random.Random(SEED)
        assert all(draw_ref_count(rng) >= 0 for _ in range(20_000))

    def test_zero_fraction_is_close_to_the_measured_41_percent(self):
        """The most distinctive feature of the real distribution: 41% of works
        have no outgoing references recorded in OpenAlex at all."""
        rng = random.Random(SEED)
        counts = [draw_ref_count(rng) for _ in range(20_000)]
        zero_fraction = counts.count(0) / len(counts)
        assert zero_fraction == pytest.approx(MEASURED["zero_fraction"], abs=0.02)

    def test_mean_is_in_the_right_region(self):
        """Drawn in isolation (before the acyclicity constraint truncates early
        papers) the mean should land near the measured 19.5. The generated graph's
        realised mean is lower, which the generator reports explicitly rather than
        hiding."""
        rng = random.Random(SEED)
        counts = [draw_ref_count(rng) for _ in range(20_000)]
        assert 14 <= statistics.mean(counts) <= 26

    def test_distribution_is_right_skewed_like_the_real_one(self):
        """Mean well above median is the defining shape: a large cluster at zero
        plus a long tail. Quoting the mean alone would overstate typical
        connectivity by roughly 3x."""
        rng = random.Random(SEED)
        counts = [draw_ref_count(rng) for _ in range(20_000)]
        assert statistics.mean(counts) > statistics.median(counts)

    def test_is_reproducible_from_the_seed(self):
        """A benchmark that cannot be regenerated identically is not evidence."""
        first = [draw_ref_count(random.Random(SEED)) for _ in range(1)]
        second = [draw_ref_count(random.Random(SEED)) for _ in range(1)]
        assert first == second

        rng_a, rng_b = random.Random(SEED), random.Random(SEED)
        assert ([draw_ref_count(rng_a) for _ in range(500)]
                == [draw_ref_count(rng_b) for _ in range(500)])


class TestGraphStructure:
    def test_graph_is_acyclic(self):
        """THE load-bearing claim. Every edge points from a higher index to a
        lower one, which makes a cycle impossible and mirrors reality: a paper
        cannot cite work published after it."""
        edges, _ = generate_edges(600, random.Random(SEED))
        assert edges, "generator produced no edges"
        violations = [(a, b) for a, b in edges if b >= a]
        assert not violations, f"found {len(violations)} non-backward edge(s)"

    def test_no_self_citations(self):
        """chk_no_self_cite would reject them at insert time anyway; the generator
        must not rely on the database to catch its own bugs."""
        edges, _ = generate_edges(600, random.Random(SEED))
        assert not [(a, b) for a, b in edges if a == b]

    def test_no_duplicate_edges(self):
        """citation's composite PK would reject duplicates, but generating them
        would silently inflate the reported edge count."""
        edges, _ = generate_edges(600, random.Random(SEED))
        assert len(edges) == len(set(edges))

    def test_every_index_is_within_range(self):
        paper_count = 400
        edges, _ = generate_edges(paper_count, random.Random(SEED))
        for citing, cited in edges:
            assert 0 <= cited < paper_count
            assert 0 <= citing < paper_count

    def test_early_papers_have_few_references(self):
        """A paper can only cite work that already exists, so paper 0 cites
        nothing. This is also why the realised mean falls below the measured
        19.5 — the generator reports both figures side by side rather than
        quietly tuning the distribution to hide it."""
        edges, counts = generate_edges(600, random.Random(SEED))
        assert counts[0] == 0
        assert counts[1] <= 1

    def test_produces_enough_edges_for_the_benchmark(self):
        """docs/05 §5 requires 50,000+ citation rows."""
        edges, _ = generate_edges(5000, random.Random(SEED))
        assert len(edges) >= 50_000, (
            f"5,000 papers yielded only {len(edges):,} edges; "
            "docs/05 §5 needs 50,000+"
        )

    def test_is_reproducible(self):
        a, _ = generate_edges(300, random.Random(SEED))
        b, _ = generate_edges(300, random.Random(SEED))
        assert a == b
