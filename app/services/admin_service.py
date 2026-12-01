"""The admin panel's view models (docs/07 §6).

Holds no SQL and makes no HTTP calls; it orchestrates admin_repo and reads the
credit counter out of Redis.

Nothing here performs an authorisation check. That is deliberate rather than
an omission: the check belongs on the route, once, at the blueprint level, so
that a new admin route cannot be added without it. A service that
half-enforces authorisation invites a caller to assume it fully does.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date, datetime

logger = logging.getLogger(__name__)

# docs/06 §6 freshness bands, reused here so the health page and the report
# banner cannot disagree about what "stale" means.
FRESH_HOURS = 48
AGING_HOURS = 168          # 7 days

# docs/03 §L9 credit-guard thresholds, as fractions of the daily cap.
CREDIT_WARN_FRACTION = 0.60
CREDIT_NO_DEEP_SCAN_FRACTION = 0.80
CREDIT_DEFER_FRACTION = 0.92
CREDIT_PAUSE_FRACTION = 0.98


@dataclass(frozen=True)
class CreditPanel:
    """Today's upstream credit consumption."""

    consumed: int
    cap: int
    available: bool          # False when Redis could not be reached

    @property
    def fraction(self) -> float:
        return (self.consumed / self.cap) if self.cap else 0.0

    @property
    def percent(self) -> float:
        return min(100.0, self.fraction * 100.0)

    @property
    def remaining(self) -> int:
        return max(0, self.cap - self.consumed)

    @property
    def state(self) -> str:
        """Which credit-guard band we are in (docs/03 §L9).

        Reported even when Redis is unreachable, as "unknown" rather than as
        zero — a counter that cannot be read is not a counter reading zero,
        and treating it as zero is how a budget gets blown through.
        """
        if not self.available:
            return "unknown"
        if self.fraction >= CREDIT_PAUSE_FRACTION:
            return "paused"
        if self.fraction >= CREDIT_DEFER_FRACTION:
            return "deferring"
        if self.fraction >= CREDIT_NO_DEEP_SCAN_FRACTION:
            return "no_deep_scans"
        if self.fraction >= CREDIT_WARN_FRACTION:
            return "warning"
        return "ok"

    @property
    def state_label(self) -> str:
        return {
            "unknown": "Counter unreadable — Redis is not reachable",
            "ok": "Normal",
            "warning": "Past 60% — watch it",
            "no_deep_scans": "Past 80% — deep scans refused",
            "deferring": "Past 92% — traversals deferred",
            "paused": "Past 98% — intake paused",
        }[self.state]


@dataclass(frozen=True)
class FreshnessPanel:
    last_success_at: datetime | None
    source_asof: datetime | None
    hours_since: int | None

    @property
    def state(self) -> str:
        if self.hours_since is None:
            return "unknown"
        if self.hours_since < FRESH_HOURS:
            return "fresh"
        if self.hours_since <= AGING_HOURS:
            return "aging"
        return "stale"

    @property
    def state_label(self) -> str:
        return {
            "unknown": "No successful ingest recorded",
            "fresh": "Current",
            "aging": "Getting old",
            "stale": "Stale — re-run the ingest",
        }[self.state]

    @property
    def days_since(self) -> float | None:
        return None if self.hours_since is None else self.hours_since / 24.0


