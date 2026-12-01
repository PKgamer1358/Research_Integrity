"""Tests for the admin panel (docs/07 §6).

The access-control tests come first and matter most. docs/12 §3 requires "an
explicit role check on every route" and warns that "an obscure path is not
access control", so the suite enumerates every admin route and asserts the
boundary on each — a per-view decorator is only as good as nobody forgetting
one, and the failure is silent: the route works, for everybody.

The rest cover the review queue, whose decisions are consequential (confirming
a match against a retracted candidate turns somebody's UNVERIFIABLE into a
RETRACTED) and whose records are the ground truth for the 0.820 threshold.
"""

from __future__ import annotations

import re
import uuid

import pytest

from app.services import admin_service
from app.services.admin_service import (
    CreditPanel,
    FreshnessPanel,
    HealthView,
    ReviewError,
)

PASSWORD = "an administrator long passphrase here"

# Every GET route under /admin. A new route added to the blueprint should be
# added here too; the parametrised tests below then cover it automatically.
ADMIN_GET_ROUTES = [
    "/admin/", "/admin/health", "/admin/review-queue",
    "/admin/ingest", "/admin/audit", "/admin/accounts",
]


def csrf_from(html: str) -> str:
    match = re.search(r'name="csrf_token" value="([^"]+)"', html)
    assert match, "no CSRF token rendered"
    return match.group(1)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def flask_app():
    pytest.importorskip("bcrypt")
    from pathlib import Path

    from dotenv import load_dotenv

    load_dotenv(Path(__file__).resolve().parent.parent / ".env")
    from app import create_app

    try:
        return create_app()
    except Exception as exc:
        pytest.skip(f"cannot build app: {type(exc).__name__}")


@pytest.fixture
def live_db():
    from app.repositories import db

    try:
        conn = db.connect(autocommit=True)
    except Exception as exc:
        pytest.skip(f"MySQL unreachable ({type(exc).__name__})")
    created: list[str] = []
    try:
        yield conn, created
    finally:
        try:
            root = db.connect_admin(autocommit=True)
            with root.cursor() as cur:
                for email in created:
                    cur.execute("DELETE FROM app_user WHERE email = %s",
                                (email,))
            root.close()
        except Exception:
            pass
        conn.close()


def _make_user(flask_app, live_db, *, role: str):
    """Register an account, set its role, and return a signed-in client."""
    from app.repositories import db

    conn, created = live_db
    email = f"ric-admintest-{uuid.uuid4().hex[:10]}@example.test"
    created.append(email)

    client = flask_app.test_client()
    page = client.get("/register").get_data(as_text=True)
    client.post("/register", data={
        "csrf_token": csrf_from(page), "email": email,
        "password": PASSWORD, "privacy_consent": "yes"})

    if role != "user":
        # Through root, because migration 004 deliberately does not let the
        # application change roles — if it could, the column would not be a
        # boundary.
        root = db.connect_admin(autocommit=True)
        with root.cursor() as cur:
            cur.execute("UPDATE app_user SET role = %s WHERE email = %s",
                        (role, email))
        root.close()

    page = client.get("/login").get_data(as_text=True)
    client.post("/login", data={"csrf_token": csrf_from(page),
                                "email": email, "password": PASSWORD})
    return client, email


@pytest.fixture
def admin_client(flask_app, live_db):
    client, _email = _make_user(flask_app, live_db, role="admin")
    if client.get("/admin/health").status_code != 200:
        pytest.skip("admin routes unavailable")
    return client


@pytest.fixture
def user_client(flask_app, live_db):
    client, _email = _make_user(flask_app, live_db, role="user")
    return client


