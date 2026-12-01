"""Integration tests for the graded triggers (docs/05 §8).

Triggers do not COMMIT, so these run inside the rolled-back `db` fixture.

The two that matter most:

  trg_after_insert_retraction      — the live demo: insert a retraction and watch
                                     a report go stale and an audit row appear,
                                     with the application doing nothing.
  trg_before_insert_report_item    — the no-false-clean rule enforced by the
                                     DATABASE, so it holds even if application
                                     code forgets it.
"""

from __future__ import annotations

from datetime import date

import pymysql
import pytest

# A trigger's SIGNAL SQLSTATE '45000' surfaces as MySQL error 1644
# (ER_SIGNAL_EXCEPTION), which PyMySQL raises as OperationalError rather than
# InternalError. Named here once so the intent is obvious at each use site.
SignalError = pymysql.err.OperationalError


def insert_retraction(cur, paper_id: int, nature: str, when: date | None,
                      *, record_id: str) -> int:
    cur.execute(
        "INSERT INTO retraction (paper_id, rw_record_id, nature, retraction_date, "
        "source) VALUES (%s, %s, %s, %s, 'retraction_watch')",
        (paper_id, record_id, nature, when),
    )
    return cur.lastrowid


def is_retracted(cur, paper_id: int) -> bool:
    cur.execute("SELECT is_retracted FROM paper WHERE paper_id = %s", (paper_id,))
    return bool(cur.fetchone()[0])


# ===========================================================================
# trg_after_insert_retraction
# ===========================================================================

class TestRetractionTriggerFlipsTheFlag:
    @pytest.mark.parametrize(
        "nature,expected",
        [
            ("Retraction", True),
            ("Expression of concern", True),
            ("Reinstatement", False),
        ],
    )
    def test_nature_sets_the_flag(self, db, nature, expected):
        with db.cursor() as cur:
            cur.execute(
                "INSERT INTO paper (title, is_retracted) VALUES ('Trigger target', %s)",
                (not expected,),  # start from the opposite state
            )
            paper_id = cur.lastrowid
            insert_retraction(cur, paper_id, nature, date(2024, 1, 1),
                              record_id=f"TRG-{nature[:4]}-{paper_id}")
            assert is_retracted(cur, paper_id) is expected

    def test_correction_changes_nothing(self, db):
        """A correction is a normal part of the research process, not an integrity
        problem. The trigger deliberately leaves is_retracted alone."""
        with db.cursor() as cur:
            cur.execute("INSERT INTO paper (title) VALUES ('Corrected paper')")
            paper_id = cur.lastrowid
            assert is_retracted(cur, paper_id) is False

            insert_retraction(cur, paper_id, "Correction", date(2024, 1, 1),
                              record_id=f"TRG-CORR-{paper_id}")
            assert is_retracted(cur, paper_id) is False

    def test_correction_does_not_unflag_a_retracted_paper(self, db):
        with db.cursor() as cur:
            cur.execute(
                "INSERT INTO paper (title, is_retracted) VALUES ('Retracted', TRUE)"
            )
            paper_id = cur.lastrowid
            insert_retraction(cur, paper_id, "Correction", date(2024, 6, 1),
                              record_id=f"TRG-CORR2-{paper_id}")
            assert is_retracted(cur, paper_id) is True

    def test_sets_retraction_checked_at(self, db):
        with db.cursor() as cur:
            cur.execute("INSERT INTO paper (title) VALUES ('Timestamped')")
            paper_id = cur.lastrowid
            insert_retraction(cur, paper_id, "Retraction", date(2024, 1, 1),
                              record_id=f"TRG-TS-{paper_id}")
            cur.execute(
                "SELECT retraction_checked_at FROM paper WHERE paper_id = %s",
                (paper_id,),
            )
            assert cur.fetchone()[0] is not None