@dataclass
class HealthView:
    credits: CreditPanel
    freshness: FreshnessPanel

    window_hours: int = 24
    total: int = 0
    complete: int = 0
    partial: int = 0
    deferred: int = 0
    failed: int = 0
    in_flight: int = 0

    stalled: list[dict] = field(default_factory=list)
    ingest_runs: list[dict] = field(default_factory=list)
    corpus: dict = field(default_factory=dict)
    verdicts: list[dict] = field(default_factory=list)
    review_counts: dict = field(default_factory=dict)
    stale_reports: int = 0

    @property
    def error_rate_percent(self) -> float | None:
        """Failures as a percentage of submissions in the window.

        None rather than 0.0 when nothing was submitted. A 0% error rate over
        zero submissions is not a reassuring number, it is an absence of
        evidence, and showing it as 0% invites exactly the wrong conclusion.
        """
        if not self.total:
            return None
        return 100.0 * (self.failed or 0) / self.total

    @property
    def health_state(self) -> str:
        """One word for the top of the page.

        Ordered worst-first. Anything that blocks work outranks anything that
        merely degrades it.
        """
        if self.credits.state == "paused":
            return "critical"
        if self.stalled_count:
            return "degraded"
        if self.freshness.state == "stale":
            return "degraded"
        rate = self.error_rate_percent
        if rate is not None and rate >= 10.0:
            return "degraded"
        if self.credits.state in ("deferring", "no_deep_scans"):
            return "degraded"
        if self.freshness.state == "unknown":
            return "unknown"
        return "ok"

    @property
    def stalled_count(self) -> int:
        return sum(1 for row in self.stalled if row.get("is_stalled"))


def load_health(conn, *, redis_client=None, daily_cap: int = 100_000,
                window_hours: int = 24) -> HealthView:
    """Assemble the health page (docs/07 §6)."""
    from app.repositories import admin_repo

    consumed, available = _credit_consumption(redis_client)

    freshness_row = admin_repo.data_freshness(conn)
    counts = admin_repo.submission_counts(conn, hours=window_hours)

    def _int(value) -> int:
        return int(value or 0)

    return HealthView(
        credits=CreditPanel(consumed=consumed, cap=daily_cap,
                            available=available),
        freshness=FreshnessPanel(
            last_success_at=freshness_row.get("last_success_at"),
            source_asof=freshness_row.get("source_asof"),
            hours_since=freshness_row.get("hours_since_success"),
        ),
        window_hours=window_hours,
        total=_int(counts.get("total")),
        complete=_int(counts.get("complete")),
        partial=_int(counts.get("partial")),
        deferred=_int(counts.get("deferred")),
        failed=_int(counts.get("failed")),
        in_flight=_int(counts.get("in_flight")),
        stalled=admin_repo.in_flight_submissions(conn),
        ingest_runs=admin_repo.latest_ingest_runs(conn),
        corpus=admin_repo.corpus_counts(conn),
        verdicts=admin_repo.verdict_distribution(conn),
        review_counts=admin_repo.review_queue_counts(conn),
        stale_reports=admin_repo.stale_report_count(conn),
    )


def _credit_consumption(redis_client) -> tuple[int, bool]:
    """Today's OpenAlex credits from the shared counter.

    Reads the key CreditCounter writes rather than instantiating a client,
    because building an API client here would mean constructing one with a
    real API key just to read a number — and the health page has no business
    being able to spend credits.

    Returns (consumed, available). `available` False means the counter could
    not be read, which the panel reports as "unknown" rather than as zero.
    """
    if redis_client is None:
        return 0, False
    key = f"ric:credits:openalex:{date.today().isoformat()}"
    try:
        raw = redis_client.get(key)
        return (int(raw) if raw else 0), True
    except Exception as exc:
        logger.warning("could not read the credit counter: %s",
                       type(exc).__name__)
        return 0, False


# ---------------------------------------------------------------------------
# Review queue
# ---------------------------------------------------------------------------

VALID_DECISIONS = frozenset({"CONFIRMED", "REJECTED"})


class ReviewError(ValueError):
    """A review could not be applied. The message is shown to the reviewer."""


@dataclass
class QueueItemView:
    submission_id: int
    ref_seq: int
    raw_reference: str
    reference_type: str
    match_confidence: float | None
    match_method: str
    human_verified: bool
    candidate_paper_id: int | None
    candidate_doi: str | None
    candidate_title: str | None
    candidate_year: int | None
    candidate_is_retracted: bool
    submission_public_id: str | None
    report_public_id: str | None
    submitted_at: datetime | None
    latest_decision: str | None
    latest_reviewed_at: datetime | None

    @property
    def confidence_percent(self) -> int | None:
        if self.match_confidence is None:
            return None
        return round(float(self.match_confidence) * 100)

    @property
    def is_decided(self) -> bool:
        return self.latest_decision is not None

    @property
    def stakes(self) -> str:
        """What confirming this would actually assert.

        Shown to the reviewer because the two cases are not comparable. If the
        candidate is retracted, confirming turns somebody's UNVERIFIABLE into
        a RETRACTED — an accusation against their work. If it is not, the
        decision only affects coverage. A reviewer should know which kind of
        decision they are making before they make it.
        """
        if self.candidate_is_retracted:
            return "high"
        return "normal"