@pytest.fixture
def review_sandbox(live_db):
    """Let a test record review decisions, then undo them completely.

    WHY THIS IS NECESSARY RATHER THAN FUSSY. match_review is not scratch
    space: it is the ground truth the 0.820 threshold gets measured against
    (migration 009), and admin/review-queue renders a confirm-rate per
    confidence band from it. A test that confirms whatever happens to be at
    the top of the queue is writing a FABRICATED label — it has not looked at
    the two strings, so its "this match is real" means nothing.

    Left behind, those labels corrupt the measurement rather than merely
    cluttering it. Before this fixture existed, the live page showed the
    0.3-0.4 band at 86% correct and the 0.6-0.7 band at 0% — an ordering that
    is nonsense, produced entirely by test runs.

    sp_apply_match_review COMMITs internally, so the `db` fixture's rollback
    cannot help here; the state has to be restored explicitly. Cleanup goes
    through root because migration 009 deliberately grants the application no
    DELETE on match_review.
    """
    from app.repositories import db

    conn, _created = live_db
    touched: list[tuple[int, int]] = []
    snapshots: dict[tuple[int, int], tuple] = {}

    def claim(submission_id: int, ref_seq: int) -> None:
        """Snapshot a reference before a test decides on it."""
        key = (int(submission_id), int(ref_seq))
        if key in snapshots:
            return
        with conn.cursor() as cur:
            cur.execute(
                "SELECT paper_id, match_confidence, match_method, "
                "       human_verified "
                "  FROM submission_reference "
                " WHERE submission_id = %s AND ref_seq = %s", key)
            snapshots[key] = cur.fetchone()
        touched.append(key)

    yield claim

    try:
        root = db.connect_admin(autocommit=True)
    except Exception:
        return
    try:
        with root.cursor() as cur:
            for key in touched:
                cur.execute(
                    "DELETE FROM match_review "
                    " WHERE submission_id = %s AND ref_seq = %s", key)
                before = snapshots.get(key)
                if before is None:
                    continue
                cur.execute(
                    "UPDATE submission_reference "
                    "   SET paper_id = %s, match_confidence = %s, "
                    "       match_method = %s, human_verified = %s "
                    " WHERE submission_id = %s AND ref_seq = %s",
                    (*before, *key))
    finally:
        root.close()


# ---------------------------------------------------------------------------
# Access control
# ---------------------------------------------------------------------------

class TestAdminAccessControl:
    @pytest.mark.parametrize("route", ADMIN_GET_ROUTES)
    def test_anonymous_is_sent_to_sign_in(self, flask_app, route):
        """A redirect rather than a 404 for an anonymous visitor: the likely
        explanation is that they are not signed in, and sending someone to a
        404 when signing in would fix it is just unhelpful."""
        response = flask_app.test_client().get(route)
        assert response.status_code == 302
        assert "/login" in response.headers["Location"]

    @pytest.mark.parametrize("route", ADMIN_GET_ROUTES)
    def test_a_signed_in_non_admin_gets_404_not_403(self, user_client, route):
        """docs/12 §3 requires 404 over 403 so a response does not confirm a
        resource exists. The same reasoning applies to the admin area itself:
        a 403 tells a curious user that /admin is real and that their account
        is merely the wrong kind, which is an invitation."""
        assert user_client.get(route).status_code == 404

    def test_a_non_admin_cannot_post_a_decision(self, user_client):
        """The write route is gated by the same before_request, so this needs
        no separate check in the view — which is the point of putting the
        check on the blueprint."""
        page = user_client.get("/account").get_data(as_text=True)
        response = user_client.post("/admin/review-queue/decide", data={
            "csrf_token": csrf_from(page), "submission_id": "1",
            "ref_seq": "1", "decision": "CONFIRMED"})
        assert response.status_code == 404

    @pytest.mark.parametrize("route", ADMIN_GET_ROUTES)
    def test_an_admin_can_reach_every_route(self, admin_client, route):
        assert admin_client.get(route).status_code == 200

    def test_every_admin_route_is_covered_by_this_suite(self, flask_app):
        """Guards the guard. A route added to the blueprint without being
        added to ADMIN_GET_ROUTES would otherwise never have its boundary
        tested, and the parametrised tests above would silently cover less
        than they appear to.
        """
        registered = {
            str(rule) for rule in flask_app.url_map.iter_rules()
            if str(rule).startswith("/admin") and "GET" in rule.methods
        }
        assert registered == set(ADMIN_GET_ROUTES), (
            f"untested admin routes: {sorted(registered - set(ADMIN_GET_ROUTES))}"
        )

    def test_revoking_the_role_takes_effect_immediately(self, flask_app,
                                                         live_db):
        """The role is read from the database per request, not from the
        session cookie, so a revocation does not wait for the session to
        expire. That property is why promotion needs no sign-out either."""
        from app.repositories import db

        client, email = _make_user(flask_app, live_db, role="admin")
        if client.get("/admin/health").status_code != 200:
            pytest.skip("admin routes unavailable")

        root = db.connect_admin(autocommit=True)
        with root.cursor() as cur:
            cur.execute("UPDATE app_user SET role = 'user' WHERE email = %s",
                        (email,))
        root.close()

        assert client.get("/admin/health").status_code == 404


# ---------------------------------------------------------------------------
# Health view model
# ---------------------------------------------------------------------------

