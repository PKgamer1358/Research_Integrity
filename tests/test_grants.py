"""Tests for the GRANT/REVOKE privilege separation (docs/05 §11).

docs/05 §11 is blunt about why these matter: "connect as ric_web and try
DROP TABLE paper. Watch it fail. That single demonstration is worth more than the
GRANT statements sitting in a file."

So these tests do exactly that, as real connections rather than by reading
information_schema. A grant that looks right and behaves wrong is still wrong.

Skips cleanly when the roles have not been created yet (migration 004) or when the
reader user has not been set up (scripts/setup_db_users.py).
"""

from __future__ import annotations

import os

import pymysql
import pytest
from dotenv import load_dotenv

from app.repositories.db import PROJECT_ROOT


# ---------------------------------------------------------------------------
# Connection helpers that skip rather than fail when setup is incomplete
# ---------------------------------------------------------------------------

def _base_kwargs() -> dict:
    load_dotenv(PROJECT_ROOT / ".env")
    return {
        "host": os.environ.get("MYSQL_HOST", "127.0.0.1"),
        "port": int(os.environ.get("MYSQL_PORT", "3306")),
        "database": os.environ.get("MYSQL_DB", "ric"),
        "charset": "utf8mb4",
        "autocommit": True,
        "connect_timeout": 5,
    }


@pytest.fixture(scope="module")
def app_conn():
    """A connection as the application user (ric_app role)."""
    load_dotenv(PROJECT_ROOT / ".env")
    password = os.environ.get("MYSQL_PASSWORD", "")
    user = os.environ.get("MYSQL_USER", "ric_web")
    if not password:
        pytest.skip("MYSQL_PASSWORD not set")
    try:
        conn = pymysql.connect(user=user, password=password, **_base_kwargs())
    except Exception as exc:
        pytest.skip(f"cannot connect as {user}: {type(exc).__name__}")
    yield conn
    conn.close()


@pytest.fixture(scope="module")
def admin_conn():
    """A root connection, for reading mysql.procs_priv.

    The application user deliberately cannot read the grant tables, so
    checking which privileges exist has to be done as root.
    """
    load_dotenv(PROJECT_ROOT / ".env")
    password = os.environ.get("MYSQL_ROOT_PASSWORD", "")
    if not password:
        pytest.skip("MYSQL_ROOT_PASSWORD not set")
    try:
        conn = pymysql.connect(user="root", password=password, **_base_kwargs())
    except Exception as exc:
        pytest.skip(f"cannot connect as root: {type(exc).__name__}")
    yield conn
    conn.close()


@pytest.fixture(scope="module")
def reader_conn():
    """A connection as the read-only query user (ric_reader role)."""
    load_dotenv(PROJECT_ROOT / ".env")
    password = os.environ.get("MYSQL_READER_PASSWORD", "")
    user = os.environ.get("MYSQL_READER_USER", "ric_query")
    if not password:
        pytest.skip(
            "MYSQL_READER_PASSWORD not set — run scripts/setup_db_users.py"
        )
    try:
        conn = pymysql.connect(user=user, password=password, **_base_kwargs())
    except Exception as exc:
        pytest.skip(f"cannot connect as {user}: {type(exc).__name__}")
    yield conn
    conn.close()


def assert_denied(conn, sql: str, *, label: str) -> None:
    """Assert a statement is refused by the server, not merely unused."""
    with conn.cursor() as cur:
        with pytest.raises(pymysql.err.MySQLError) as exc:
            cur.execute(sql)
    message = str(exc.value)
    assert "denied" in message.lower() or "command denied" in message.lower(), (
        f"{label} failed, but not with a privilege error: {message}"
    )


# ===========================================================================
# The roles exist
# ===========================================================================

