# 05 — Database Design (Graded Core)

**This file contains your marks.** Every DBMS Laboratory objective from the synopsis maps to
something concrete here. Build these before any SaaS polish.

---

## 1. Objective → artefact traceability

Keep this table in your final report. Examiners love being shown exactly where each
requirement lives.

| Synopsis objective | Artefact in this doc | Section |
|--------------------|---------------------|---------|
| ER diagram, 6+ entity types | 14 entities incl. weak entity, EER specialisation, self-referencing M:N | §2 |
| Normalisation to 3NF | FD list + UNF→3NF derivation | §3 |
| SQL–NoSQL integration | Split rule + data-flow justification | `04` §6 |
| Stored procedures | `sp_generate_report`, `sp_ingest_paper`, `sp_recompute_report_risk` | §7 |
| Triggers | `trg_after_insert_retraction`, `trg_audit_report_access`, `trg_before_insert_report_item` | §8 |
| Views | `v_user_reports`, `v_report_summary`, `v_venue_risk` | §9 |
| Transactions | Report generation wrapped, rollback on failure | §7.1 |
| Recursive CTE | `citation_chain_risk` — depth-3 traversal | §6 |
| Dynamic SQL | NL→SQL builder with allowlisted identifiers + bound params | §10 |
| GRANT/REVOKE | Three DB roles with distinct privileges | §11 |
| Security | Parameterisation, hashing, audit trail | §11, `12` |
| Indexes / performance | Index plan + EXPLAIN evidence | §5 |

---

## 2. Entity list and relationships

14 entities. Types marked so you can point at each required construct.

| # | Entity | Type | Key relationships |
|---|--------|------|-------------------|
| 1 | `paper` | Strong | M:N `author` via `authorship`; **self-referencing M:N via `citation`**; 1:N `retraction` |
| 2 | `author` | Strong | M:N `paper` via `authorship`; M:N `institution` via `affiliation` |
| 3 | `authorship` | **Associative** | paper ↔ author, carries `author_order` |
| 4 | `institution` | Strong | M:N `author` via `affiliation` |
| 5 | `affiliation` | **Associative** | author ↔ institution, carries year range |
| 6 | `venue` | Strong, **supertype** | 1:N `paper`; specialises to journal/conference |
| 7 | `journal` | **Subtype (EER)** | 1:1 with `venue` |
| 8 | `conference` | **Subtype (EER)** | 1:1 with `venue` |
| 9 | `venue_listing` | Strong | N:1 `venue`; one row per (venue, list) — UGC-CARE, DOAJ, etc. |
| 10 | `citation` | **Self-referencing M:N** | citing_paper → cited_paper |
| 11 | `retraction` | Strong | N:1 `paper` |
| 12 | `app_user` | Strong | 1:N `submission` |
| 13 | `submission` | Strong | N:1 `app_user`; 1:1 `integrity_report` |
| 14 | `integrity_report` | Strong | 1:N `report_item` |
| 15 | `report_item` | **Weak entity** | Existence-dependent on `integrity_report`; N:1 `paper` |
| 16 | `audit_log` | Strong | N:1 `app_user` |

> That's 16 — you gain `submission` (separate from the report) and `audit_log` over the
> synopsis's 14. Both are genuine improvements: separating submission from report lets you
> model a submission that failed before producing a report, and the audit log is required by
> your own security objective. Mention the growth in your report as a design refinement.

---

## 3. Normalisation — the derivation the examiner will ask for

Do this for **every** table. Two worked examples below; you write the rest. Do not skip this —
"it looks normalised" is not an answer.

### 3.1 Worked example: `report_item`

**Unnormalised starting point (what a naive design looks like):**
```
report_item(report_id, user_email, user_name, paper_doi, paper_title, venue_name,
            venue_issn, ugc_care_status, flags[multi-valued], risk_score, retraction_reason)
```

**Problems:** repeating group in `flags`; `user_email`/`user_name` depend on the report's user,
not on the item; `paper_title`/`venue_name` depend on the paper; `venue_issn`/`ugc_care_status`
depend on the venue.

**1NF** — eliminate the repeating group: move `flags` into its own row-per-flag table
(`report_item_flag`) or store one verdict per item with a separate flag table. Now atomic.

**2NF** — composite key is `(report_id, paper_id)`. `paper_title` depends only on `paper_id`,
a *part* of the key → partial dependency → remove to `paper`.

