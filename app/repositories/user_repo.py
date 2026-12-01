"""SQL for accounts and sessions.

Per docs/04 §3 this module is the ONLY place these queries exist, and every
value is a bound parameter.

THE OWNERSHIP RULE (docs/12 §3). Every read and write that touches user data
carries the owner in its WHERE clause. There is no function here that fetches
a row by its id alone and leaves the caller to check who owns it, because
that design leaks somebody's data the first time a caller forgets — and
returning nothing is the only failure mode worth having.
"""

from __future__ import annotations

from typing import Any


def _rows(cur) -> list[dict]:
    columns = [c[0] for c in cur.description]
    return [dict(zip(columns, row)) for row in cur.fetchall()]


def _one(cur) -> dict | None:
    rows = _rows(cur)
    return rows[0] if rows else None


# ---------------------------------------------------------------------------
# Accounts
# ---------------------------------------------------------------------------

def create_user(conn, *, public_id: str, email: str, password_hash: str,
                display_name: str | None = None) -> int:
    """Insert an account and return its user_id."""
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO app_user (public_id, email, password_hash, display_name) "
            "VALUES (%s, %s, %s, %s)",
            (public_id, email, password_hash, display_name),
        )
        return cur.lastrowid


def find_by_email(conn, email: str) -> dict | None:
    """Look up an account for login.

    Returns the password hash, so the caller must not pass this anywhere near
    a template or a log (docs/12 §7.2).
    """
    with conn.cursor() as cur:
        cur.execute(
            "SELECT user_id, public_id, email, password_hash, display_name, "
            "       is_email_verified, role, created_at, last_login_at "
            "  FROM app_user WHERE email = %s",
            (email,),
        )
        return _one(cur)


def email_exists(conn, email: str) -> bool:
    with conn.cursor() as cur:
        cur.execute("SELECT 1 FROM app_user WHERE email = %s", (email,))
        return cur.fetchone() is not None


def find_by_id(conn, user_id: int) -> dict | None:
    """Load an account WITHOUT its password hash.

    Deliberately separate from find_by_email: this is what a request handler
    uses on every authenticated page, and the hash has no business travelling
    into that code path at all.
    """
    with conn.cursor() as cur:
        cur.execute(
            "SELECT user_id, public_id, email, display_name, "
            "       is_email_verified, role, created_at, last_login_at "
            "  FROM app_user WHERE user_id = %s",
            (user_id,),
        )
        return _one(cur)


def find_credentials_by_id(conn, user_id: int) -> dict | None:
    """Load the password hash for an already-authenticated user.

    Separate from find_by_id, which deliberately excludes the hash. This
    exists only for the re-authentication steps — changing a password and
    deleting an account — where the current password must be proved again
    even though a session is open, because the session may be the attacker's.
    """
    with conn.cursor() as cur:
        cur.execute(
            "SELECT user_id, email, password_hash FROM app_user WHERE user_id = %s",
            (user_id,),
        )
        return _one(cur)


def touch_last_login(conn, user_id: int) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE app_user SET last_login_at = NOW() WHERE user_id = %s",
            (user_id,),
        )


def update_display_name(conn, user_id: int, display_name: str | None) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE app_user SET display_name = %s WHERE user_id = %s",
            (display_name, user_id),
        )


def update_password_hash(conn, user_id: int, password_hash: str) -> None:
    """Set a new password hash.

    The caller must also delete the user's sessions — docs/12 §2 requires all
    sessions to be invalidated when a password changes, because a password
    change is usually a response to suspecting someone else has access.
    """
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE app_user SET password_hash = %s WHERE user_id = %s",
            (password_hash, user_id),
        )


def delete_user(conn, user_id: int) -> int:
    """Erase an account. Returns rows deleted (0 or 1).

    One statement, because the schema does the rest. submission.user_id is ON
    DELETE CASCADE, so submissions, their references, every integrity_report,
    its report_items and report_access rows all go with it — and user_session
    too (migration 008).

    audit_log.user_id and report_access.user_id are ON DELETE SET NULL
    instead, which is the resolution of a real conflict rather than an
    inconsistency: DPDP requires erasure on request (docs/12 §7.3) while the
    same section requires security logs to be kept for at least a year. SET
    NULL satisfies both — the log entry survives as evidence that an action
    happened, with the actor de-identified.
    """
    with conn.cursor() as cur:
        cur.execute("DELETE FROM app_user WHERE user_id = %s", (user_id,))
        return cur.rowcount


# ---------------------------------------------------------------------------
# Sessions
# ---------------------------------------------------------------------------