class TestRolesExist:
    @pytest.mark.parametrize("role", ["ric_reader", "ric_app", "ric_admin"])
    def test_role_was_created(self, db, role):
        with db.cursor() as cur:
            cur.execute(
                "SELECT COUNT(*) FROM mysql.user WHERE user = %s", (role,)
            )
            if cur.fetchone()[0] == 0:
                pytest.skip("migration 004 has not been applied")

    def test_app_user_holds_the_ric_app_role(self, db):
        load_dotenv(PROJECT_ROOT / ".env")
        user = os.environ.get("MYSQL_USER", "ric_web")
        with db.cursor() as cur:
            cur.execute(
                "SELECT COUNT(*) FROM mysql.role_edges "
                "WHERE to_user = %s AND from_user = 'ric_app'", (user,)
            )
            assert cur.fetchone()[0] == 1, f"{user} does not hold the ric_app role"


# ===========================================================================
# ric_app — the application user
# ===========================================================================

class TestApplicationUserCanDoItsJob:
    def test_can_select(self, app_conn):
        with app_conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM paper")
            assert cur.fetchone()[0] >= 0

    def test_can_insert_and_update(self, app_conn):
        """The ingest pipeline needs both. Cleaned up via an admin connection,
        since ric_app deliberately cannot DELETE from paper."""
        from app.repositories import db as dbmod

        with app_conn.cursor() as cur:
            cur.execute(
                "INSERT INTO paper (doi, title) VALUES "
                "('10.9999/grant-test-insert', 'Grant test')"
            )
            paper_id = cur.lastrowid
            cur.execute(
                "UPDATE paper SET pub_year = 2026 WHERE paper_id = %s", (paper_id,)
            )
            cur.execute("SELECT pub_year FROM paper WHERE paper_id = %s", (paper_id,))
            assert cur.fetchone()[0] == 2026

        admin = dbmod.connect_admin(autocommit=True)
        try:
            with admin.cursor() as cur:
                cur.execute("DELETE FROM paper WHERE paper_id = %s", (paper_id,))
        finally:
            admin.close()

    def test_can_execute_the_granted_procedures(self, app_conn):
        """EXECUTE is granted per routine, not wholesale on the schema."""
        with app_conn.cursor() as cur:
            cur.execute("CALL sp_recompute_stale_reports(@n)")
            cur.execute("SELECT @n")
            assert cur.fetchone()[0] is not None

    def test_can_read_the_owner_scoped_view(self, app_conn):
        """Requires both SELECT on the view and EXECUTE on ric_current_user_id."""
        with app_conn.cursor() as cur:
            cur.execute("SET @ric_user_id = NULL")
            cur.execute("SELECT COUNT(*) FROM v_user_reports")
            assert cur.fetchone()[0] == 0

    def test_can_delete_submissions_for_retention(self, app_conn):
        """DECISIONS.md A11/A11b retention purges delete submissions, and
        everything downstream cascades."""
        with app_conn.cursor() as cur:
            cur.execute(
                "INSERT INTO submission (public_id, source_kind) "
                "VALUES ('GRANTRETENTION00000000000', 'paste_text')"
            )
            submission_id = cur.lastrowid
            cur.execute(
                "DELETE FROM submission WHERE submission_id = %s", (submission_id,)
            )
            cur.execute(
                "SELECT COUNT(*) FROM submission WHERE submission_id = %s",
                (submission_id,),
            )
            assert cur.fetchone()[0] == 0