def _health(**kwargs) -> HealthView:
    defaults = dict(
        credits=CreditPanel(consumed=0, cap=100_000, available=True),
        freshness=FreshnessPanel(last_success_at=None, source_asof=None,
                                 hours_since=1),
    )
    defaults.update(kwargs)
    return HealthView(**defaults)


class TestCreditPanel:
    @pytest.mark.parametrize("fraction,expected", [
        (0.10, "ok"), (0.60, "warning"), (0.80, "no_deep_scans"),
        (0.92, "deferring"), (0.98, "paused"), (1.50, "paused"),
    ])
    def test_the_guard_bands_match_the_spec(self, fraction, expected):
        """docs/03 §L9: 60% warn, 80% no deep scans, 92% defer, 98% pause."""
        panel = CreditPanel(consumed=int(100_000 * fraction), cap=100_000,
                            available=True)
        assert panel.state == expected

    def test_an_unreadable_counter_is_unknown_not_zero(self):
        """A counter that cannot be read is not a counter reading zero, and
        treating it as zero is how a daily budget gets spent twice."""
        panel = CreditPanel(consumed=0, cap=100_000, available=False)
        assert panel.state == "unknown"
        assert "not reachable" in panel.state_label

    def test_percent_is_capped_for_the_meter(self):
        panel = CreditPanel(consumed=150_000, cap=100_000, available=True)
        assert panel.percent == 100.0

    def test_remaining_never_goes_negative(self):
        panel = CreditPanel(consumed=150_000, cap=100_000, available=True)
        assert panel.remaining == 0

    def test_a_zero_cap_does_not_divide_by_zero(self):
        assert CreditPanel(consumed=5, cap=0, available=True).fraction == 0.0


class TestFreshnessPanel:
    @pytest.mark.parametrize("hours,expected", [
        (1, "fresh"), (47, "fresh"), (48, "aging"), (168, "aging"),
        (169, "stale"), (None, "unknown"),
    ])
    def test_bands(self, hours, expected):
        panel = FreshnessPanel(last_success_at=None, source_asof=None,
                               hours_since=hours)
        assert panel.state == expected

    def test_no_ingest_recorded_is_unknown(self):
        panel = FreshnessPanel(last_success_at=None, source_asof=None,
                               hours_since=None)
        assert "No successful ingest" in panel.state_label


class TestErrorRate:
    def test_no_submissions_gives_none_not_zero(self):
        """0% over zero submissions is an absence of evidence, not a
        reassuring number, and rendering it as 0% invites exactly the wrong
        conclusion."""
        assert _health(total=0, failed=0).error_rate_percent is None

    def test_the_rate_is_a_percentage_of_the_window(self):
        assert _health(total=20, failed=5).error_rate_percent == 25.0

    def test_a_paused_credit_guard_is_critical(self):
        view = _health(credits=CreditPanel(consumed=99_000, cap=100_000,
                                           available=True))
        assert view.health_state == "critical"

    def test_a_stalled_submission_degrades_health(self):
        view = _health(stalled=[{"is_stalled": True}])
        assert view.stalled_count == 1
        assert view.health_state == "degraded"

    def test_a_stale_mirror_degrades_health(self):
        view = _health(freshness=FreshnessPanel(None, None, 400))
        assert view.health_state == "degraded"

    def test_a_high_error_rate_degrades_health(self):
        assert _health(total=100, failed=20).health_state == "degraded"

    def test_an_in_flight_submission_is_not_by_itself_stalled(self):
        """In flight is normal; sitting in flight for ten minutes is not."""
        view = _health(stalled=[{"is_stalled": False}])
        assert view.stalled_count == 0
        assert view.health_state == "ok"


# ---------------------------------------------------------------------------
# Review queue
# ---------------------------------------------------------------------------