**3NF** — `ugc_care_status` depends on `venue_id`, which depends on `paper_id`: a transitive
dependency → remove to `venue_listing`.

**Resulting FDs for `report_item`:**
```
item_id                     → report_id, paper_id, verdict, risk_score, match_confidence,
                              match_method, depth_found, details_json
(report_id, paper_id)       → item_id                        [candidate key]
```
Every non-key attribute depends on the whole key and nothing but the key. **3NF.**

### 3.2 Worked example: `venue_listing`

```
FDs:
listing_id                      → venue_id, list_name, status, checked_date, source_url
(venue_id, list_name)           → listing_id, status, checked_date   [candidate key]
```
Note `status` depends on the *combination* of venue and list (a journal can be in DOAJ but not
UGC-CARE), which is exactly why this is its own table rather than columns on `venue`. Putting
`ugc_care_status` and `doaj_status` as columns on `venue` would violate 3NF the moment you add
a third list — say so; it shows you understand *why*, not just *that*.

### 3.3 Deliberate denormalisation (declare it, don't hide it)

| Field | Where | Why | Kept correct by |
|-------|-------|-----|-----------------|
| `integrity_report.summary_risk_score` | Report | Recomputing the recursive CTE on every page view is unaffordable | `sp_recompute_report_risk`, called by the retraction trigger |
| `paper.retracted_ref_count_d1` | Paper | Used by the depth-3 pruning rule; recomputing per traversal is wasteful | Maintained by trigger on `citation`/`retraction` |

An examiner asking "isn't this redundant?" gets: *yes, deliberately, for performance, and here
is the trigger that keeps it consistent.* That is a strong answer. Undeclared redundancy is a
weak one.

---

## 4. Core DDL (abbreviated to the parts that matter)

```sql
-- ─── paper ────────────────────────────────────────────────────────────────
CREATE TABLE paper (
  paper_id        BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
  doi             VARCHAR(255)  NULL,
  openalex_id     VARCHAR(32)   NULL,
  title           VARCHAR(1000) NOT NULL,
  pub_year        SMALLINT      NULL,
  venue_id        BIGINT UNSIGNED NULL,
  is_retracted    BOOLEAN NOT NULL DEFAULT FALSE,   -- cached flag, TTL-refreshed
  retraction_checked_at DATETIME NULL,
  refs_fetched_at DATETIME NULL,                    -- NULL = citation edges not yet fetched
  retracted_ref_count_d1 INT NOT NULL DEFAULT 0,    -- denormalised, trigger-maintained
  created_at      DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  UNIQUE KEY uq_paper_doi (doi),
  UNIQUE KEY uq_paper_openalex (openalex_id),
  CONSTRAINT fk_paper_venue FOREIGN KEY (venue_id) REFERENCES venue(venue_id),
  FULLTEXT KEY ft_paper_title (title)               -- for title-based matching
) ENGINE=InnoDB;

-- ─── citation: self-referencing M:N ───────────────────────────────────────
CREATE TABLE citation (
  citing_paper_id BIGINT UNSIGNED NOT NULL,
  cited_paper_id  BIGINT UNSIGNED NOT NULL,
  source          ENUM('openalex','crossref','s2') NOT NULL,
  discovered_at   DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (citing_paper_id, cited_paper_id),
  KEY idx_citation_cited (cited_paper_id),          -- reverse traversal
  CONSTRAINT fk_cit_citing FOREIGN KEY (citing_paper_id) REFERENCES paper(paper_id) ON DELETE CASCADE,
  CONSTRAINT fk_cit_cited  FOREIGN KEY (cited_paper_id)  REFERENCES paper(paper_id) ON DELETE CASCADE,
  CONSTRAINT chk_no_self_cite CHECK (citing_paper_id <> cited_paper_id)
) ENGINE=InnoDB;

-- ─── retraction ───────────────────────────────────────────────────────────
CREATE TABLE retraction (
  retraction_id   BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
  paper_id        BIGINT UNSIGNED NOT NULL,
  nature          ENUM('Retraction','Correction','Expression of concern','Reinstatement') NOT NULL,
  reason          VARCHAR(1000) NULL,
  retraction_date DATE NULL,
  notice_doi      VARCHAR(255) NULL,
  source          ENUM('retraction_watch','crossref','openalex','publisher') NOT NULL,
  ingested_at     DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  UNIQUE KEY uq_retraction (paper_id, nature, notice_doi),   -- idempotent re-ingest
  KEY idx_retraction_paper (paper_id),
  CONSTRAINT fk_retr_paper FOREIGN KEY (paper_id) REFERENCES paper(paper_id) ON DELETE CASCADE
) ENGINE=InnoDB;

-- ─── report_item: WEAK ENTITY ─────────────────────────────────────────────
CREATE TABLE report_item (
  report_id       BIGINT UNSIGNED NOT NULL,
  item_seq        INT NOT NULL,                      -- partial key
  paper_id        BIGINT UNSIGNED NULL,              -- NULL when unresolvable
  raw_reference   TEXT NOT NULL,                     -- what the user actually gave us
  verdict         ENUM('RETRACTED','CONCERN','VENUE_FLAG','CHAIN_RISK','CLEAN','UNVERIFIABLE') NOT NULL,
  match_confidence DECIMAL(4,3) NULL,
  match_method    ENUM('doi_exact','crossref_biblio','s2_title','fuzzy_title','none') NOT NULL,
  risk_score      DECIMAL(5,2) NOT NULL DEFAULT 0,
  chain_retracted_d1 INT NOT NULL DEFAULT 0,
  chain_retracted_d2 INT NOT NULL DEFAULT 0,
  chain_retracted_d3 INT NOT NULL DEFAULT 0,
  details_json    JSON NULL,                         -- per-source answers, disagreements
  PRIMARY KEY (report_id, item_seq),                 -- existence-dependent composite key
  KEY idx_item_paper (paper_id),
  CONSTRAINT fk_item_report FOREIGN KEY (report_id) REFERENCES integrity_report(report_id) ON DELETE CASCADE,
  CONSTRAINT fk_item_paper  FOREIGN KEY (paper_id)  REFERENCES paper(paper_id)
) ENGINE=InnoDB;
```