class TestApplicationUserIsConstrained:
    def test_cannot_drop_a_table(self, app_conn):
        """docs/05 §11's headline demonstration."""
        assert_denied(app_conn, "DROP TABLE paper", label="DROP TABLE paper")

    def test_cannot_create_a_table(self, app_conn):
        assert_denied(
            app_conn, "CREATE TABLE grant_probe (id INT)", label="CREATE TABLE"
        )

    def test_cannot_alter_a_table(self, app_conn):
        assert_denied(
            app_conn, "ALTER TABLE paper ADD COLUMN probe INT", label="ALTER TABLE"
        )

    def test_cannot_truncate_a_table(self, app_conn):
        assert_denied(app_conn, "TRUNCATE TABLE audit_log", label="TRUNCATE")

    def test_cannot_delete_papers(self, app_conn):
        """The corpus is 69,787 rows that took a 48-second ingest to build. A
        buggy or injected DELETE must not be able to destroy it, so the
        application simply never holds that privilege."""
        assert_denied(
            app_conn,
            "DELETE FROM paper WHERE paper_id = 999999999",
            label="DELETE FROM paper",
        )

    def test_cannot_delete_retractions(self, app_conn):
        assert_denied(
            app_conn,
            "DELETE FROM retraction WHERE retraction_id = 999999999",
            label="DELETE FROM retraction",
        )

    def test_cannot_delete_audit_log_entries(self, app_conn):
        """An audit trail the application can erase is not an audit trail."""
        assert_denied(
            app_conn,
            "DELETE FROM audit_log WHERE audit_id = 999999999",
            label="DELETE FROM audit_log",
        )

    def test_cannot_create_users_or_grant_privileges(self, app_conn):
        with app_conn.cursor() as cur:
            with pytest.raises(pymysql.err.MySQLError):
                cur.execute("CREATE USER 'probe'@'%%' IDENTIFIED BY %s", ("x",))


# ===========================================================================
# ric_reader — the NL->SQL console connection
# ===========================================================================

class TestReaderCanRead:
    @pytest.mark.parametrize(
        "table",
        ["paper", "citation", "retraction", "retraction_reason",
         "reason_vocabulary", "venue", "venue_listing", "author", "authorship"],
    )
    def test_can_select_bibliographic_tables(self, reader_conn, table):
        with reader_conn.cursor() as cur:
            cur.execute(f"SELECT COUNT(*) FROM {table}")
            assert cur.fetchone()[0] >= 0

    def test_can_read_the_venue_aggregate_view(self, reader_conn):
        """Safe to expose: counts and list membership only, no ranking
        (DECISIONS.md G4)."""
        with reader_conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM v_venue_risk")
            assert cur.fetchone()[0] >= 0


class TestReaderCannotWrite:
    """Defence in depth for the NL->SQL console (docs/05 §10), which builds queries
    dynamically and is the application's highest-risk injection surface. Even a
    total failure of the identifier allowlist cannot modify data through this
    connection.
    """

    def test_cannot_insert(self, reader_conn):
        assert_denied(
            reader_conn,
            "INSERT INTO paper (title) VALUES ('injected')",
            label="INSERT",
        )

    def test_cannot_update(self, reader_conn):
        assert_denied(
            reader_conn,
            "UPDATE paper SET title = 'injected' WHERE paper_id = 1",
            label="UPDATE",
        )

    def test_cannot_delete(self, reader_conn):
        assert_denied(
            reader_conn,
            "DELETE FROM paper WHERE paper_id = 1",
            label="DELETE",
        )

    def test_cannot_drop(self, reader_conn):
        assert_denied(reader_conn, "DROP TABLE paper", label="DROP TABLE")

    def test_the_classic_injection_payload_cannot_drop_anything(self, reader_conn):
        """`'; DROP TABLE paper; --` is the payload docs/05 §10 names.

        Two independent defences must both hold: the query builder parameterises
        values (tested separately in Phase 6), AND this connection lacks DROP
        entirely. This test covers the second. The schema must be intact
        afterwards.
        """
        with reader_conn.cursor() as cur:
            with pytest.raises(pymysql.err.MySQLError):
                cur.execute("DROP TABLE paper")
            # The table is still there.
            cur.execute("SELECT COUNT(*) FROM paper")
            assert cur.fetchone()[0] > 0