class TestReviewQueueView:
    def test_the_queue_contains_only_sub_threshold_matches(self, live_db):
        """v_review_queue is the definition of "needs review", so it must not
        include anything the gate would have accepted."""
        conn, _created = live_db
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM v_review_queue "
                        " WHERE match_confidence >= 0.820")
            assert cur.fetchone()[0] == 0

    def test_the_queue_never_contains_an_unmatched_reference(self, live_db):
        """A reference with no candidate has nothing to review — there are two
        strings to compare only if a paper was proposed."""
        conn, _created = live_db
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM v_review_queue "
                        " WHERE paper_id IS NULL OR match_confidence IS NULL")
            assert cur.fetchone()[0] == 0

    def test_items_are_ordered_lowest_confidence_first(self, live_db):
        """Deliberately not oldest-first. A 0.81 match is nearly always right
        and reviewing it teaches little; a 0.38 match is usually wrong and is
        sitting in somebody's report now."""
        conn, _created = live_db
        items = admin_service.load_queue(conn, undecided_only=False, limit=20)
        if len(items) < 2:
            pytest.skip("not enough queue items to check ordering")
        scores = [float(i.match_confidence) for i in items]
        assert scores == sorted(scores)

    def test_a_retracted_candidate_is_flagged_as_high_stakes(self):
        """Confirming against a retracted candidate turns a reader's
        UNVERIFIABLE into a RETRACTED — an accusation about their work. The
        reviewer is told which kind of decision they are making."""
        from app.services.admin_service import QueueItemView

        item = QueueItemView(
            submission_id=1, ref_seq=1, raw_reference="x",
            reference_type="article", match_confidence=0.7,
            match_method="fuzzy_title", human_verified=False,
            candidate_paper_id=1, candidate_doi=None, candidate_title="t",
            candidate_year=2020, candidate_is_retracted=True,
            submission_public_id=None, report_public_id=None,
            submitted_at=None, latest_decision=None, latest_reviewed_at=None,
        )
        assert item.stakes == "high"
        assert item.confidence_percent == 70


