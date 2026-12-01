"""Live corpus statistics for the landing page trust line.

docs/08 §3 item 3: "A trust line with real numbers, pulled live from your DB."
and "Live numbers beat adjectives."

Every figure here is a real COUNT(*), not a rounded marketing number. docs/08 §3
forbids invented statistics outright, and with this audience a number that turns
out to be approximate costs more credibility than it buys.

Per the layering rule in docs/04 §3 this module holds no SQL — it orchestrates
repository calls and shapes the result for a template.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime

from app.integrity.waterfall import MIRROR_STALE_DAYS, mirror_age_days

logger = logging.getLogger(__name__)

RW_JOB_NAME = "retraction_watch_ingest"


@dataclass(frozen=True)
class CorpusStats:
    paper_count: int = 0
    retraction_count: int = 0
    reason_count: int = 0
    vocabulary_size: int = 0
    citation_count: int = 0
    data_asof: datetime | None = None
    data_age_days: int | None = None
    available: bool = True

    @property
    def data_is_stale(self) -> bool:
        """docs/06 §6: beyond 7 days the report carries an amber banner."""
        return (self.data_age_days or 0) > MIRROR_STALE_DAYS


def corpus_stats(conn) -> CorpusStats:
    """Gather the counts shown on the landing page.

    Degrades to `available=False` rather than raising: the landing page must
    still render and its input must still work if the database is briefly
    unreachable. docs/08 §7 forbids anything that delays the input being usable,
    and a 500 on the home page is the most complete form of that.
    """
    from app.repositories import retraction_repo as repo

    try:
        last_run = repo.latest_successful_run(conn, RW_JOB_NAME)
        asof = None
        if last_run:
            # (run_id, started_at, finished_at, source_asof, rows_inserted)
            asof = last_run[3] or last_run[2]

        return CorpusStats(
            paper_count=repo.count_rows(conn, "paper"),
            retraction_count=repo.count_rows(conn, "retraction"),
            reason_count=repo.count_rows(conn, "retraction_reason"),
            vocabulary_size=repo.count_rows(conn, "reason_vocabulary"),
            citation_count=repo.count_rows(conn, "citation"),
            data_asof=asof,
            data_age_days=mirror_age_days(asof),
            available=True,
        )
    except Exception as exc:
        logger.warning("corpus stats unavailable: %s: %s", type(exc).__name__, exc)
        return CorpusStats(available=False)