def create_session(conn, *, token_fingerprint: str, user_id: int,
                   absolute_days: int, ip_hash: str | None,
                   user_agent: str | None) -> int:
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO user_session "
            "  (token_fingerprint, user_id, absolute_expires_at, ip_hash, user_agent) "
            "VALUES (%s, %s, NOW() + INTERVAL %s DAY, %s, %s)",
            (token_fingerprint, user_id, absolute_days, ip_hash,
             (user_agent or "")[:255] or None),
        )
        return cur.lastrowid


def find_live_session(conn, token_fingerprint: str, *, idle_days: int) -> dict | None:
    """Resolve a session token fingerprint to its account, or None.

    BOTH expiry rules are in the WHERE clause, not checked afterwards in
    Python. An expired session must be indistinguishable from a forged one,
    and the way to guarantee that is for the query to return no row in either
    case — there is then no state in which the application holds an expired
    session object and has to remember what to do with it.

    Joins app_user so one query answers "is this session valid and who is
    it", which is what every authenticated request needs.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT s.session_id, s.user_id, s.created_at, s.last_seen_at,
                   s.absolute_expires_at,
                   u.public_id, u.email, u.display_name, u.role,
                   u.is_email_verified
              FROM user_session s
              JOIN app_user u ON u.user_id = s.user_id
             WHERE s.token_fingerprint   = %s
               AND s.absolute_expires_at > NOW()
               AND s.last_seen_at        > (NOW() - INTERVAL %s DAY)
            """,
            (token_fingerprint, idle_days),
        )
        return _one(cur)


def touch_session(conn, session_id: int) -> None:
    """Push the idle timeout out.

    Only last_seen_at moves; absolute_expires_at is never touched, so
    continuous activity cannot keep a session alive past 30 days.
    """
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE user_session SET last_seen_at = NOW() WHERE session_id = %s",
            (session_id,),
        )


def delete_session(conn, token_fingerprint: str) -> int:
    """Log out one session, server-side."""
    with conn.cursor() as cur:
        cur.execute(
            "DELETE FROM user_session WHERE token_fingerprint = %s",
            (token_fingerprint,),
        )
        return cur.rowcount


def delete_sessions_for_user(conn, user_id: int,
                             *, except_fingerprint: str | None = None) -> int:
    """Sign out everywhere, optionally keeping the current session.

    Used by "sign out other devices" and, with no exception, after a password
    change.
    """
    with conn.cursor() as cur:
        if except_fingerprint:
            cur.execute(
                "DELETE FROM user_session "
                " WHERE user_id = %s AND token_fingerprint <> %s",
                (user_id, except_fingerprint),
            )
        else:
            cur.execute(
                "DELETE FROM user_session WHERE user_id = %s", (user_id,)
            )
        return cur.rowcount


def sessions_for_user(conn, user_id: int, *, idle_days: int) -> list[dict]:
    """Live sessions, for the account page's device list.

    Returns no fingerprint. The caller matches the current session by
    comparing the fingerprint it already holds against session_id, so the
    lookup key for every OTHER session never reaches the template layer.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT session_id, created_at, last_seen_at, absolute_expires_at,
                   ip_hash, user_agent
              FROM user_session
             WHERE user_id = %s
               AND absolute_expires_at > NOW()
               AND last_seen_at        > (NOW() - INTERVAL %s DAY)
             ORDER BY last_seen_at DESC
            """,
            (user_id, idle_days),
        )
        return _rows(cur)


def session_id_for_fingerprint(conn, token_fingerprint: str) -> int | None:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT session_id FROM user_session WHERE token_fingerprint = %s",
            (token_fingerprint,),
        )
        row = cur.fetchone()
        return int(row[0]) if row else None


def delete_session_by_id(conn, session_id: int, user_id: int) -> int:
    """Revoke one session from the account page.

    user_id is in the WHERE clause, so a tampered session_id from the form
    cannot revoke somebody else's session. docs/12 §3: ownership belongs in
    the query, not in a check beside it.
    """
    with conn.cursor() as cur:
        cur.execute(
            "DELETE FROM user_session WHERE session_id = %s AND user_id = %s",
            (session_id, user_id),
        )
        return cur.rowcount


def purge_expired_sessions(conn, *, idle_days: int) -> int:
    with conn.cursor() as cur:
        cur.execute("CALL sp_purge_expired_sessions(%s, @deleted)", (idle_days,))
        cur.execute("SELECT @deleted")
        row = cur.fetchone()
        return int(row[0] or 0)


# ---------------------------------------------------------------------------
# Session scoping for the owner-scoped view
# ---------------------------------------------------------------------------

