-- ============================================================================
-- 008_user_session.sql
-- ============================================================================
-- Server-side sessions, so logout actually invalidates (docs/12 §2).
--
-- WHY A TABLE AND NOT JUST A SIGNED COOKIE. Flask's default session is a
-- signed cookie: the server verifies the signature but holds no record, so
-- "logout" can only ask the browser to forget it. Anyone holding a copy of
-- the cookie — taken from a shared machine, a backup, a proxy log — stays
-- logged in until it expires, and there is nothing the server can do. docs/12
-- §2 requires "server-side invalidation, not just clearing the cookie", and
-- that needs somewhere to record which sessions are still live.
--
-- WHY MYSQL AND NOT REDIS, which this project already runs. Redis is the
-- right place for the rate-limit counters, which are ephemeral and may be
-- lost. Sessions are neither:
--
--   * db.redis_client() degrades to None when Redis is unreachable, and every
--     consumer is written to carry on without it. For a session store that
--     policy is a choice between logging the whole userbase out and — far
--     worse if written carelessly — treating "cannot check" as "authorised".
--     A table removes the question.
--   * "Sign out everywhere" and account deletion both want a durable list
--     keyed by user, which a FK gives for free: ON DELETE CASCADE means
--     erasing an account cannot leave a live session behind.
--   * The project's subject is the database. Sessions in MySQL are one more
--     honest use of it rather than a second store to explain.
--
-- WHAT IS STORED IS A FINGERPRINT, NOT THE TOKEN. The column holds the
-- SHA-256 of the session token, for the same reason app_user holds a password
-- hash rather than a password: whoever reads this table must not be able to
-- log in as anybody. The raw token exists only in the user's cookie, and
-- lookup is by fingerprint.
--
-- Plain SHA-256 rather than bcrypt here, deliberately. The token is 256 bits
-- from secrets.token_urlsafe, so there is no dictionary to attack and nothing
-- for a slow hash to buy — and this is read on every authenticated request,
-- where bcrypt's 370 ms would be absurd.
-- ============================================================================

CREATE TABLE user_session (
    session_id          BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,

    -- SHA-256 hex of the token. UNIQUE because it is the lookup key, and
    -- because a collision would mean two users sharing a session.
    token_fingerprint   CHAR(64)        NOT NULL,

    user_id             BIGINT UNSIGNED NOT NULL,

    created_at          DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP,

    -- Idle timeout is measured from here: docs/12 §2 says 7 days idle.
    last_seen_at        DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP,

    -- docs/12 §2's 30-day absolute lifetime. Stored rather than computed so
    -- that extending the idle window can never extend the absolute one — the
    -- whole point of having both is that activity cannot keep a session alive
    -- forever.
    absolute_expires_at DATETIME        NOT NULL,

    -- HASHED, never raw. docs/12 §7.1 classes an IP as personal data and
    -- §7.2 forbids logging raw ones. Kept so a user can recognise their own
    -- sessions and so an obviously foreign one stands out.
    ip_hash             CHAR(64)        DEFAULT NULL,

    -- Truncated by the application. Only for the "is this you?" list; it is
    -- client-supplied and must never be trusted for a decision.
    user_agent          VARCHAR(255)    DEFAULT NULL,

    PRIMARY KEY (session_id),
    UNIQUE KEY uq_session_fingerprint (token_fingerprint),

    -- Every lookup by owner: the account page's session list, "sign out
    -- everywhere", and the invalidate-all on password change.
    KEY idx_session_user (user_id),

    -- Supports the expiry purge without scanning the table.
    KEY idx_session_expiry (absolute_expires_at),

    CONSTRAINT fk_session_user FOREIGN KEY (user_id)
        REFERENCES app_user (user_id) ON DELETE CASCADE,

    -- A session cannot expire before it was created. Cheap, and it catches a
    -- lifetime computed with the sign the wrong way round, which would
    -- otherwise present as "login works but nobody stays logged in".
    CONSTRAINT chk_session_expiry_after_creation
        CHECK (absolute_expires_at > created_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- ----------------------------------------------------------------------------
-- Grants
-- ----------------------------------------------------------------------------
-- The application needs full DML here: it creates sessions on login, touches
-- last_seen_at, and deletes on logout.
GRANT SELECT, INSERT, UPDATE, DELETE ON ric.user_session TO 'ric_app';

-- ric_reader must NOT see this table. It holds session credentials-by-proxy
-- and a user-to-IP mapping, and the NL->SQL console runs as ric_reader
-- precisely so that a bug there cannot reach anything like this. Migration
-- 004 grants ric_reader SELECT per-table rather than schema-wide, so there is
-- nothing to revoke — the omission IS the control, and this comment is here
-- so a later migration does not "helpfully" add it.

-- ----------------------------------------------------------------------------
-- sp_purge_expired_sessions — DPDP purpose limitation (docs/12 §7.3)
-- ----------------------------------------------------------------------------
-- An expired session row is personal data (a user-to-IP mapping) that no
-- longer serves the purpose it was collected for, so it is deleted rather
-- than left to accumulate. Both expiry rules are applied here, so the purge
-- cannot disagree with the check the application makes on each request.
DROP PROCEDURE IF EXISTS sp_purge_expired_sessions;
DELIMITER //
CREATE PROCEDURE sp_purge_expired_sessions(
    IN  p_idle_days  INT,
    OUT p_deleted    INT
)
BEGIN
    DELETE FROM user_session
     WHERE absolute_expires_at <= NOW()
        OR last_seen_at < (NOW() - INTERVAL p_idle_days DAY);
    SET p_deleted = ROW_COUNT();
END //
DELIMITER ;

GRANT EXECUTE ON PROCEDURE ric.sp_purge_expired_sessions TO 'ric_app';

FLUSH PRIVILEGES;