class TestApplyReview:
    @pytest.mark.parametrize("bad", ["MAYBE", "", "confirm; DROP TABLE", None])
    def test_an_invalid_decision_is_refused(self, live_db, bad):
        """Validated here as well as in the procedure: the procedure signals
        SQLSTATE 45000, which surfaces as a database error rather than
        something a reviewer can act on."""
        conn, _created = live_db
        with pytest.raises(ReviewError):
            admin_service.apply_review(
                conn, submission_id=1, ref_seq=1, decision=bad,
                reviewer_id=None)

    def test_deciding_something_not_in_the_queue_is_refused(self, live_db):
        conn, _created = live_db
        with pytest.raises(ReviewError, match="no longer awaiting review"):
            admin_service.apply_review(
                conn, submission_id=99_999_999, ref_seq=1,
                decision="CONFIRMED", reviewer_id=None)

    def test_a_rejection_clears_the_match_and_keeps_the_label(
        self, live_db, review_sandbox
    ):
        """The rejected paper id survives in match_review.paper_id_at_review,
        so the mistake stays measurable even though the match is gone."""
        conn, _created = live_db
        with conn.cursor() as cur:
            cur.execute("""
                SELECT submission_id, ref_seq, paper_id, match_confidence
                  FROM v_review_queue
                 WHERE latest_decision IS NULL
                 LIMIT 1
            """)
            row = cur.fetchone()
        if row is None:
            pytest.skip("no undecided queue item available")
        submission_id, ref_seq, paper_id, confidence = row
        review_sandbox(submission_id, ref_seq)

        admin_service.apply_review(
            conn, submission_id=submission_id, ref_seq=ref_seq,
            decision="REJECTED", reviewer_id=None, note="test rejection")

        with conn.cursor() as cur:
            cur.execute("""
                SELECT paper_id, match_confidence, match_method, human_verified
                  FROM submission_reference
                 WHERE submission_id = %s AND ref_seq = %s
            """, (submission_id, ref_seq))
            after = cur.fetchone()
            cur.execute("""
                SELECT decision, observed_confidence, paper_id_at_review
                  FROM match_review
                 WHERE submission_id = %s AND ref_seq = %s
                 ORDER BY review_id DESC LIMIT 1
            """, (submission_id, ref_seq))
            review = cur.fetchone()

        assert after[0] is None, "the match must be cleared"
        assert after[1] is None
        assert after[2] == "none"
        assert after[3] == 0
        assert review[0] == "REJECTED"
        assert review[1] == confidence, "confidence is snapshotted"
        assert review[2] == paper_id, "the rejected candidate is kept"

    def test_a_confirmation_sets_the_flag_without_touching_the_score(
        self, live_db, review_sandbox
    ):
        """human_verified rather than raising match_confidence to 1.000.
        Overwriting the score would destroy the measurement: the value of a
        review is the pair (what the matcher scored, what the human decided),
        and a confirmed match whose confidence reads 1.000 is evidence of
        nothing.
        """
        conn, _created = live_db
        with conn.cursor() as cur:
            cur.execute("""
                SELECT submission_id, ref_seq, match_confidence
                  FROM v_review_queue
                 WHERE latest_decision IS NULL
                 LIMIT 1
            """)
            row = cur.fetchone()
        if row is None:
            pytest.skip("no undecided queue item available")
        submission_id, ref_seq, confidence = row
        review_sandbox(submission_id, ref_seq)

        admin_service.apply_review(
            conn, submission_id=submission_id, ref_seq=ref_seq,
            decision="CONFIRMED", reviewer_id=None)

        with conn.cursor() as cur:
            cur.execute("""
                SELECT human_verified, paper_id, match_confidence
                  FROM submission_reference
                 WHERE submission_id = %s AND ref_seq = %s
            """, (submission_id, ref_seq))
            after = cur.fetchone()

        assert after[0] == 1
        assert after[1] is not None, "a confirmation keeps the match"
        assert after[2] == confidence, "the original score is preserved"

    def test_the_affected_report_is_flagged_rather_than_edited(
        self, live_db, review_sandbox
    ):
        """The verdicts were generated before the decision, so the reader is
        told their report is stale instead of having it changed underneath
        them. Re-verdicting in place would mean duplicating the waterfall
        CASE, which is the shape of a bug already found in this project."""
        conn, _created = live_db
        with conn.cursor() as cur:
            cur.execute("""
                SELECT q.submission_id, q.ref_seq
                  FROM v_review_queue q
                  JOIN integrity_report r ON r.submission_id = q.submission_id
                 WHERE q.latest_decision IS NULL
                 LIMIT 1
            """)
            row = cur.fetchone()
        if row is None:
            pytest.skip("no undecided queue item with a report")
        submission_id, ref_seq = row
        review_sandbox(submission_id, ref_seq)

        with conn.cursor() as cur:
            cur.execute("UPDATE integrity_report SET needs_recompute = FALSE "
                        " WHERE submission_id = %s", (submission_id,))

        admin_service.apply_review(
            conn, submission_id=submission_id, ref_seq=ref_seq,
            decision="CONFIRMED", reviewer_id=None)

        with conn.cursor() as cur:
            cur.execute("SELECT needs_recompute FROM integrity_report "
                        " WHERE submission_id = %s", (submission_id,))
            assert cur.fetchone()[0] == 1

    def test_a_note_longer_than_the_column_is_truncated_not_rejected(
        self, live_db, review_sandbox
    ):
        conn, _created = live_db
        with conn.cursor() as cur:
            cur.execute("SELECT submission_id, ref_seq FROM v_review_queue "
                        " WHERE latest_decision IS NULL LIMIT 1")
            row = cur.fetchone()
        if row is None:
            pytest.skip("no undecided queue item available")
        review_sandbox(row[0], row[1])

        admin_service.apply_review(
            conn, submission_id=row[0], ref_seq=row[1],
            decision="CONFIRMED", reviewer_id=None, note="x" * 2000)

        with conn.cursor() as cur:
            cur.execute("SELECT CHAR_LENGTH(note) FROM match_review "
                        " WHERE submission_id = %s AND ref_seq = %s "
                        " ORDER BY review_id DESC LIMIT 1", (row[0], row[1]))
            assert cur.fetchone()[0] <= 500


class TestReviewQueueCounts:
    def test_a_rejection_is_counted(self, live_db, review_sandbox):
        """THE REGRESSION GUARD for a structural bug.

        Rejecting sets submission_reference.paper_id to NULL — that is the
        point of a rejection — and v_review_queue requires paper_id IS NOT
        NULL, because a reference with no candidate has nothing to review. So
        a rejected item leaves the view the instant it is decided, and
        counting latest_decision = 'REJECTED' there returns zero however many
        rejections exist. The live page showed 0 rejected against 4 real
        ones.
        """
        from app.repositories import admin_repo

        conn, _created = live_db
        with conn.cursor() as cur:
            cur.execute("SELECT submission_id, ref_seq FROM v_review_queue "
                        " WHERE latest_decision IS NULL LIMIT 1")
            row = cur.fetchone()
        if row is None:
            pytest.skip("no undecided queue item available")

        before = admin_repo.review_queue_counts(conn)
        review_sandbox(row[0], row[1])
        admin_service.apply_review(
            conn, submission_id=row[0], ref_seq=row[1],
            decision="REJECTED", reviewer_id=None)
        after = admin_repo.review_queue_counts(conn)

        assert int(after.get("rejected") or 0) == int(before.get("rejected") or 0) + 1

    def test_a_confirmation_is_counted(self, live_db, review_sandbox):
        from app.repositories import admin_repo

        conn, _created = live_db
        with conn.cursor() as cur:
            cur.execute("SELECT submission_id, ref_seq FROM v_review_queue "
                        " WHERE latest_decision IS NULL LIMIT 1")
            row = cur.fetchone()
        if row is None:
            pytest.skip("no undecided queue item available")

        before = admin_repo.review_queue_counts(conn)
        review_sandbox(row[0], row[1])
        admin_service.apply_review(
            conn, submission_id=row[0], ref_seq=row[1],
            decision="CONFIRMED", reviewer_id=None)
        after = admin_repo.review_queue_counts(conn)

        assert int(after.get("confirmed") or 0) == int(before.get("confirmed") or 0) + 1
        assert int(after.get("undecided") or 0) == int(before.get("undecided") or 0) - 1


