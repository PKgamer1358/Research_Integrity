-- ============================================================================
-- 004_roles.sql — database roles and privilege separation (docs/05 §11)
-- ============================================================================
-- Creates three roles with distinct privileges and narrows the application user
-- down to the least-privileged one.
--
-- NO PASSWORDS APPEAR IN THIS FILE, deliberately. A migration is committed to
-- git, so a credential written here would live in history forever
-- (docs/01 §D1, docs/12 §5). This migration only manipulates ROLES and the
-- privileges of users that already exist; scripts/setup_db_users.py creates the
-- read-only query user, reading its password from the environment.
--
-- THE DEMO THIS ENABLES, and the one docs/05 §11 calls worth more than the GRANT
-- statements themselves: connect as ric_web and run DROP TABLE paper. Watch it be
-- refused. Then connect as the query user and run an INSERT. Watch that be
-- refused too.
--
-- WHY PRIVILEGES ARE NEVER GRANTED RATHER THAN GRANTED-THEN-REVOKED:
-- docs/05 §11 sketches `REVOKE DROP, ALTER, CREATE ON ric.* FROM ric_app`. That
-- statement fails in MySQL with error 1141 ("There is no such grant defined")
-- because those privileges were never granted to the role in the first place.
-- Simply not granting them is both correct and stronger: there is no window
-- during which the privilege exists.
-- ============================================================================


-- ----------------------------------------------------------------------------
-- The three roles
-- ----------------------------------------------------------------------------
CREATE ROLE IF NOT EXISTS 'ric_reader';
CREATE ROLE IF NOT EXISTS 'ric_app';
CREATE ROLE IF NOT EXISTS 'ric_admin';


-- ============================================================================
-- ric_reader — read-only, and blind to user data
-- ============================================================================
-- Used by the NL->SQL console (docs/05 §10), which executes dynamically-built
-- queries. That is the highest-risk injection surface in the application, so the
-- connection it runs on is granted the narrowest possible set of privileges:
-- SELECT only, and only on bibliographic tables.
--
-- Defence in depth: even if the allowlist in the query builder were defeated
-- entirely, this role cannot write anything and cannot read a single user record.
-- The tables deliberately ABSENT below are the point of the role —
-- app_user, submission, integrity_report, report_item, report_access and
-- audit_log are all unreachable, so no injected query can reach an email address
-- or someone's reference list.
GRANT SELECT ON ric.paper             TO 'ric_reader';
GRANT SELECT ON ric.citation          TO 'ric_reader';
GRANT SELECT ON ric.retraction        TO 'ric_reader';
GRANT SELECT ON ric.retraction_reason TO 'ric_reader';
GRANT SELECT ON ric.reason_vocabulary TO 'ric_reader';
GRANT SELECT ON ric.venue             TO 'ric_reader';
GRANT SELECT ON ric.venue_listing     TO 'ric_reader';
GRANT SELECT ON ric.journal           TO 'ric_reader';
GRANT SELECT ON ric.conference        TO 'ric_reader';
GRANT SELECT ON ric.author            TO 'ric_reader';
GRANT SELECT ON ric.authorship        TO 'ric_reader';
GRANT SELECT ON ric.institution       TO 'ric_reader';
GRANT SELECT ON ric.affiliation       TO 'ric_reader';
-- The venue aggregate is safe to expose: it carries counts and list membership
-- only, no ranking and no user data (DECISIONS.md G4).
GRANT SELECT ON ric.v_venue_risk      TO 'ric_reader';


-- ============================================================================
-- ric_app — what the Flask process runs as
-- ============================================================================
-- SELECT, INSERT, UPDATE across the schema, and nothing else. No DDL, so the
-- application cannot create, alter or drop a table even if a code path tried.
GRANT SELECT, INSERT, UPDATE ON ric.* TO 'ric_app';

-- DELETE is granted on exactly one table. Retention purges delete submissions
-- (DECISIONS.md A11b: uploads within 24h, A11: reports after 12 months), and
-- because integrity_report, report_item, report_access and submission_reference
-- all cascade from submission, deleting the parent is sufficient. The application
-- therefore never needs DELETE on paper, retraction or app_user — so it does not
-- get it, and a buggy or injected DELETE cannot destroy the corpus.
GRANT DELETE ON ric.submission TO 'ric_app';

-- Account deletion (docs/09 §8) is a user right under DPDP, so it needs its own
-- narrow grant rather than a blanket one.
GRANT DELETE ON ric.app_user TO 'ric_app';

-- EXECUTE on each routine the application calls, named individually rather than
-- granted wholesale on the schema. A new procedure added later does not become
-- callable by accident.
GRANT EXECUTE ON PROCEDURE ric.sp_generate_report         TO 'ric_app';
GRANT EXECUTE ON PROCEDURE ric.sp_ingest_paper            TO 'ric_app';
GRANT EXECUTE ON PROCEDURE ric.sp_recompute_report_risk    TO 'ric_app';
GRANT EXECUTE ON PROCEDURE ric.sp_recompute_stale_reports  TO 'ric_app';
GRANT EXECUTE ON FUNCTION  ric.ric_current_user_id         TO 'ric_app';


-- ============================================================================
-- ric_admin — humans and migrations only
-- ============================================================================
-- Holds the DDL rights that ric_app deliberately lacks. Nothing that serves web
-- traffic should ever hold this role; migrations run as root, and this role exists
-- so that an operator account can be created without reaching for root.
GRANT ALL PRIVILEGES ON ric.* TO 'ric_admin';


-- ============================================================================
-- Narrow the existing application user down to ric_app
-- ============================================================================
-- docker-compose creates MYSQL_USER with ALL PRIVILEGES on the database, which is
-- far more than docs/05 §11 permits. Revoke that and hand it the role instead, so
-- the application's privileges are described in exactly one place.
--
-- No IDENTIFIED BY clause: the user's password is untouched, and therefore absent
-- from this file.
REVOKE ALL PRIVILEGES ON ric.* FROM 'ric_web'@'%';

GRANT 'ric_app' TO 'ric_web'@'%';

-- Without SET DEFAULT ROLE a freshly connected session holds NO privileges until
-- it issues SET ROLE explicitly. Every connection would appear broken, so make
-- the role active on connect.
SET DEFAULT ROLE 'ric_app' TO 'ric_web'@'%';