**Points worth making in the viva:** `report_item`'s primary key includes its parent's key and
it cascades on parent delete — textbook weak entity. `citation`'s composite PK plus the reverse
index on `cited_paper_id` is what makes traversal in both directions affordable. The unique key
on `retraction` is what makes daily re-ingest idempotent.

---

## 5. Index plan (and why each exists)

| Table | Index | Serves |
|-------|-------|--------|
| `paper` | `uq_paper_doi` | The hot path: DOI → paper lookup on every reference |
| `paper` | `ft_paper_title` (FULLTEXT) | Title matching without a full table scan. **Critical**: pairwise Levenshtein over the whole table does not scale |
| `paper` | `idx_paper_retracted (is_retracted, paper_id)` | Fast filtering of retracted nodes during traversal |
| `citation` | PK `(citing, cited)` | Forward traversal — the recursive CTE's main access path |
| `citation` | `idx_citation_cited` | Reverse traversal ("who cites this retracted paper") |
| `retraction` | `idx_retraction_paper` | Waterfall check |
| `venue_listing` | `uq (venue_id, list_name)` | Venue verdict lookup |
| `report_item` | `idx_item_paper` | Trigger: find affected items when a new retraction lands |
| `audit_log` | `idx_audit_user_time` | Audit queries |

**Required evidence for your report:** run `EXPLAIN` on the recursive CTE *before and after*
adding `idx_citation_cited`, and paste both plans. Showing a measured improvement is worth
more than asserting the index helps.

---

## 6. The recursive CTE (your single most important query)

Computes depth-weighted retraction exposure for one reference, to 3 levels.

```sql
WITH RECURSIVE chain AS (
    -- anchor: the reference itself at depth 0
    SELECT  p.paper_id,
            p.is_retracted,
            0 AS depth
    FROM    paper p
    WHERE   p.paper_id = ?                     -- bound parameter, never interpolated

    UNION ALL

    -- recursive step: follow outgoing references one hop at a time
    SELECT  c.cited_paper_id,
            p2.is_retracted,
            ch.depth + 1
    FROM    chain ch
    JOIN    citation c  ON c.citing_paper_id = ch.paper_id
    JOIN    paper    p2 ON p2.paper_id       = c.cited_paper_id
    WHERE   ch.depth < ?                       -- max depth: 2 or 3
),
deduped AS (
    -- a paper reachable by several routes counts once, at its SHALLOWEST depth
    SELECT paper_id, is_retracted, MIN(depth) AS depth
    FROM   chain
    WHERE  depth > 0
    GROUP  BY paper_id, is_retracted
)
SELECT
    SUM(depth = 1 AND is_retracted) AS retracted_d1,
    SUM(depth = 2 AND is_retracted) AS retracted_d2,
    SUM(depth = 3 AND is_retracted) AS retracted_d3,
    SUM(depth = 1)                  AS total_d1,
    SUM(depth = 2)                  AS total_d2,
    SUM(depth = 3)                  AS total_d3
FROM deduped;
```

