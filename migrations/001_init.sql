-- ============================================================================
-- 001_init.sql — Research Integrity Checker: initial schema
-- ============================================================================
-- Implements the 16 entities from docs/05-DATABASE-DESIGN.md §2, the DDL in §4,
-- and the index plan in §5.
--
-- Scope of THIS migration: tables, indexes, constraints only.
-- Views, stored procedures and triggers land in 002 (see PLAN.md week 3) so that
-- this file stays a pure structural baseline.
--
-- Charset: utf8mb4 / utf8mb4_0900_ai_ci throughout. Paper titles and author names
-- carry CJK, Cyrillic, accented Latin and emoji-adjacent codepoints; utf8 (3-byte)
-- would silently truncate them.
--
-- Index key length note: MySQL's InnoDB limit is 3072 bytes. Under utf8mb4 a char
-- can occupy 4 bytes, so the longest indexable single VARCHAR column is 768 chars.
-- Every indexed column below is at or under VARCHAR(255).
--
-- Re-runnability: every statement uses IF NOT EXISTS. The migration runner also
-- tracks applied versions in schema_migrations, so a second run is a no-op twice
-- over (docs/05 §12).
-- ============================================================================

-- ----------------------------------------------------------------------------
-- schema_migrations — the runner's bookkeeping table.
-- Exists so three environments (laptop, CI, demo) can never silently diverge.
-- checksum lets the runner detect an edited-after-apply migration, which
-- docs/05 §12 forbids.
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS schema_migrations (
  version     VARCHAR(20)  NOT NULL,
  filename    VARCHAR(255) NOT NULL,
  checksum    CHAR(64)     NOT NULL,
  applied_at  DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (version)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;


-- ============================================================================
-- VENUE CLUSTER — supertype + two EER subtypes + external list memberships
-- ============================================================================

-- ----------------------------------------------------------------------------
-- venue — SUPERTYPE in the EER specialisation (docs/05 §2 entity 6).
-- A venue is where a paper was published. It deliberately holds only the
-- attributes common to all venue kinds; kind-specific attributes live in the
-- journal/conference subtype tables below.
-- issn_l is the "linking ISSN" — the one ISSN that identifies a serial across
-- its print/electronic variants, which is what external lists key on.
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS venue (
  venue_id      BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  name          VARCHAR(512)    NOT NULL,
  issn_l        VARCHAR(9)      NULL,
  publisher     VARCHAR(512)    NULL,
  openalex_id   VARCHAR(32)     NULL,
  venue_kind    ENUM('journal','conference','book','repository','unknown')
                                NOT NULL DEFAULT 'unknown',
  created_at    DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (venue_id),
  UNIQUE KEY uq_venue_issn_l (issn_l),
  UNIQUE KEY uq_venue_openalex (openalex_id),
  KEY idx_venue_name (name(191))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- ----------------------------------------------------------------------------
-- journal — EER SUBTYPE of venue, 1:1 (docs/05 §2 entity 7).
-- venue_id is simultaneously the PK and the FK: that is what makes this a
-- specialisation rather than an ordinary 1:N relationship. A venue row may have
-- at most one journal row, and a journal cannot exist without its venue.
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS journal (
  venue_id          BIGINT UNSIGNED NOT NULL,
  print_issn        VARCHAR(9)      NULL,
  electronic_issn   VARCHAR(9)      NULL,
  is_open_access    BOOLEAN         NOT NULL DEFAULT FALSE,
  first_year        SMALLINT        NULL,
  PRIMARY KEY (venue_id),
  CONSTRAINT fk_journal_venue FOREIGN KEY (venue_id)
    REFERENCES venue(venue_id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- ----------------------------------------------------------------------------
-- conference — EER SUBTYPE of venue, 1:1 (docs/05 §2 entity 8).
-- Conferences carry series/edition/location attributes that make no sense on a
-- journal, which is precisely the justification for specialising rather than
-- adding nullable columns to venue.
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS conference (
  venue_id      BIGINT UNSIGNED NOT NULL,
  series_name   VARCHAR(512)    NULL,
  acronym       VARCHAR(32)     NULL,
  edition_year  SMALLINT        NULL,
  location      VARCHAR(255)    NULL,
  PRIMARY KEY (venue_id),
  CONSTRAINT fk_conference_venue FOREIGN KEY (venue_id)
    REFERENCES venue(venue_id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- ----------------------------------------------------------------------------
-- venue_listing — one row per (venue, external list) (docs/05 §2 entity 9).
-- This table is the 3NF answer to "is this journal in UGC-CARE?". Putting
-- ugc_care_status and doaj_status as columns on venue would violate 3NF the
-- moment a third list is added, because status depends on the COMBINATION of
-- venue and list, not on venue alone (docs/05 §3.2).
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS venue_listing (
  listing_id    BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  venue_id      BIGINT UNSIGNED NOT NULL,
  list_name     ENUM('UGC_CARE','DOAJ','SCOPUS','WOS','PUBMED') NOT NULL,
  status        ENUM('LISTED','NOT_LISTED','DELISTED','UNKNOWN')
                                NOT NULL DEFAULT 'UNKNOWN',
  checked_date  DATE            NULL,
  source_url    VARCHAR(1024)   NULL,
  PRIMARY KEY (listing_id),
  UNIQUE KEY uq_venue_listing (venue_id, list_name),
  CONSTRAINT fk_listing_venue FOREIGN KEY (venue_id)
    REFERENCES venue(venue_id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;


-- ============================================================================
-- PAPER AND CITATION GRAPH
-- ============================================================================

-- ----------------------------------------------------------------------------
-- paper — the central strong entity (docs/05 §2 entity 1, DDL §4).
--
-- Nullable DOI: 8.17% of Retraction Watch records legitimately have no
-- OriginalPaperDOI (docs/design/data-inspection.md §3). MySQL permits multiple
-- NULLs in a UNIQUE index, which is exactly the behaviour we need — DOI is
-- unique when present, absent otherwise.
--
-- Two DELIBERATELY DENORMALISED columns (declared, not hidden — docs/05 §3.3):
--   is_retracted            — cached flag, maintained by trg_after_insert_retraction.
--                             Recomputing it per page view would mean joining
--                             retraction on every reference render.
--   retracted_ref_count_d1  — read by the depth-3 pruning rule. Recomputing it
--                             per traversal is wasteful; a trigger keeps it true.
--
-- refs_fetched_at NULL is meaningful: it distinguishes "this paper has no
-- outgoing references" from "we have not yet asked OpenAlex for them". That
-- distinction matters because 41% of sampled works genuinely have zero
-- referenced_works (data-inspection.md §10.1), and conflating the two would let
-- a coverage gap masquerade as a clean result.
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS paper (
  paper_id                BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  doi                     VARCHAR(255)    NULL,
  openalex_id             VARCHAR(32)     NULL,
  pubmed_id               VARCHAR(16)     NULL,
  title                   VARCHAR(1000)   NOT NULL,
  pub_year                SMALLINT        NULL,
  venue_id                BIGINT UNSIGNED NULL,
  article_type            VARCHAR(64)     NULL,
  is_retracted            BOOLEAN         NOT NULL DEFAULT FALSE,
  retraction_checked_at   DATETIME        NULL,
  refs_fetched_at         DATETIME        NULL,
  retracted_ref_count_d1  INT             NOT NULL DEFAULT 0,
  created_at              DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at              DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP
                                          ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (paper_id),
  UNIQUE KEY uq_paper_doi (doi),
  UNIQUE KEY uq_paper_openalex (openalex_id),
  KEY idx_paper_pubmed (pubmed_id),
  KEY idx_paper_retracted (is_retracted, paper_id),
  KEY idx_paper_venue (venue_id),
  KEY idx_paper_year (pub_year),
  FULLTEXT KEY ft_paper_title (title),
  CONSTRAINT fk_paper_venue FOREIGN KEY (venue_id)
    REFERENCES venue(venue_id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- ----------------------------------------------------------------------------
-- citation — SELF-REFERENCING M:N on paper (docs/05 §2 entity 10, DDL §4).
--
-- This table is what makes the recursive CTE possible, and it is the graded
-- centrepiece of the schema. Two access paths are indexed deliberately:
--   PRIMARY KEY (citing, cited) — forward traversal, "what does this cite?".
--                                 This is the recursive CTE's main access path.
--   idx_citation_cited          — reverse traversal, "who cites this retracted
--                                 paper?". Without it that query is a full scan.
--
-- chk_no_self_cite rejects a paper citing itself. Such rows appear in real
-- upstream data through ID-merge errors, and a self-loop would make the
-- recursive CTE spin until it hits the depth bound, inflating every count on
-- the way.
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS citation (
  citing_paper_id   BIGINT UNSIGNED NOT NULL,
  cited_paper_id    BIGINT UNSIGNED NOT NULL,
  source            ENUM('openalex','crossref','s2') NOT NULL,
  discovered_at     DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (citing_paper_id, cited_paper_id),
  KEY idx_citation_cited (cited_paper_id),
  CONSTRAINT fk_cit_citing FOREIGN KEY (citing_paper_id)
    REFERENCES paper(paper_id) ON DELETE CASCADE,
  CONSTRAINT fk_cit_cited FOREIGN KEY (cited_paper_id)
    REFERENCES paper(paper_id) ON DELETE CASCADE,
  CONSTRAINT chk_no_self_cite CHECK (citing_paper_id <> cited_paper_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;


-- ============================================================================
-- AUTHOR AND INSTITUTION CLUSTER — two associative entities
-- ============================================================================

-- ----------------------------------------------------------------------------
-- author — strong entity (docs/05 §2 entity 2).
-- orcid is the only globally stable author identifier that exists; name alone
-- is hopeless for identity (the RW corpus reaches 88 authors on a single row,
-- with no identifiers at all — data-inspection.md §5).
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS author (
  author_id     BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  display_name  VARCHAR(255)    NOT NULL,
  orcid         VARCHAR(19)     NULL,
  openalex_id   VARCHAR(32)     NULL,
  created_at    DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (author_id),
  UNIQUE KEY uq_author_orcid (orcid),
  UNIQUE KEY uq_author_openalex (openalex_id),
  KEY idx_author_name (display_name(191))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- ----------------------------------------------------------------------------
-- authorship — ASSOCIATIVE ENTITY resolving paper M:N author (§2 entity 3).
-- It is an associative entity rather than a bare junction table because it
-- carries its own attributes: author_order (position in the byline, which is
-- semantically loaded in academia) and is_corresponding.
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS authorship (
  paper_id          BIGINT UNSIGNED NOT NULL,
  author_id         BIGINT UNSIGNED NOT NULL,
  author_order      SMALLINT        NOT NULL,
  is_corresponding  BOOLEAN         NOT NULL DEFAULT FALSE,
  PRIMARY KEY (paper_id, author_id),
  KEY idx_authorship_author (author_id),
  CONSTRAINT fk_authorship_paper FOREIGN KEY (paper_id)
    REFERENCES paper(paper_id) ON DELETE CASCADE,
  CONSTRAINT fk_authorship_author FOREIGN KEY (author_id)
    REFERENCES author(author_id) ON DELETE CASCADE,
  CONSTRAINT chk_author_order_positive CHECK (author_order >= 1)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- ----------------------------------------------------------------------------
-- institution — strong entity (docs/05 §2 entity 4).
-- raw_affiliation_text is TEXT, not VARCHAR: the Retraction Watch Institution
-- field reaches 3,968 characters (data-inspection.md §6) because it packs every
-- author's affiliation into one cell.
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS institution (
  institution_id        BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  display_name          VARCHAR(512)    NOT NULL,
  country_code          CHAR(2)         NULL,
  ror_id                VARCHAR(32)     NULL,
  openalex_id           VARCHAR(32)     NULL,
  raw_affiliation_text  TEXT            NULL,
  created_at            DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (institution_id),
  UNIQUE KEY uq_institution_ror (ror_id),
  UNIQUE KEY uq_institution_openalex (openalex_id),
  KEY idx_institution_name (display_name(191)),
  KEY idx_institution_country (country_code)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- ----------------------------------------------------------------------------
-- affiliation — ASSOCIATIVE ENTITY resolving author M:N institution (§2 entity 5).
-- Carries a year range because affiliation is time-bounded: an author's
-- institution at the time of one paper is not their institution forever. That
-- temporal attribute is what makes this associative rather than a plain junction.
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS affiliation (
  author_id       BIGINT UNSIGNED NOT NULL,
  institution_id  BIGINT UNSIGNED NOT NULL,
  from_year       SMALLINT        NULL,
  to_year         SMALLINT        NULL,
  PRIMARY KEY (author_id, institution_id),
  KEY idx_affiliation_institution (institution_id),
  CONSTRAINT fk_affiliation_author FOREIGN KEY (author_id)
    REFERENCES author(author_id) ON DELETE CASCADE,
  CONSTRAINT fk_affiliation_institution FOREIGN KEY (institution_id)
    REFERENCES institution(institution_id) ON DELETE CASCADE,
  CONSTRAINT chk_affiliation_years CHECK (to_year IS NULL
                                          OR from_year IS NULL
                                          OR to_year >= from_year)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;


-- ============================================================================
-- RETRACTION CLUSTER — including the 1NF fix for the Reason field
-- ============================================================================

-- ----------------------------------------------------------------------------
-- reason_vocabulary — the Retraction Watch controlled vocabulary.
--
-- DEVIATION FROM docs/05 §4, DELIBERATE AND DOCUMENTED:
-- The spec's DDL declares `retraction.reason VARCHAR(1000)`, which stores the
-- upstream CSV's semicolon-joined list verbatim. Inspection of the real data
-- (docs/design/data-inspection.md §4) shows that field holds up to SEVENTEEN
-- values drawn from a 112-term controlled vocabulary. Storing it as one string
-- is a textbook 1NF violation — the column is not atomic — and it would make
-- "find every retraction caused by a paper mill" a LIKE '%Paper Mill%' scan.
--
-- This table plus retraction_reason below is the 1NF fix. It is the strongest
-- normalisation example in the schema precisely because it is driven by measured
-- data rather than a contrived textbook case.
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS reason_vocabulary (
  reason_id   SMALLINT UNSIGNED NOT NULL AUTO_INCREMENT,
  reason_text VARCHAR(255)      NOT NULL,
  created_at  DATETIME          NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (reason_id),
  UNIQUE KEY uq_reason_text (reason_text)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- ----------------------------------------------------------------------------
-- retraction — strong entity, N:1 paper (docs/05 §2 entity 11, DDL §4).
--
-- nature is a 4-value ENUM because inspection proved the upstream corpus uses
-- exactly four values and no others (data-inspection.md §2):
--   Retraction 92.55% · Expression of concern 5.12% · Correction 2.11% ·
--   Reinstatement 0.22% (162 rows)
-- Those 162 Reinstatement rows are why trg_after_insert_retraction must flip
-- is_retracted back to FALSE as well as forward to TRUE. A reinstated paper
-- reported as retracted forever is a false positive on a paper whose retraction
-- was itself withdrawn.
--
-- uq_retraction makes the daily re-ingest idempotent: re-running the RW import
-- cannot duplicate rows, and therefore cannot double-fire the trigger.
-- notice_doi is part of that key and is nullable; because MySQL treats NULLs as
-- distinct in a UNIQUE index, rows with no notice DOI fall back to the
-- (paper_id, nature) pair being re-insertable. The ingest therefore also checks
-- rw_record_id, which is unique per upstream record.
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS retraction (
  retraction_id     BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  paper_id          BIGINT UNSIGNED NOT NULL,
  rw_record_id      VARCHAR(32)     NULL,
  nature            ENUM('Retraction','Correction','Expression of concern','Reinstatement')
                                    NOT NULL,
  retraction_date   DATE            NULL,
  notice_doi        VARCHAR(255)    NULL,
  notice_pubmed_id  VARCHAR(16)     NULL,
  paywalled         ENUM('Yes','No','Unknown') NOT NULL DEFAULT 'Unknown',
  notes             TEXT            NULL,
  source            ENUM('retraction_watch','crossref','openalex','publisher')
                                    NOT NULL,
  ingested_at       DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (retraction_id),
  UNIQUE KEY uq_retraction (paper_id, nature, notice_doi),
  UNIQUE KEY uq_retraction_rw_record (rw_record_id),
  KEY idx_retraction_paper (paper_id),
  KEY idx_retraction_nature (nature),
  KEY idx_retraction_date (retraction_date),
  CONSTRAINT fk_retr_paper FOREIGN KEY (paper_id)
    REFERENCES paper(paper_id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- ----------------------------------------------------------------------------
-- retraction_reason — junction resolving retraction M:N reason_vocabulary.
-- Composite primary key means a reason cannot be attached to the same retraction
-- twice, which the semicolon-string representation could not prevent.
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS retraction_reason (
  retraction_id BIGINT UNSIGNED   NOT NULL,
  reason_id     SMALLINT UNSIGNED NOT NULL,
  PRIMARY KEY (retraction_id, reason_id),
  KEY idx_retraction_reason_reason (reason_id),
  CONSTRAINT fk_rr_retraction FOREIGN KEY (retraction_id)
    REFERENCES retraction(retraction_id) ON DELETE CASCADE,
  CONSTRAINT fk_rr_reason FOREIGN KEY (reason_id)
    REFERENCES reason_vocabulary(reason_id) ON DELETE RESTRICT
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;


-- ============================================================================
-- USER, SUBMISSION, REPORT CLUSTER
-- ============================================================================

-- ----------------------------------------------------------------------------
-- app_user — strong entity (docs/05 §2 entity 12).
-- public_id is a ULID, never the auto-increment integer: sequential public IDs
-- let anyone enumerate the user table by walking /users/1, /users/2
-- (DECISIONS.md S7).
-- password_hash is sized for bcrypt's 60-char output with headroom for a future
-- argon2id migration, whose encoded form is longer.
-- No date_of_birth column exists, by design: DECISIONS.md S5 avoids DPDP
-- verifiable-parental-consent obligations by never collecting age data.
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS app_user (
  user_id           BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  public_id         CHAR(26)        NOT NULL,
  email             VARCHAR(320)    NOT NULL,
  password_hash     VARCHAR(255)    NOT NULL,
  display_name      VARCHAR(255)    NULL,
  is_email_verified BOOLEAN         NOT NULL DEFAULT FALSE,
  role              ENUM('user','admin') NOT NULL DEFAULT 'user',
  created_at        DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP,
  last_login_at     DATETIME        NULL,
  PRIMARY KEY (user_id),
  UNIQUE KEY uq_user_public_id (public_id),
  UNIQUE KEY uq_user_email (email)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- ----------------------------------------------------------------------------
-- submission — strong entity, N:1 app_user (docs/05 §2 entity 13).
--
-- Modelled separately from integrity_report so that a submission which failed
-- BEFORE producing a report is still representable. Collapsing the two would
-- make FAILED_EXTRACTION unstorable.
--
-- user_id is nullable because anonymous submissions are allowed
-- (DECISIONS.md A4). ip_hash, not ip: raw IPs are personal data under DPDP, and
-- a hash is sufficient for rate-limit keying.
--
-- status carries the full state machine from docs/04 §4.3. stage/progress_pct/
-- status_detail exist so the poll endpoint can show real progress instead of an
-- indefinite spinner.
--
-- No column stores the uploaded file or its contents: DECISIONS.md A3 deletes
-- uploads within 24h and never persists manuscripts.
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS submission (
  submission_id   BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  public_id       CHAR(26)        NOT NULL,
  user_id         BIGINT UNSIGNED NULL,
  ip_hash         CHAR(64)        NULL,
  source_kind     ENUM('paste_text','paste_bibtex','paste_ris','pdf_upload')
                                  NOT NULL,
  requested_depth TINYINT         NOT NULL DEFAULT 2,
  deep_scan       BOOLEAN         NOT NULL DEFAULT FALSE,
  reference_count INT             NOT NULL DEFAULT 0,
  status          ENUM('QUEUED','EXTRACTING','MATCHING','CHECKING','TRAVERSING',
                       'SCORING','COMPLETE','PARTIAL','DEFERRED',
                       'FAILED_EXTRACTION','FAILED_SCORING')
                                  NOT NULL DEFAULT 'QUEUED',
  stage           VARCHAR(32)     NULL,
  progress_pct    TINYINT         NOT NULL DEFAULT 0,
  status_detail   VARCHAR(512)    NULL,
  created_at      DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP,
  completed_at    DATETIME        NULL,
  PRIMARY KEY (submission_id),
  UNIQUE KEY uq_submission_public_id (public_id),
  KEY idx_submission_user_time (user_id, created_at),
  KEY idx_submission_status (status),
  KEY idx_submission_ip_time (ip_hash, created_at),
  CONSTRAINT fk_submission_user FOREIGN KEY (user_id)
    REFERENCES app_user(user_id) ON DELETE CASCADE,
  CONSTRAINT chk_submission_depth CHECK (requested_depth BETWEEN 1 AND 3),
  CONSTRAINT chk_submission_progress CHECK (progress_pct BETWEEN 0 AND 100)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- ----------------------------------------------------------------------------
-- integrity_report — strong entity, 1:1 submission (docs/05 §2 entity 14).
--
-- summary_risk_score is DELIBERATELY DENORMALISED (docs/05 §3.3): running the
-- recursive CTE across every reference on each page view is unaffordable.
-- sp_recompute_report_risk keeps it correct, and needs_recompute marks it stale
-- when trg_after_insert_retraction learns of a new retraction affecting this
-- report. The honest answer to "isn't that redundant?" is: yes, deliberately,
-- for performance, and here is the trigger that maintains it.
--
-- method_version records which scoring method produced this report
-- (docs/15 §B1). Without it, a report generated under v1 weights is
-- indistinguishable from one generated under v2, and historical reports become
-- uninterpretable after any recalibration.
--
-- rw_data_asof is the freshness stamp: a report generated against a three-week-
-- old retraction snapshot is wrong in a way the user cannot detect unless we
-- tell them. docs/00 non-negotiable #5.
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS integrity_report (
  report_id           BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  submission_id       BIGINT UNSIGNED NOT NULL,
  public_id           CHAR(26)        NOT NULL,
  max_depth_used      TINYINT         NOT NULL DEFAULT 2,
  summary_risk_score  DECIMAL(5,2)    NOT NULL DEFAULT 0,
  risk_band           ENUM('LOW','MODERATE','HIGH','CRITICAL')
                                      NOT NULL DEFAULT 'LOW',
  is_partial          BOOLEAN         NOT NULL DEFAULT FALSE,
  needs_recompute     BOOLEAN         NOT NULL DEFAULT FALSE,
  method_version      VARCHAR(16)     NOT NULL DEFAULT 'v1',
  rw_data_asof        DATETIME        NULL,
  nodes_visited       INT             NOT NULL DEFAULT 0,
  created_at          DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP,
  recomputed_at       DATETIME        NULL,
  PRIMARY KEY (report_id),
  UNIQUE KEY uq_report_submission (submission_id),
  UNIQUE KEY uq_report_public_id (public_id),
  KEY idx_report_needs_recompute (needs_recompute),
  CONSTRAINT fk_report_submission FOREIGN KEY (submission_id)
    REFERENCES submission(submission_id) ON DELETE CASCADE,
  CONSTRAINT chk_report_risk CHECK (summary_risk_score BETWEEN 0 AND 100)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- ----------------------------------------------------------------------------
-- report_item — WEAK ENTITY (docs/05 §2 entity 15, DDL §4).
--
-- Textbook weak entity, and worth being able to defend line by line in the viva:
--   * Its primary key (report_id, item_seq) INCLUDES the owner's key. item_seq
--     alone is only a PARTIAL key — item 3 is meaningless without knowing which
--     report it belongs to.
--   * ON DELETE CASCADE from integrity_report: existence-dependent. Deleting the
--     report must delete its items, because an item cannot exist alone.
--
-- verdict carries SEVEN values, not the six in docs/05 §4's DDL sketch.
-- DECISIONS.md A2 adds NOT_APPLICABLE and declares itself the single source of
-- truth, so it wins. The value is justified by real data: the RW corpus contains
-- 586 Book Chapter/Reference Work rows and 141 Guideline rows
-- (data-inspection.md §5), which must not be scored on the same axis as research
-- articles. NOT_APPLICABLE is distinct from UNVERIFIABLE — the former means "this
-- kind of thing is not retractable", the latter "we could not check".
--
-- paper_id is nullable: when matching fails entirely there is no paper row to
-- point at, but we still owe the user a row showing what they submitted and that
-- we could not resolve it. raw_reference preserves exactly what they gave us.
--
-- chain_retracted_d1/d2/d3 are the recursive CTE's output, stored per item so
-- the report renders without re-running the traversal.
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS report_item (
  report_id           BIGINT UNSIGNED NOT NULL,
  item_seq            INT             NOT NULL,
  paper_id            BIGINT UNSIGNED NULL,
  raw_reference       TEXT            NOT NULL,
  reference_type      ENUM('article','book','chapter','thesis','standard',
                           'web','dataset','unknown')
                                      NOT NULL DEFAULT 'unknown',
  verdict             ENUM('RETRACTED','CONCERN','VENUE_FLAG','CHAIN_RISK',
                           'CLEAN','UNVERIFIABLE','NOT_APPLICABLE')
                                      NOT NULL,
  match_confidence    DECIMAL(4,3)    NULL,
  match_method        ENUM('doi_exact','crossref_biblio','s2_title',
                           'fuzzy_title','none')
                                      NOT NULL DEFAULT 'none',
  risk_score          DECIMAL(5,2)    NOT NULL DEFAULT 0,
  chain_retracted_d1  INT             NOT NULL DEFAULT 0,
  chain_retracted_d2  INT             NOT NULL DEFAULT 0,
  chain_retracted_d3  INT             NOT NULL DEFAULT 0,
  chain_total_d1      INT             NOT NULL DEFAULT 0,
  chain_total_d2      INT             NOT NULL DEFAULT 0,
  chain_total_d3      INT             NOT NULL DEFAULT 0,
  refs_data_available BOOLEAN         NOT NULL DEFAULT FALSE,
  details_json        JSON            NULL,
  PRIMARY KEY (report_id, item_seq),
  KEY idx_item_paper (paper_id),
  KEY idx_item_verdict (verdict),
  CONSTRAINT fk_item_report FOREIGN KEY (report_id)
    REFERENCES integrity_report(report_id) ON DELETE CASCADE,
  CONSTRAINT fk_item_paper FOREIGN KEY (paper_id)
    REFERENCES paper(paper_id) ON DELETE SET NULL,
  CONSTRAINT chk_item_confidence CHECK (match_confidence IS NULL
                                        OR match_confidence BETWEEN 0 AND 1),
  CONSTRAINT chk_item_risk CHECK (risk_score BETWEEN 0 AND 100)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;


-- ============================================================================
-- AUDIT
-- ============================================================================

-- ----------------------------------------------------------------------------
-- audit_log — strong entity, N:1 app_user (docs/05 §2 entity 16).
-- Written by trg_after_insert_retraction and trg_audit_report_access, so the
-- trail exists whether or not the application remembers to write it.
-- user_id is nullable and ON DELETE SET NULL: deleting a user must not erase the
-- audit history of what happened, but must detach their identity from it.
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS audit_log (
  audit_id    BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  user_id     BIGINT UNSIGNED NULL,
  action      VARCHAR(64)     NOT NULL,
  entity      VARCHAR(64)     NOT NULL,
  entity_id   VARCHAR(64)     NULL,
  detail      VARCHAR(1024)   NULL,
  created_at  DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (audit_id),
  KEY idx_audit_user_time (user_id, created_at),
  KEY idx_audit_action_time (action, created_at),
  KEY idx_audit_entity (entity, entity_id),
  CONSTRAINT fk_audit_user FOREIGN KEY (user_id)
    REFERENCES app_user(user_id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;


-- ----------------------------------------------------------------------------
-- ingest_run — bookkeeping for scheduled jobs (RW pull, DOAJ refresh).
-- Not in the docs/05 entity list, added because docs/04 §8 requires surfacing
-- "timestamp of last successful RW pull" on the admin page AND in report footers.
-- Without a table recording run outcomes there is nowhere for that timestamp to
-- come from, and integrity_report.rw_data_asof would have no source.
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS ingest_run (
  run_id        BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  job_name      VARCHAR(64)     NOT NULL,
  started_at    DATETIME        NOT NULL DEFAULT CURRENT_TIMESTAMP,
  finished_at   DATETIME        NULL,
  outcome       ENUM('RUNNING','SUCCESS','FAILED') NOT NULL DEFAULT 'RUNNING',
  rows_read     INT             NOT NULL DEFAULT 0,
  rows_inserted INT             NOT NULL DEFAULT 0,
  rows_updated  INT             NOT NULL DEFAULT 0,
  rows_skipped  INT             NOT NULL DEFAULT 0,
  source_asof   DATETIME        NULL,
  detail        VARCHAR(1024)   NULL,
  PRIMARY KEY (run_id),
  KEY idx_ingest_job_time (job_name, started_at),
  KEY idx_ingest_outcome (outcome)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;