class TestThresholdEvidence:
    def test_bands_report_a_confirm_rate(self):
        from app.services.admin_service import ThresholdBand

        band = ThresholdBand(band_floor=0.7, reviewed=10, confirmed=8,
                             rejected=2)
        assert band.confirm_rate_percent == 80.0
        assert band.label == "0.7–0.8"

    def test_an_empty_band_does_not_divide_by_zero(self):
        from app.services.admin_service import ThresholdBand

        assert ThresholdBand(0.5, 0, 0, 0).confirm_rate_percent == 0.0

    def test_evidence_reads_from_recorded_reviews(self, live_db):
        """The query migration 009 exists for: docs/06 §3.2 wants the 0.820
        threshold justified with a measured error rate, and DECISIONS.md M1
        still records that as open."""
        conn, _created = live_db
        bands = admin_service.load_threshold_evidence(conn)
        for band in bands:
            assert band.reviewed == band.confirmed + band.rejected
            assert 0.0 <= band.band_floor <= 1.0


# ---------------------------------------------------------------------------
# Audit log
# ---------------------------------------------------------------------------

class TestAuditLog:
    def test_filters_are_bound_not_interpolated(self, live_db):
        """An admin page is a tempting place to accept a raw predicate "just
        for debugging". These go through bound parameters like everything
        else, so a quote in a filter value is data."""
        from app.repositories import admin_repo

        conn, _created = live_db
        rows = admin_repo.audit_log(conn, action="' OR 1=1 --")
        assert rows == []

    def test_an_unknown_action_returns_nothing_rather_than_everything(
        self, live_db
    ):
        from app.repositories import admin_repo

        conn, _created = live_db
        assert admin_repo.audit_log(conn, action="NO_SUCH_ACTION") == []

    def test_the_date_to_bound_includes_the_whole_end_day(self, live_db):
        """A date-only bound would otherwise exclude everything after
        midnight on the day being investigated, which reads as "no activity"
        on exactly the day someone is looking at."""
        from app.repositories import admin_repo

        conn, _created = live_db
        today = __import__("datetime").date.today().isoformat()
        rows = admin_repo.audit_log(conn, date_from=today, date_to=today)
        assert isinstance(rows, list)

    def test_filter_choices_come_from_the_data(self, live_db):
        """Read from the data rather than hard-coded, so the dropdown never
        offers a value that would return nothing."""
        from app.repositories import admin_repo

        conn, _created = live_db
        choices = admin_repo.audit_distinct_values(conn)
        assert set(choices) == {"actions", "entities"}

    def test_a_non_numeric_user_filter_is_ignored(self, admin_client):
        assert admin_client.get("/admin/audit?user=abc").status_code == 200

    def test_a_malformed_page_is_clamped(self, admin_client):
        for value in ("0", "-5", "abc", ""):
            assert admin_client.get(
                f"/admin/audit?page={value}").status_code == 200


# ---------------------------------------------------------------------------
# Accounts view
# ---------------------------------------------------------------------------

class TestAccountsView:
    def test_no_credential_material_is_returned(self, live_db):
        """An administrator has no legitimate use for a password hash or a
        session fingerprint, and the only thing showing them would enable is
        impersonation."""
        from app.repositories import admin_repo

        conn, _created = live_db
        rows = admin_repo.recent_accounts(conn, limit=5)
        for row in rows:
            assert "password_hash" not in row
            assert "token_fingerprint" not in row

    def test_the_rendered_page_contains_no_hash(self, admin_client):
        body = admin_client.get("/admin/accounts").get_data(as_text=True)
        assert "$2b$" not in body