class TestRetractionTriggerLatestNoticeWins:
    """The NOT EXISTS guard. Notices do not arrive in date order, and the paper's
    CURRENT status is decided by its LATEST notice, not by the most recent insert.
    """

    def test_reinstatement_after_retraction_unflags(self, db):
        with db.cursor() as cur:
            cur.execute("INSERT INTO paper (title) VALUES ('Reinstated paper')")
            paper_id = cur.lastrowid
            insert_retraction(cur, paper_id, "Retraction", date(2023, 1, 1),
                              record_id=f"TRG-L1-{paper_id}")
            assert is_retracted(cur, paper_id) is True

            insert_retraction(cur, paper_id, "Reinstatement", date(2024, 1, 1),
                              record_id=f"TRG-L2-{paper_id}")
            assert is_retracted(cur, paper_id) is False

    def test_retraction_after_reinstatement_reflags(self, db):
        with db.cursor() as cur:
            cur.execute("INSERT INTO paper (title) VALUES ('Re-retracted paper')")
            paper_id = cur.lastrowid
            insert_retraction(cur, paper_id, "Reinstatement", date(2023, 1, 1),
                              record_id=f"TRG-L3-{paper_id}")
            insert_retraction(cur, paper_id, "Retraction", date(2024, 1, 1),
                              record_id=f"TRG-L4-{paper_id}")
            assert is_retracted(cur, paper_id) is True

    def test_inserting_an_OLDER_notice_does_not_clobber_the_newer_one(self, db):
        """THE out-of-order case.

        A 2024 Reinstatement is already recorded. A 2020 Retraction then arrives
        from a backfill. Without the NOT EXISTS guard the trigger would flip
        is_retracted back to TRUE, reporting a reinstated paper as retracted —
        driven purely by insert order rather than by the facts.
        """
        with db.cursor() as cur:
            cur.execute("INSERT INTO paper (title) VALUES ('Out of order')")
            paper_id = cur.lastrowid

            insert_retraction(cur, paper_id, "Reinstatement", date(2024, 1, 1),
                              record_id=f"TRG-OO1-{paper_id}")
            assert is_retracted(cur, paper_id) is False

            # Older notice arrives late.
            insert_retraction(cur, paper_id, "Retraction", date(2020, 1, 1),
                              record_id=f"TRG-OO2-{paper_id}")
            assert is_retracted(cur, paper_id) is False, (
                "an older notice overwrote a newer one — the NOT EXISTS guard failed"
            )

    def test_notice_with_null_date_does_not_override_a_dated_one(self, db):
        """7,028 rows carry 'Date of Article and/or Notice Unknown'
        (data-inspection §4), so NULL dates are real. A notice with no date must
        not be treated as the newest."""
        with db.cursor() as cur:
            cur.execute("INSERT INTO paper (title) VALUES ('Null date case')")
            paper_id = cur.lastrowid

            insert_retraction(cur, paper_id, "Reinstatement", date(2024, 1, 1),
                              record_id=f"TRG-ND1-{paper_id}")
            insert_retraction(cur, paper_id, "Retraction", None,
                              record_id=f"TRG-ND2-{paper_id}")
            assert is_retracted(cur, paper_id) is False

    def test_all_notices_are_still_stored_regardless(self, db):
        """The guard affects only the cached flag. Every notice is preserved — we
        never discard upstream facts."""
        with db.cursor() as cur:
            cur.execute("INSERT INTO paper (title) VALUES ('History kept')")
            paper_id = cur.lastrowid
            for i, (nature, when) in enumerate([
                ("Retraction", date(2020, 1, 1)),
                ("Expression of concern", date(2021, 1, 1)),
                ("Reinstatement", date(2024, 1, 1)),
            ]):
                insert_retraction(cur, paper_id, nature, when,
                                  record_id=f"TRG-HIST-{paper_id}-{i}")
            cur.execute(
                "SELECT COUNT(*) FROM retraction WHERE paper_id = %s", (paper_id,)
            )
            assert cur.fetchone()[0] == 3
            assert is_retracted(cur, paper_id) is False