### Things you must be ready to explain

1. **Why `MIN(depth)` dedup?** Without it, a paper reachable via three different routes is
   counted three times and the risk score inflates. Counting at the shallowest depth is the
   honest reading: proximity to the user's own bibliography is what matters.
2. **Why bound `depth` rather than relying on `cte_max_recursion_depth`?** Because hitting
   MySQL's recursion guard is an error, not a result. You want a controlled stop.
3. **Cycle safety.** Citation graphs should be acyclic by publication date, but data errors
   create cycles. The depth bound is your cycle protection. If you want belt-and-braces, carry
   a path string and check `NOT LIKE`.
4. **Set `cte_max_recursion_depth` explicitly** in your session config and say why.
5. **Runtime.** Run it on a seeded graph and know the number. "About 80 ms at depth 2 on 50k
   citation rows" is an answer that lands; "it's fast" is not.

**Test it against a hand-built graph** (see `02` §3) before trusting it on real data.

---

## 7. Stored procedures

### 7.1 `sp_generate_report` — the transaction showcase

```sql
DELIMITER //
CREATE PROCEDURE sp_generate_report(IN p_submission_id BIGINT UNSIGNED,
                                    IN p_max_depth TINYINT)
BEGIN
    DECLARE v_report_id BIGINT UNSIGNED;
    DECLARE EXIT HANDLER FOR SQLEXCEPTION
    BEGIN
        ROLLBACK;
        UPDATE submission SET status = 'FAILED_SCORING' WHERE submission_id = p_submission_id;
        RESIGNAL;
    END;

    START TRANSACTION;

      INSERT INTO integrity_report (submission_id, created_at, max_depth_used)
      VALUES (p_submission_id, NOW(), p_max_depth);
      SET v_report_id = LAST_INSERT_ID();

      -- 1. retraction verdicts   2. venue verdicts
      -- 3. chain risk via the recursive CTE   4. per-item risk score
      -- 5. report summary rollup
      -- (cursor over the submission's matched references)

      UPDATE submission SET status = 'COMPLETE' WHERE submission_id = p_submission_id;

    COMMIT;
END //
DELIMITER ;
```

The `EXIT HANDLER` + `ROLLBACK` + `RESIGNAL` pattern is exactly what the transactions objective
wants, and it is genuinely useful: a half-written report is worse than no report. **Demo it by
deliberately forcing a failure mid-procedure and showing no partial report exists.**

### 7.2 `sp_ingest_paper`
Upsert a paper + venue + authors from a parsed API payload. Idempotent on DOI/OpenAlex ID.
Keeps ingest logic in the DB rather than scattered across Python.

### 7.3 `sp_recompute_report_risk`
Recompute one report's scores. Called by the retraction trigger and by the admin "recheck" action.

---

## 8. Triggers

### 8.1 `trg_after_insert_retraction` — the functional one

```sql
CREATE TRIGGER trg_after_insert_retraction
AFTER INSERT ON retraction
FOR EACH ROW
BEGIN
    -- 1. flip the cached flag on the paper (skip for Reinstatement)
    IF NEW.nature IN ('Retraction','Expression of concern') THEN
        UPDATE paper SET is_retracted = TRUE, retraction_checked_at = NOW()
        WHERE paper_id = NEW.paper_id;
    ELSEIF NEW.nature = 'Reinstatement' THEN
        UPDATE paper SET is_retracted = FALSE, retraction_checked_at = NOW()
        WHERE paper_id = NEW.paper_id;
    END IF;

    -- 2. mark every existing report containing this paper as stale
    UPDATE integrity_report r
      JOIN report_item i ON i.report_id = r.report_id
       SET r.needs_recompute = TRUE
     WHERE i.paper_id = NEW.paper_id;

    -- 3. audit trail
    INSERT INTO audit_log (action, entity, entity_id, detail, created_at)
    VALUES ('RETRACTION_INGESTED','paper',NEW.paper_id,
            CONCAT(NEW.nature,' from ',NEW.source), NOW());
END;
```

This is the trigger you demo live: insert a retraction for a paper that an existing report
references, then show the report flagged stale and the audit row written — all without the
application doing anything. That is a genuinely persuasive 30-second demo.