class TestReaderCannotSeeUserData:
    """The reason ric_reader exists as a separate role rather than reusing
    ric_app. Even a fully successful injection against the NL->SQL console cannot
    reach an email address or someone's reference list.
    """

    @pytest.mark.parametrize(
        "table",
        ["app_user", "submission", "integrity_report", "report_item",
         "report_access", "audit_log", "submission_reference"],
    )
    def test_user_tables_are_unreachable(self, reader_conn, table):
        assert_denied(
            reader_conn, f"SELECT * FROM {table} LIMIT 1", label=f"SELECT {table}"
        )

    def test_cannot_reach_emails_through_the_owner_scoped_view(self, reader_conn):
        """v_user_reports joins submission, which ric_reader cannot read."""
        assert_denied(
            reader_conn,
            "SELECT * FROM v_user_reports LIMIT 1",
            label="SELECT v_user_reports",
        )

    def test_cannot_read_the_mysql_user_table(self, reader_conn):
        assert_denied(
            reader_conn,
            "SELECT user, authentication_string FROM mysql.user LIMIT 1",
            label="SELECT mysql.user",
        )


# ---------------------------------------------------------------------------
# Routine grants surviving a replacement
# ---------------------------------------------------------------------------

# Every routine the application is granted EXECUTE on, per migration 004.
APP_ROUTINES = (
    "sp_generate_report",
    "sp_ingest_paper",
    "sp_recompute_report_risk",
    "sp_recompute_stale_reports",
    "ric_current_user_id",
)


class TestRoutineGrantsSurviveReplacement:
    """DROP PROCEDURE takes the routine's EXECUTE grants with it.

    MySQL keys mysql.procs_priv by routine NAME, so dropping a routine deletes
    its privilege rows. A migration that replaces a procedure therefore has to
    re-grant EXECUTE, and migration 005 did not — it dropped and recreated
    sp_generate_report, leaving the application unable to call the single most
    load-bearing routine in the project with

        ERROR 1370: execute command denied to user 'ric_web'@'%'
                    for routine 'ric.sp_generate_report'

    Nothing warned. The migration applied cleanly, the procedure was present
    and correct in information_schema.ROUTINES, every other routine kept its
    grant, and the suite passed — because the one EXECUTE test above happens
    to call sp_recompute_stale_reports, which was never dropped. Migration 006
    restores the grant; these tests are what make the next such omission fail
    here rather than in a demonstration.
    """

    def test_every_app_routine_still_holds_its_grant(self, admin_conn):
        """The cheap structural check, over all five routines at once.

        Reading procs_priv is exactly the kind of check this module otherwise
        avoids, but here it is the point: the privilege row is the thing that
        went missing, and enumerating all five is what the behavioural test
        below cannot do without side effects.
        """
        with admin_conn.cursor() as cur:
            cur.execute(
                "SELECT Routine_name FROM mysql.procs_priv "
                "WHERE Db = %s AND Proc_priv LIKE %s",
                (os.environ.get("MYSQL_DB", "ric"), "%Execute%"),
            )
            granted = {row[0] for row in cur.fetchall()}

        missing = set(APP_ROUTINES) - granted
        assert not missing, (
            f"routines with no EXECUTE grant: {sorted(missing)}. A migration "
            f"that replaces a routine must re-grant EXECUTE on it."
        )

    def test_the_app_user_can_actually_call_sp_generate_report(self, app_conn):
        """The behavioural half, in this module's own idiom.

        Called with a submission_id that does not exist, so it is the
        PRIVILEGE being tested and nothing is written. A missing grant raises
        1370 before the procedure body runs at all; with the grant in place
        the call gets far enough to fail on the data instead, or to succeed.
        Any error other than 1370 therefore passes.
        """
        with app_conn.cursor() as cur:
            try:
                cur.execute("CALL sp_generate_report(%s, %s)", (-1, 2))
            except pymysql.err.MySQLError as exc:
                code = exc.args[0]
                assert code != 1370, (
                    "ric_web has no EXECUTE on sp_generate_report — a "
                    "migration that replaced it did not re-grant. See "
                    "migrations/006_regrant_replaced_routine.sql."
                )