class TestRetractionTriggerMarksReportsStale:
    def test_report_citing_the_paper_is_flagged_for_recompute(self, db):
        """The live demo. Insert a retraction for a paper an existing report
        references, and the report is marked stale with no application code
        involved."""
        with db.cursor() as cur:
            cur.execute("INSERT INTO paper (title) VALUES ('Newly retracted')")
            paper_id = cur.lastrowid

            cur.execute(
                "INSERT INTO submission (public_id, source_kind) "
                "VALUES ('TRGSTALE00000000000000000A', 'paste_text')"
            )
            cur.execute(
                "INSERT INTO integrity_report (submission_id, public_id) "
                "VALUES (%s, 'TRGSTALERPT0000000000000A')", (cur.lastrowid,)
            )
            report_id = cur.lastrowid
            cur.execute(
                "INSERT INTO report_item (report_id, item_seq, paper_id, "
                "raw_reference, verdict, match_confidence) "
                "VALUES (%s, 1, %s, 'ref', 'CLEAN', 0.990)", (report_id, paper_id)
            )

            cur.execute(
                "SELECT needs_recompute FROM integrity_report WHERE report_id = %s",
                (report_id,),
            )
            assert cur.fetchone()[0] == 0

            insert_retraction(cur, paper_id, "Retraction", date(2024, 1, 1),
                              record_id=f"TRG-STALE-{paper_id}")

            cur.execute(
                "SELECT needs_recompute FROM integrity_report WHERE report_id = %s",
                (report_id,),
            )
            assert cur.fetchone()[0] == 1, "report was not flagged stale"

    def test_unrelated_reports_are_not_flagged(self, db):
        with db.cursor() as cur:
            cur.execute("INSERT INTO paper (title) VALUES ('Retracted one')")
            retracted_paper = cur.lastrowid
            cur.execute("INSERT INTO paper (title) VALUES ('Unrelated one')")
            other_paper = cur.lastrowid

            cur.execute(
                "INSERT INTO submission (public_id, source_kind) "
                "VALUES ('TRGUNREL00000000000000000A', 'paste_text')"
            )
            cur.execute(
                "INSERT INTO integrity_report (submission_id, public_id) "
                "VALUES (%s, 'TRGUNRELRPT0000000000000A')", (cur.lastrowid,)
            )
            report_id = cur.lastrowid
            cur.execute(
                "INSERT INTO report_item (report_id, item_seq, paper_id, "
                "raw_reference, verdict, match_confidence) "
                "VALUES (%s, 1, %s, 'ref', 'CLEAN', 0.990)",
                (report_id, other_paper),
            )

            insert_retraction(cur, retracted_paper, "Retraction", date(2024, 1, 1),
                              record_id=f"TRG-UNREL-{retracted_paper}")

            cur.execute(
                "SELECT needs_recompute FROM integrity_report WHERE report_id = %s",
                (report_id,),
            )
            assert cur.fetchone()[0] == 0

    def test_correction_also_marks_reports_stale(self, db):
        """Even a Correction invalidates a stored score, because the report's
        footer and item detail were computed against the old facts."""
        with db.cursor() as cur:
            cur.execute("INSERT INTO paper (title) VALUES ('Corrected cited')")
            paper_id = cur.lastrowid
            cur.execute(
                "INSERT INTO submission (public_id, source_kind) "
                "VALUES ('TRGCORRS00000000000000000A', 'paste_text')"
            )
            cur.execute(
                "INSERT INTO integrity_report (submission_id, public_id) "
                "VALUES (%s, 'TRGCORRSRPT0000000000000A')", (cur.lastrowid,)
            )
            report_id = cur.lastrowid
            cur.execute(
                "INSERT INTO report_item (report_id, item_seq, paper_id, "
                "raw_reference, verdict, match_confidence) "
                "VALUES (%s, 1, %s, 'ref', 'CLEAN', 0.990)", (report_id, paper_id)
            )
            insert_retraction(cur, paper_id, "Correction", date(2024, 1, 1),
                              record_id=f"TRG-CORRS-{paper_id}")
            cur.execute(
                "SELECT needs_recompute FROM integrity_report WHERE report_id = %s",
                (report_id,),
            )
            assert cur.fetchone()[0] == 1


