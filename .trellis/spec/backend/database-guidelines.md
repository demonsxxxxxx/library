# Database Guidelines

> Database patterns and conventions for this project.

---

## Overview

<!--
Document your project's database conventions here.

Questions to answer:
- What ORM/query library do you use?
- How are migrations managed?
- What are the naming conventions for tables/columns?
- How do you handle transactions?
-->

The application uses SQLAlchemy async sessions; the caller owns commit and rollback.

### Ingest shared-identity writes

`tasks.handlers.ingest_file._persist(session, *, file_id, entry_id, result)` is
called on a fresh session in phase 3, after the long-running pipeline finishes.
On SQLite it must acquire `BEGIN IMMEDIATE` before reading shared catalog/tag
identities. The writer reservation lasts through the caller's commit, so
concurrent ingests cannot both observe a missing catalog then create duplicates.
Do not call it after starting a transaction or performing reads on that session.
Other dialects retain their current transaction behavior; this is not a new
cross-dialect uniqueness constraint.

`repositories.catalogs.find_live_child_by_name(db, *, parent_id, name)` returns
the oldest live match ordered by `(created_at, id)`, or `None`. Catalog sibling
names are not unique in the current schema. Existing duplicates and their
entries are preserved; name lookup must not fail with `MultipleResultsFound`.

Required checks in `tests/test_ingest_file_unit.py`:
- Twelve concurrent fresh-session `_persist` calls using one path produce one
  live root and one child, all twelve files done, and one shared tag.
- Duplicate root and nested matches resolve deterministically, exclude deleted
  rows, and leave all rows intact. Missing names still return `None`.
- Existing same-transaction tag deduplication remains valid.

Wrong: deferred reads of catalog identities before obtaining SQLite's writer,
or assuming the non-unique live-name index guarantees a single match.
Correct: reserve the phase-3 writer first and make legacy duplicate lookup
stable without deleting or reassigning existing data.

---

## Query Patterns

PostgreSQL metadata search has a partial expression GIN index per table. Match
live entry and file IDs separately, using the exact expressions from
`_ensure_postgres_metadata_fts_indexes`. In particular description is cast to
TEXT, not VARCHAR. Combining both vector predicates directly across the join
can force tokenization of every live row. Check both the query plan and literal
CJK matches when changing these predicates.

Use the same filter for counts and pages. Match standalone ASCII identifiers
in titles even next to Han characters; do not treat an ASCII suffix as a
boundary. Prefer those hits and literal CJK title hits before LIMIT, then
use a stable entry-ID tie-breaker. A filename match is not proof of a
document's project membership, version or approval status.

---

## Migrations

Register schema changes in both POST_BASELINE_SHIMS and an Alembic revision
that calls the same idempotent helper. The baseline creates current models,
so an existing installation may already have the target column type. Never
shorten a stored mirror key on downgrade. Bind repeated seed parameters to
their column types so asyncpg does not infer conflicting types.

---

## Naming Conventions

<!-- Table names, column names, index names -->

(To be filled by the team)

---

## Common Mistakes

<!-- Database-related mistakes your team has made -->

(To be filled by the team)