**Handle `Reinstatement`.** Most implementations don't, and it's a visible sign you read the
data rather than assuming its shape.

### 8.2 `trg_audit_report_access`
Log report views (who, when, which report) to `audit_log`. Supports both your security
objective and any later "who accessed this" question.

### 8.3 `trg_before_insert_report_item`
Guard rail: reject a `CLEAN` verdict when `match_confidence` is NULL or below threshold. This
enforces at the database level the product rule that *unverified is never shown as clean* —
belt-and-braces behind the application logic, and a nice thing to point at.

---

## 9. Views

| View | Definition sketch | Purpose |
|------|-------------------|---------|
| `v_user_reports` | Reports joined to submissions, filtered by `user_id = CURRENT_USER`-mapped id | Row-level isolation; the graded "role-restricted view" |
| `v_report_summary` | Report + counts per verdict + max risk + data-freshness timestamp | One query powers the report header; avoids N+1 |
| `v_venue_risk` | Per-venue aggregate: how many retracted papers, CARE/DOAJ status | Powers venue pages and is a good aggregate-query demo |

---

## 10. Dynamic SQL (NL→SQL) — built safely

The rule that makes this both a valid demonstration and not a vulnerability:

- **Values → always bound parameters.** Never string-formatted into the query.
- **Identifiers (table/column names) → only from a hard-coded Python allowlist.** User input
  selects *which* allowlisted identifier, it never supplies one.
- **Operators → allowlisted enum**, not passed through.
- **Always append a `LIMIT`** the user cannot override.
- **Show the generated SQL** to the user with parameters displayed separately from the query
  text — this is both the educational feature your synopsis promised and a visible proof that
  values are parameterised.

```python
ALLOWED_COLUMNS = {
    "year":    "p.pub_year",
    "venue":   "v.name",
    "retracted": "p.is_retracted",
    "reason":  "r.reason",
}
ALLOWED_OPS = {"=", ">", "<", ">=", "<=", "LIKE"}

# intent → (column_key, op, value) triples
# build:  WHERE {ALLOWED_COLUMNS[key]} {op} %s     with value passed as a bound param
```

If the agent produces anything that f-strings a user value into SQL, reject it. This is the
one place where a generated-code shortcut becomes a real vulnerability in a graded feature.

---

## 11. GRANT/REVOKE — three roles

```sql
CREATE ROLE ric_reader, ric_app, ric_admin;

-- reader: analytics/read-only, cannot see user PII
GRANT SELECT ON ric.paper          TO ric_reader;
GRANT SELECT ON ric.citation       TO ric_reader;
GRANT SELECT ON ric.retraction     TO ric_reader;
GRANT SELECT ON ric.venue          TO ric_reader;
GRANT SELECT ON ric.venue_listing  TO ric_reader;
REVOKE ALL ON ric.app_user         FROM ric_reader;

-- app: what the Flask process actually uses. NO DDL, NO DROP.
GRANT SELECT, INSERT, UPDATE ON ric.*        TO ric_app;
GRANT EXECUTE ON PROCEDURE ric.sp_generate_report TO ric_app;
GRANT EXECUTE ON PROCEDURE ric.sp_ingest_paper    TO ric_app;
REVOKE DROP, ALTER, CREATE ON ric.* FROM ric_app;
GRANT DELETE ON ric.submission TO ric_app;   -- retention purge only

-- admin: full, used by humans and migrations only
GRANT ALL PRIVILEGES ON ric.* TO ric_admin;

CREATE USER 'ric_web'@'%' IDENTIFIED BY '<from env>';
GRANT ric_app TO 'ric_web'@'%';
SET DEFAULT ROLE ric_app TO 'ric_web'@'%';
```

**The application connects as `ric_web`, never as root.** Prove it in the viva: connect as
`ric_web` and try `DROP TABLE paper`. Watch it fail. That single demonstration is worth more
than the GRANT statements sitting in a file.

---

## 12. Migration discipline

- Numbered, forward-only files: `001_init.sql`, `002_add_venue_listing.sql`, …
- A `schema_migrations` table recording what has been applied.
- **Never edit an applied migration.** Write a new one.
- Every migration must be runnable on an empty database *and* on the current one.
- Seed data (roles, enums, the RW import) lives in separate seed scripts, not migrations.

Three people running different schema versions locally is one of the most common ways a
student project loses a weekend. The migration table prevents it.