class TestRetractionTriggerWritesAudit:
    def test_audit_row_is_written(self, db):
        with db.cursor() as cur:
            cur.execute("INSERT INTO paper (title) VALUES ('Audited')")
            paper_id = cur.lastrowid
            insert_retraction(cur, paper_id, "Retraction", date(2024, 1, 1),
                              record_id=f"TRG-AUD-{paper_id}")

            cur.execute(
                "SELECT action, entity, detail FROM audit_log "
                "WHERE entity = 'paper' AND entity_id = %s "
                "AND action = 'RETRACTION_INGESTED'", (str(paper_id),)
            )
            row = cur.fetchone()
        assert row is not None, "no audit row written"
        assert row[0] == "RETRACTION_INGESTED"
        assert "Retraction" in row[2]
        assert "retraction_watch" in row[2]

    def test_audit_detail_names_the_nature_and_source(self, db):
        with db.cursor() as cur:
            cur.execute("INSERT INTO paper (title) VALUES ('Audited EoC')")
            paper_id = cur.lastrowid
            insert_retraction(cur, paper_id, "Expression of concern",
                              date(2024, 1, 1), record_id=f"TRG-AUDE-{paper_id}")
            cur.execute(
                "SELECT detail FROM audit_log WHERE entity_id = %s "
                "AND action = 'RETRACTION_INGESTED'", (str(paper_id),)
            )
            detail = cur.fetchone()[0]
        assert "Expression of concern" in detail


class TestRetractionTriggerBulkBypass:
    def test_bulk_flag_skips_the_trigger_entirely(self, db):
        """Firing this trigger 72,831 times during the Retraction Watch import
        would run ~291,000 statements and write 72,831 audit rows, which is noise
        rather than an audit trail. The importer sets @ric_bulk_ingest and calls
        the set-based recompute_is_retracted() afterwards instead."""
        with db.cursor() as cur:
            cur.execute("INSERT INTO paper (title) VALUES ('Bulk loaded')")
            paper_id = cur.lastrowid

            cur.execute("SET @ric_bulk_ingest = 1")
            insert_retraction(cur, paper_id, "Retraction", date(2024, 1, 1),
                              record_id=f"TRG-BULK-{paper_id}")

            # Flag untouched, no audit row.
            assert is_retracted(cur, paper_id) is False
            cur.execute(
                "SELECT COUNT(*) FROM audit_log WHERE entity_id = %s "
                "AND action = 'RETRACTION_INGESTED'", (str(paper_id),)
            )
            assert cur.fetchone()[0] == 0

            cur.execute("SET @ric_bulk_ingest = 0")

    def test_trigger_resumes_when_the_flag_is_cleared(self, db):
        with db.cursor() as cur:
            cur.execute("SET @ric_bulk_ingest = 0")
            cur.execute("INSERT INTO paper (title) VALUES ('Normal path')")
            paper_id = cur.lastrowid
            insert_retraction(cur, paper_id, "Retraction", date(2024, 1, 1),
                              record_id=f"TRG-NORM-{paper_id}")
            assert is_retracted(cur, paper_id) is True

    def test_retraction_row_is_stored_even_when_the_trigger_is_skipped(self, db):
        """The bypass skips the SIDE EFFECTS, never the data."""
        with db.cursor() as cur:
            cur.execute("INSERT INTO paper (title) VALUES ('Bulk stored')")
            paper_id = cur.lastrowid
            cur.execute("SET @ric_bulk_ingest = 1")
            insert_retraction(cur, paper_id, "Retraction", date(2024, 1, 1),
                              record_id=f"TRG-BULKS-{paper_id}")
            cur.execute(
                "SELECT COUNT(*) FROM retraction WHERE paper_id = %s", (paper_id,)
            )
            assert cur.fetchone()[0] == 1
            cur.execute("SET @ric_bulk_ingest = 0")


# ===========================================================================
# trg_before_insert_report_item — the no-false-clean guarantee
# ===========================================================================