def set_acting_user(conn, user_id: int | None) -> None:
    """Set @ric_user_id, which v_user_reports filters on.

    This is what makes the database-level ownership control live rather than
    decorative. ric_current_user_id() reads this variable, v_user_reports
    calls that function in its WHERE clause, and with the variable unset the
    comparison is NULL so the view yields zero rows. Forgetting to call this
    produces an empty page, never somebody else's data.
    """
    with conn.cursor() as cur:
        cur.execute("SET @ric_user_id = %s", (user_id,))


# ---------------------------------------------------------------------------
# Data-subject export (docs/12 §7.3)
# ---------------------------------------------------------------------------

def export_account(conn, user_id: int) -> dict | None:
    """The account record itself, without the password hash.

    The hash is excluded on purpose. It is the user's own data in a literal
    sense, but it is a credential, and handing it out in a downloadable file
    turns a DPDP access request into an offline cracking target. docs/12 §2
    says "never store a recoverable form"; exporting the hash would undercut
    that for no benefit to the person asking.
    """
    with conn.cursor() as cur:
        cur.execute(
            "SELECT public_id, email, display_name, is_email_verified, role, "
            "       created_at, last_login_at "
            "  FROM app_user WHERE user_id = %s",
            (user_id,),
        )
        return _one(cur)


def export_submissions(conn, user_id: int) -> list[dict]:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT public_id, source_kind, status, requested_depth,
                   progress_pct, created_at, completed_at
              FROM submission
             WHERE user_id = %s
             ORDER BY created_at
            """,
            (user_id,),
        )
        return _rows(cur)


def export_references(conn, user_id: int) -> list[dict]:
    """The user's own pasted reference strings.

    Scoped through submission.user_id rather than by collecting submission
    ids in Python and passing them back — one query, and the ownership
    predicate cannot be dropped on the way.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT s.public_id AS submission_public_id,
                   sr.ref_seq, sr.raw_reference, sr.reference_type,
                   sr.match_confidence, sr.match_method, sr.matched_at
              FROM submission_reference sr
              JOIN submission s ON s.submission_id = sr.submission_id
             WHERE s.user_id = %s
             ORDER BY s.created_at, sr.ref_seq
            """,
            (user_id,),
        )
        return _rows(cur)


def export_reports(conn, user_id: int) -> list[dict]:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT s.public_id AS submission_public_id,
                   r.public_id AS report_public_id,
                   r.summary_risk_score, r.risk_band, r.max_depth_used,
                   r.nodes_visited, r.method_version, r.is_partial,
                   r.needs_recompute, r.rw_data_asof, r.created_at
              FROM integrity_report r
              JOIN submission s ON s.submission_id = r.submission_id
             WHERE s.user_id = %s
             ORDER BY r.created_at
            """,
            (user_id,),
        )
        return _rows(cur)


def export_report_items(conn, user_id: int) -> list[dict]:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT r.public_id AS report_public_id,
                   i.item_seq, i.verdict, i.risk_score, i.raw_reference,
                   i.reference_type, i.match_confidence, i.match_method,
                   i.chain_retracted_d1, i.chain_retracted_d2,
                   i.chain_retracted_d3, i.details_json
              FROM report_item i
              JOIN integrity_report r ON r.report_id = i.report_id
              JOIN submission s       ON s.submission_id = r.submission_id
             WHERE s.user_id = %s
             ORDER BY r.created_at, i.item_seq
            """,
            (user_id,),
        )
        return _rows(cur)


def export_audit_log(conn, user_id: int) -> list[dict]:
    """Actions recorded against this account.

    Included because DPDP's access right covers what was done with the
    person's data, not only the data itself — and because a user who asks
    "who looked at my report" deserves an answer.

    These rows are the ones that SURVIVE account deletion, with user_id set to
    NULL (see delete_user). Exporting them before deletion is therefore the
    only chance the person has to see them attributed.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT action, entity, entity_id, detail, created_at
              FROM audit_log
             WHERE user_id = %s
             ORDER BY created_at
            """,
            (user_id,),
        )
        return _rows(cur)


def export_sessions(conn, user_id: int) -> list[dict]:
    """Session metadata, with no fingerprints.

    A fingerprint is the lookup key for a live session. Including one in a
    downloadable file would make the export itself a credential, so the rows
    carry only when and roughly from where.
    """
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT created_at, last_seen_at, absolute_expires_at,
                   ip_hash, user_agent
              FROM user_session
             WHERE user_id = %s
             ORDER BY created_at
            """,
            (user_id,),
        )
        return _rows(cur)