def load_queue(conn, *, undecided_only: bool = True, limit: int = 100,
               offset: int = 0) -> list[QueueItemView]:
    from app.repositories import admin_repo

    return [_queue_item(row) for row in admin_repo.review_queue(
        conn, undecided_only=undecided_only, limit=limit, offset=offset)]


def _queue_item(row: dict) -> QueueItemView:
    return QueueItemView(
        submission_id=int(row["submission_id"]),
        ref_seq=int(row["ref_seq"]),
        raw_reference=row.get("raw_reference") or "",
        reference_type=row.get("reference_type") or "unknown",
        match_confidence=row.get("match_confidence"),
        match_method=row.get("match_method") or "none",
        human_verified=bool(row.get("human_verified")),
        candidate_paper_id=row.get("paper_id"),
        candidate_doi=row.get("candidate_doi"),
        candidate_title=row.get("candidate_title"),
        candidate_year=row.get("candidate_year"),
        candidate_is_retracted=bool(row.get("candidate_is_retracted")),
        submission_public_id=row.get("submission_public_id"),
        report_public_id=row.get("report_public_id"),
        submitted_at=row.get("submitted_at"),
        latest_decision=row.get("latest_decision"),
        latest_reviewed_at=row.get("latest_reviewed_at"),
    )


def apply_review(conn, *, submission_id: int, ref_seq: int, decision: str,
                 reviewer_id: int | None, note: str | None = None) -> int:
    """Record a review decision.

    The decision is validated here as well as in the procedure. The procedure
    signals SQLSTATE 45000 for a bad value, which surfaces as a database
    error rather than as something a reviewer can act on — checking first
    turns it into a message.
    """
    from app.repositories import admin_repo

    decision = (decision or "").strip().upper()
    if decision not in VALID_DECISIONS:
        raise ReviewError("Decision must be CONFIRMED or REJECTED.")

    item = admin_repo.find_queue_item(conn, submission_id, ref_seq)
    if item is None:
        # Either the reference does not exist, or it is no longer in the
        # queue — most likely because someone else just rejected it, which
        # clears paper_id and drops it out of the view. Both read the same to
        # the reviewer, which is correct: there is nothing here to decide.
        raise ReviewError(
            "That reference is no longer awaiting review. It may have been "
            "decided by someone else."
        )

    note = (note or "").strip()[:500] or None
    return admin_repo.apply_review(
        conn, submission_id=submission_id, ref_seq=ref_seq,
        decision=decision, reviewer_id=reviewer_id, note=note,
    )


@dataclass
class ThresholdBand:
    band_floor: float
    reviewed: int
    confirmed: int
    rejected: int

    @property
    def label(self) -> str:
        return f"{self.band_floor:.1f}–{self.band_floor + 0.1:.1f}"

    @property
    def confirm_rate_percent(self) -> float:
        return (100.0 * self.confirmed / self.reviewed) if self.reviewed else 0.0


def load_threshold_evidence(conn) -> list[ThresholdBand]:
    """Confirm rates per confidence band — the evidence for M1.

    Empty until reviews exist, which the page states rather than drawing an
    empty chart that looks like a measurement of zero.
    """
    from app.repositories import admin_repo

    return [
        ThresholdBand(
            band_floor=float(row["band_floor"]),
            reviewed=int(row["reviewed"] or 0),
            confirmed=int(row["confirmed"] or 0),
            rejected=int(row["rejected"] or 0),
        )
        for row in admin_repo.threshold_evidence(conn)
    ]