class TestNoFalseCleanOnInsert:
    def _report_id(self, cur, token: str) -> int:
        cur.execute(
            "INSERT INTO submission (public_id, source_kind) VALUES (%s, 'paste_text')",
            (token.ljust(26, "0")[:26],),
        )
        cur.execute(
            "INSERT INTO integrity_report (submission_id, public_id) VALUES (%s, %s)",
            (cur.lastrowid, ("R" + token).ljust(26, "0")[:26]),
        )
        return cur.lastrowid

    def test_clean_with_null_confidence_is_rejected(self, db):
        """docs/00 non-negotiable #1, enforced by the database rather than only by
        application code."""
        with db.cursor() as cur:
            report_id = self._report_id(cur, "NFCNULL")
            with pytest.raises(SignalError) as exc:
                cur.execute(
                    "INSERT INTO report_item (report_id, item_seq, raw_reference, "
                    "verdict, match_confidence) VALUES (%s, 1, 'ref', 'CLEAN', NULL)",
                    (report_id,),
                )
        assert "CLEAN verdict requires" in str(exc.value)
        assert exc.value.args[0] == 1644, "expected ER_SIGNAL_EXCEPTION"

    @pytest.mark.parametrize("confidence", [0.000, 0.500, 0.700, 0.819])
    def test_clean_below_threshold_is_rejected(self, db, confidence):
        with db.cursor() as cur:
            report_id = self._report_id(cur, f"NFCLO{int(confidence * 1000)}")
            with pytest.raises(SignalError):
                cur.execute(
                    "INSERT INTO report_item (report_id, item_seq, raw_reference, "
                    "verdict, match_confidence) VALUES (%s, 1, 'ref', 'CLEAN', %s)",
                    (report_id, confidence),
                )

    @pytest.mark.parametrize("confidence", [0.820, 0.900, 1.000])
    def test_clean_at_or_above_threshold_is_allowed(self, db, confidence):
        """0.820 is the inclusive M1 boundary."""
        with db.cursor() as cur:
            report_id = self._report_id(cur, f"NFCOK{int(confidence * 1000)}")
            cur.execute(
                "INSERT INTO report_item (report_id, item_seq, raw_reference, "
                "verdict, match_confidence) VALUES (%s, 1, 'ref', 'CLEAN', %s)",
                (report_id, confidence),
            )
            cur.execute(
                "SELECT verdict FROM report_item WHERE report_id = %s", (report_id,)
            )
            assert cur.fetchone()[0] == "CLEAN"

    @pytest.mark.parametrize(
        "verdict",
        ["UNVERIFIABLE", "RETRACTED", "CONCERN", "VENUE_FLAG", "CHAIN_RISK",
         "NOT_APPLICABLE"],
    )
    def test_other_verdicts_accept_null_confidence(self, db, verdict):
        """Only CLEAN is constrained. UNVERIFIABLE with NULL confidence is the
        normal, correct representation of 'we could not match this'."""
        with db.cursor() as cur:
            report_id = self._report_id(cur, f"NFC{verdict[:5]}")
            cur.execute(
                "INSERT INTO report_item (report_id, item_seq, raw_reference, "
                "verdict, match_confidence) VALUES (%s, 1, 'ref', %s, NULL)",
                (report_id, verdict),
            )
            cur.execute(
                "SELECT verdict FROM report_item WHERE report_id = %s", (report_id,)
            )
            assert cur.fetchone()[0] == verdict


class TestNoFalseCleanOnUpdate:
    """Without the UPDATE trigger the INSERT trigger is trivially bypassed:
    insert UNVERIFIABLE, then UPDATE it to CLEAN. A rule enforced on only one of
    the two write paths is not enforced.
    """

    def _item(self, cur, token: str, verdict="UNVERIFIABLE",
              confidence=None) -> tuple[int, int]:
        cur.execute(
            "INSERT INTO submission (public_id, source_kind) VALUES (%s, 'paste_text')",
            (token.ljust(26, "0")[:26],),
        )
        cur.execute(
            "INSERT INTO integrity_report (submission_id, public_id) VALUES (%s, %s)",
            (cur.lastrowid, ("R" + token).ljust(26, "0")[:26]),
        )
        report_id = cur.lastrowid
        cur.execute(
            "INSERT INTO report_item (report_id, item_seq, raw_reference, verdict, "
            "match_confidence) VALUES (%s, 1, 'ref', %s, %s)",
            (report_id, verdict, confidence),
        )
        return report_id, 1

    def test_updating_to_clean_with_null_confidence_is_rejected(self, db):
        with db.cursor() as cur:
            report_id, seq = self._item(cur, "UPDNULL")
            with pytest.raises(SignalError) as exc:
                cur.execute(
                    "UPDATE report_item SET verdict = 'CLEAN' "
                    "WHERE report_id = %s AND item_seq = %s", (report_id, seq)
                )
        assert "CLEAN verdict requires" in str(exc.value)

    def test_updating_to_clean_with_low_confidence_is_rejected(self, db):
        with db.cursor() as cur:
            report_id, seq = self._item(cur, "UPDLOW", confidence=0.400)
            with pytest.raises(SignalError):
                cur.execute(
                    "UPDATE report_item SET verdict = 'CLEAN' "
                    "WHERE report_id = %s AND item_seq = %s", (report_id, seq)
                )

    def test_updating_to_clean_with_sufficient_confidence_is_allowed(self, db):
        with db.cursor() as cur:
            report_id, seq = self._item(cur, "UPDOK", confidence=0.950)
            cur.execute(
                "UPDATE report_item SET verdict = 'CLEAN' "
                "WHERE report_id = %s AND item_seq = %s", (report_id, seq)
            )
            cur.execute(
                "SELECT verdict FROM report_item WHERE report_id = %s", (report_id,)
            )
            assert cur.fetchone()[0] == "CLEAN"

    def test_raising_confidence_and_verdict_together_is_allowed(self, db):
        with db.cursor() as cur:
            report_id, seq = self._item(cur, "UPDBOTH")
            cur.execute(
                "UPDATE report_item SET verdict = 'CLEAN', match_confidence = 0.990 "
                "WHERE report_id = %s AND item_seq = %s", (report_id, seq)
            )
            cur.execute(
                "SELECT verdict, match_confidence FROM report_item "
                "WHERE report_id = %s", (report_id,)
            )
            verdict, confidence = cur.fetchone()
        assert verdict == "CLEAN"
        assert float(confidence) == pytest.approx(0.990)


# ===========================================================================
# trg_audit_report_access
# ===========================================================================

class TestAuditReportAccess:
    def test_recording_an_access_writes_an_audit_row(self, db):
        """MySQL has no BEFORE SELECT trigger, so read access is recorded by an
        explicit write into report_access, and this trigger derives the audit
        entry from it."""
        with db.cursor() as cur:
            cur.execute(
                "INSERT INTO app_user (public_id, email, password_hash) "
                "VALUES ('AUDITUSER0000000000000000', 'audit@example.test', 'x')"
            )
            user_id = cur.lastrowid
            cur.execute(
                "INSERT INTO submission (public_id, user_id, source_kind) "
                "VALUES ('AUDITSUB00000000000000000', %s, 'paste_text')", (user_id,)
            )
            cur.execute(
                "INSERT INTO integrity_report (submission_id, public_id) "
                "VALUES (%s, 'AUDITRPT00000000000000000')", (cur.lastrowid,)
            )
            report_id = cur.lastrowid

            cur.execute(
                "INSERT INTO report_access (report_id, user_id) VALUES (%s, %s)",
                (report_id, user_id),
            )

            cur.execute(
                "SELECT user_id, action, entity, entity_id FROM audit_log "
                "WHERE action = 'REPORT_VIEWED' AND entity_id = %s",
                (str(report_id),),
            )
            row = cur.fetchone()
        assert row is not None, "no audit row written for report access"
        assert row[0] == user_id
        assert row[2] == "integrity_report"

    def test_anonymous_access_is_logged_with_null_user(self, db):
        with db.cursor() as cur:
            cur.execute(
                "INSERT INTO submission (public_id, source_kind) "
                "VALUES ('AUDITANON0000000000000000', 'paste_text')"
            )
            cur.execute(
                "INSERT INTO integrity_report (submission_id, public_id) "
                "VALUES (%s, 'AUDITANONRPT000000000000')", (cur.lastrowid,)
            )
            report_id = cur.lastrowid
            cur.execute(
                "INSERT INTO report_access (report_id, user_id) VALUES (%s, NULL)",
                (report_id,),
            )
            cur.execute(
                "SELECT user_id FROM audit_log WHERE action = 'REPORT_VIEWED' "
                "AND entity_id = %s", (str(report_id),)
            )
            assert cur.fetchone()[0] is None
