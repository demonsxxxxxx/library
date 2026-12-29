# Library Design

Library is a local-first document parsing and retrieval engine. A user can
find and open a file without an LLM. The Python agent adds multi-step
investigation for uploaded material. It is one client of the engine.

## Enterprise search design

InnovateX Harness chooses its online model at runtime. The model selection
for the enterprise environment is open. The host directs search and source
reads using the selected model. The SAG-Wiki comparison has its own decision
model configuration. DeepSeek handles offline knowledge compilation in the
target architecture. Library controls authorization,
retrieval, revision identity and citation checks. PaddleOCR supplies text
for selected PDF regions during indexing. Private share OCR data stays in
the private index. Both model input paths exclude OCR data and mixed text
whose origin cannot be established.
[Overview](README.zh-CN.md#企业检索架构) · [Offline and online flows](docs/SEARCH_ARCHITECTURE.zh-CN.md)

## Where a document goes

| Source | What persists | How to verify a hit |
| --- | --- | --- |
| Upload or mirror | Main database (SQLite or PostgreSQL), original storage, revision archives and optional passages | Open the authorized entry and its current revision. Follow a page, paragraph or cell reference. |
| Private SMB catalogue | Separate owner-only SQLite database: published paths, grants, jobs, derived text and FTS | Search by relative path or `::phrase`. Open the source with current SMB permissions at the reported physical page. |
| Owner-local project tools | A separate inventory and optional scoped derivatives under the operator's private state directory | Recheck live sources under the OS account. A catalogue entry does not register an upload. |

The [pinned WeKnora reader](docs/WEKNORA_INGEST.md) can serve all three paths.
Sharing the parser does not share credentials, indexes or citations. The
[WeKnora Server retrieval pilot](docs/WEKNORA_RETRIEVAL_PILOT.md) is an optional
experiment on paired uploads. It supplies candidates, never final citations.
Neither regular search nor local parsing requires that server.

The following principles apply to investigations over the upload library:

1. **Structured retrieval before raw reading**: the agent narrows candidates through journals, folders, catalogs, tags, views, summaries, extra fields, high-level recall, and relation discovery before opening source files.
2. **Persistent investigation memory**: completed turns write compact journal entries. Future turns search those entries before repeating work.
3. **Recommendation-style evidence discovery**: background tasks mine relations between entries, LLM-vet noisy edges, and expose related entries during search and metadata reads.
4. **Optional semantic assistance, not vector-first control**: embeddings, `sqlite-vec`, and reranking can improve recall when configured, but they sit behind the structured funnel rather than replacing it.
5. **Original-source verification**: answers are expected to cite source entries and, when possible, exact quotes or physical PDF pages.

## 1. Retrieval Model

Direct `GET /v1/search` and `library search` query upload metadata by default.
PDF and Word passage recall have separate switches. Private SMB searches
go to the owner-only Share Index router, never through the following tool loop.
For a broad investigation the preferred first pass is `recall_knowledge`:

```text
question
  -> recall_knowledge
      -> resolve tag hints
      -> search_journal
      -> search_metadata by tags/text
      -> optional semantic recall
      -> RRF-style merge and scoring
      -> optional rerank
      -> quota or reranked evidence selection
      -> one-hop related-entry expansion
  -> read_entries_metadata
  -> focused list_folder / search_metadata / materialize_view follow-up
  -> related_entries / discover
  -> read_files
  -> cited answer
  -> reflect_turn journal entry
```

The first stages are cheap and structured; the final stage reads original
content. The LLM is responsible for semantic judgement, but it must operate
through tools with explicit database and file boundaries.

### 1.1 Search Surfaces

- `journal.note`, `journal.tags`, and `journal.entry_ids` recall prior investigations.
- `file_entries.display_name` captures user-facing placement and naming.
- `files.summary`, `files.extra`, and `file_entries.extra` capture content and position-specific interpretation.
- `catalogs`, `views`, `tags`, and `entry_tags` provide structured access points.
- `entry_relations` supplies recommendation-style neighbours.
- `semantic-index/default` can supply optional embedding candidates when
  `SEMANTIC_RECALL_ENABLED=true`.
- `read_files` is the verification layer and returns source text slices.

Text search in metadata paths uses compact metadata fields and the local
metadata search implementation; it is separate from embedding search.
SQLite uses an FTS5 trigram virtual table over entry/file metadata. Postgres
uses native `to_tsvector` / `websearch_to_tsquery` expressions backed by GIN
indexes on `file_entries` and `files`. Literal matches supplement full-text search,
including short CJK terms on SQLite and CJK substrings on PostgreSQL. These
predicates can cost more than an indexed token match. PostgreSQL prioritizes
identifier boundaries and CJK title hits before pagination. A ranking boost
does not establish project scope or prove that a document is current.
Embedding recall is optional and never reuses chat, vision, or ingest keys.

### 1.2 Capability Boundary

Library is strongest for source-grounded investigation over a personal
library: finding relevant materials, reading the right slices, reconciling
evidence, and producing a cited report. For quick factual lookup it behaves
like a hybrid RAG system. For research-style questions, the full ReAct workflow
can be more capable than one-shot top-k RAG because it can iterate through
journal recall, metadata inspection, relation discovery, and source reads.

This is not a claim of general benchmark SOTA. The current validation supports
a narrower claim: on local SciFact evaluation, the ReAct report workflow beat
a one-shot RAG report baseline in most sampled end-to-end comparisons, with
higher latency and more LLM calls.

### 1.3 Citation Contract

Agent answers use a machine-parseable footnote protocol:

```text
[^a]: entry_id=<id>, quote="<verbatim excerpt>", page=<n> - <reason>
```

Rules:

- `entry_id` must come from a real tool result in the current turn.
- `quote` is preferred whenever source text exists.
- `page` is only for PDF physical pages, not printed page labels guessed from the document body.
- PDF display links try quote-location first, then fall back to page/page-label mapping.
- Live display shows the cited quote excerpt and reason, but hides raw
  citation metadata and internal quote-status markers; failed quote lookup
  does not remove the answer.
- Multiple evidence locations require multiple footnotes.

The raw response is persisted; live display rewrites footnotes to entry links.

## 2. Data Model

The schema is organized into four layers.

```text
User-visible:
  folders, file_entries, files

AI-internal:
  catalogs, views, tags, tag_aliases, entry_tags,
  entry_relations, journal

Audit/session:
  audit_events, sessions, conversations

Infrastructure:
  tasks, task_outcomes
```

### 2.1 User-visible Layer

#### `folders`

Represents the user's folder tree. Folders are user-owned and soft-deleted.

Important fields:

- `parent_id`
- `name`
- `deleted_at`

#### `files`

Represents immutable file content and content-level AI fields.

Important fields:

- `storage_key`
- `sha256`
- `size_bytes`
- `mime_type`
- `original_ext`
- `kind`
- `summary`
- `description`
- `extra`
- `ingest_status`
- `ingested_at`
- `deleted_at`

`summary`, `description`, `extra`, and `kind` describe the bytes. They are written by ingest and guarded as content-level state.

#### `file_entries`

Represents one placement of a file in the user's library.

Important fields:

- `folder_id`
- `file_id`
- `display_name`
- `lifecycle`
- `catalog_id`
- `extra`
- `deleted_at`
- `purge_after`

The same `files` row can appear in multiple folders through multiple `file_entries`. Per-placement interpretation lives on `file_entries.extra` and `catalog_id`.

### 2.2 AI-internal Layer

#### `catalogs`

An AI-maintained classification tree. The `_inbox` system catalog is seeded at bootstrap.

Fields include:

- `parent_id`
- `name`
- `summary`
- `description`
- `extra`
- `tags`
- `is_system`
- `deleted_at`

#### `views`

Saved AI-discovered filters over the library. `filter_spec` can combine
catalog, tag, lifecycle, and related structured filters. `materialize_view`
computes members on demand. Views are explicit tools, not an invisible global
filter: `search_metadata(view_id=...)` searches within a materialized view when
the agent chooses that path.

#### `tags` and `tag_aliases`

Controlled vocabulary with facets:

```text
topic, form, time, source, language, extra
```

`tag_aliases` records permanent alias history. `normalize_tags` merges synonyms and case/spelling variants; `tag_quality` recomputes useful tag state.

#### `entry_tags`

Many-to-many edge between entries and tags. `source` records provenance such as ingest, enrichment, or dedup seed.

#### `entry_relations`

Undirected relation between two entries. The service layer stores pairs in canonical order.

Important fields:

- `entry_a_id`
- `entry_b_id`
- `note`
- `source_kind`
- `observation_count`
- `last_observed_at`
- `vetted`
- `vetted_reason`
- `vetted_at`

Relation miners insert observations. `vet_relations` decides whether they are useful for future retrieval.

#### `journal`

Append-only investigation memory.

Important fields:

- `conversation_id`
- `note`
- `entry_ids`
- `tags`
- `source_kind`
- `superseded_by_id`
- `summarized_journal_ids`
- `invalidated_at`
- `invalidated_by_id`
- `invalidated_reason`

`reflect_turn` writes per-turn journal entries. `summarize_session` can synthesize longer-lived session insights and supersede older rows.
Journal rows are not deleted or rewritten when referenced entries change.
Instead, `search_journal` validates each row's `entry_ids` at recall time:
missing, soft-deleted, or re-ingested-after-note references are marked stale
with `validity_note="引用实体已变更"` and downgraded behind current journal
rows. This keeps the notebook auditable while preventing outdated conclusions
from dominating future planning.
When a later `reflect_turn` directly contradicts an active journal row for
the same entry, it marks the older row `invalidated_*`. Active journal recall
and stable snapshots hide invalidated rows by default; `search_journal` can
include them for audit with `include_invalidated=true`.

### 2.3 Audit/session Layer

#### `audit_events`

Human-readable event stream for data changes and task lifecycle. It is not an agent memory source.

#### `sessions`

One user interaction window with aggregate counters:

- turn count
- token totals
- cache read totals
- tool/LLM call totals
- duration and cost estimates

#### `conversations`

One turn inside a session. Stores:

- user message
- final agent response
- tool call records
- LLM call records
- aggregate counters

The agent does not use `conversations` as long-term memory; journal is the recall layer.

### 2.4 Infrastructure Layer

#### `tasks`

Database-backed async queue. It supports:

- `pending`, `running`, `done`, `failed`, `dead`
- priority
- attempts
- leases and heartbeats
- active deduplication through `dedup_key`

The task queue uses the database directly. The SMB mount broker only provides read-only source access.

#### `task_outcomes`

Durable record of task effects. Used for idempotence and scheduling decisions. Periodic tasks consult `task_outcomes` rather than audit logs.

## 3. File Ingest

Upload creates or reuses a `files` row, creates a `file_entries` placement, and queues `ingest_file`.

Ingest resolves a pipeline by MIME, extension, and filename pattern:

- `text`
- `pdf`
- `image`
- `docx`
- `spreadsheet`
- `log`
- `archive`

Pipeline output:

- `kind`
- `summary`
- `description`
- `extra`
- suggested catalog path
- suggested tags
- optional structured sections

### 3.1 Long Documents

Long text and PDF handling is windowed.

- Text reads default to a byte cap proportional to the requested window.
- Deep text reads may scan more for section, heading, line, or pattern matching.
- PDF readback extracts only requested page windows where possible.
- Default PDF reads are capped and return continuation hints such as `next_page_start`.
- PDF page labels are supported, but physical page numbers remain the stable browser locator.

Ingest may index only a prefix or chunked section map for very large PDFs. Coverage metadata records partial indexing.

### 3.2 Upload revisions, scanned PDFs and images

`DOCUMENT_INGEST_PARSER=weknora` selects the candidate v0.9.3 DocReader for
PDF and Office uploads. The worker verifies the upstream modules. Library
maps the result to physical pages or Word locations and archives coverage.
The Word path removes section headers and footers from an in-memory copy;
body images and their references stay linked to the original. Other upload
parser configurations remain available independently.

The [upload OCR adapter](docs/PDF-PADDLE-OCR.md) selects pages with no usable
text or only a matching page number on a scan, excluding confirmed blanks.
This differs from the mixed-region policy below. A caption printed in the
source is evidence; a generated description is not a transcription. Inspect
page coverage before treating a missing search hit as absence of content.

The macOS sample parser uses local Apple Vision to transcribe PDF pages that have no extractable text layer. Native upload revisions can select the same backend with `PDF_REVISION_APPLE_VISION_ENABLED=true`. PDFium checks for embedded text before rendering a page. Image-only pages with text recovered by OCR carry a partial coverage status and an OCR source-map row pointing to the original physical page. A failed recognition keeps its page number and reason. [Local sample and output format](docs/SHARE-INDEX.md#pilot-a-local-word-and-pdf-sample)

### 3.3 Private company-share parsing

The [Share Index](docs/SHARE-INDEX.md) serves a single owner. Its router
holds an exclusive lease on the private store. Only an explicit saved grant
enables unattended access. The broker mounts an approved subtree read-only,
then acknowledges release before the index publishes the results.

1. **List.** A full scan publishes a complete generation. Incremental scans
   update only the directories covered by an acknowledged batch. A missing
   path is not proof of deletion. Listing alone needs no parser.
2. **Extract.** The broker and the operator plan constrain the eligible
   branches. The catalogue reads PDF and DOCX originals in bounded batches
   through the pinned DocReader. It keeps a job per path and shares derived
   text by digest, format and parser revision within the private source.
   The [publication pointer](docs/SHARE-READER-PUBLICATION.md) keeps each
   compatible R4 result searchable until that path passes its R5 checks.
   The separate preview mode does not run catalogue OCR.
3. **Complete PDFs when enabled.** A protected child checks physical pages.
   A native page without images needs no OCR. On mixed pages, the worker
   masks everything outside candidate image regions. Blank, photo and
   review classifications are heuristics. Only selected JPEG rasters go
   over a local socket to the API's fixed internal Paddle layout endpoint.
   No original PDF, path or share credentials accompany them. The relay
   disables secondary image-block OCR, chart and seal recognition.
4. **Publish.** Up to two requests can overlap. The queue commits pages in
   order. An interruption can repeat an uncommitted page, never advance
   past a gap. The merged transcript and FTS become searchable together at
   document completion. Pausing or revoking access hides body matches.

Use `GET /v1/share-index` to check listing state, `parsing.counts` (paths)
and `parsing.ocr.counts` (distinct PDFs) separately. A ready path can still
need OCR. A text-free page can be a photo, a scan or a failed extraction.
Track limits and errors separately from successful completions. See the
[broker and OCR contract](docs/SHARE-INDEX-BROKER.md#private-pdf-completion).

### 3.4 Project scope and business versions

The [project register](docs/PROJECT_QUEUE_POC.md) groups candidate files by
project, phase and role. A business version describes intended use; the
digest identifies content and a parser revision describes its extraction.
The [Word form pilot](docs/PROJECT_FORM_PILOT.md) checks the winning title
and pins the selected source for follow-ups. A conflict or unreadable
latest draft cannot justify silently selecting an older copy. An internal
draft does not prove submission. Auto chat checks registered uploads only.

## 4. Agent Runtime

When enabled, the scoped form selector may answer an eligible Auto turn
before planning. The general Python investigation loop uses two LLM phases.

### 4.1 Plan Phase

The planner has no tools. It outputs either:

- `NO_PLAN: ...` for trivial turns, or
- `BUDGET: quick|standard|deep` followed by a plain numbered tool plan for
  execute.

The plan must not answer from the snapshot.

### 4.2 Execute Phase

The executor receives:

- stable system prompt;
- frozen snapshot of catalogs, views, tags, and pre-session journal rows;
- resumed session history, when applicable;
- current user message;
- plan text;
- tool definitions.

It can call registered tools and then produce a cited answer.

Execution mode is request-scoped:

- `auto` is the default. The planner chooses quick, standard, or deep using
  the non-JSON `BUDGET:` control line. The runtime can upgrade the budget when
  fresh tool results are still arriving and guardrails have not fired.
- `quick` forces the low budget and does not auto-upgrade.
- `deep` forces the configured hard execute-turn budget.

Runtime guards:

- duplicate call reuse;
- duplicate call within a batch collapse;
- doom-loop nudge for repeated near-duplicate tool calls;
- max execute turn budget;
- structured truncation of oversized tool results.

### 4.3 Stable Snapshot

The snapshot is an overview, not evidence. Journal rows in the snapshot are frozen to rows created before the session started so the agent does not feed its own current-session reflections back into the next plan.

## 5. Agent Tools

Registered tools:

```text
recall_knowledge
search_journal
list_folder
list_catalogs
read_catalog
resolve_tag
materialize_view
search_metadata
read_entries_metadata
read_files
query_log
query_sql
analyze_container
generate_chart
finish_research
```

Important retrieval tools:

- `recall_knowledge`: preferred broad material-recall entrypoint. It resolves tag hints, searches journal notes and metadata, optionally adds semantic candidates, ranks/merges the pool, optionally reranks, applies evidence selection, and returns candidates for metadata verification and source reads.
- `search_journal`: prior investigation memory; supports text, entry, tag, and time filters. Tag lookup is OR-style.
- `search_metadata`: structured candidate narrowing by text, tags, catalog, folder, view, kind, and lifecycle.
- `read_entries_metadata`: compact metadata, sections, coverage, and related entries.
- `read_files`: original-source verification by offset, section, heading, line, page, PDF label, paragraph, regex, archive member, or table-aware slice.
- `query_sql`: DuckDB-backed querying for supported table formats. It loads
  only the explicitly referenced entries into an in-memory database, then
  disables DuckDB external access and locks configuration before executing
  model-authored SQL.
- `analyze_container`: inspect archive members without fully flattening every possible nested item into the main library.

### 5.1 MCP tool surfaces

The stdio server (`library mcp` or `library-mcp`) lists both registered
read-only agent tools and workflow tools. The latter include `ask_library`,
upload, download and export operations. The backend MCP route dispatches
the read-only agent subset with a per-call tool context.
[Tool definitions](src/library/mcp_server.py) · [Backend routes](src/library/api/routes_mcp.py)

An isolated Harness test exposed only search and batch reads to the agent
over synthetic share data. Multiple agents can share one stdio process.
The test host tracked search results per live agent and checked every ID
before dispatch. A scope change invalidated previous candidates. The owner
pilot also requires Library to verify the caller, source revision and current
authorization on read and reopen. The general MCP surface operates on the
upload library. [Share isolation checks](docs/SEARCH_ACCEPTANCE.md#verify-the-private-catalogue-separately)

### 5.2 Optional Semantic Recall and Rerank

Semantic recall is opt-in:

```text
EMBEDDING_API_KEY=...
EMBEDDING_BASE_URL=https://dashscope.aliyuncs.com/compatible-mode/v1
EMBEDDING_MODEL=text-embedding-v4
SEMANTIC_RECALL_ENABLED=true
SEMANTIC_INDEX_BACKEND=auto        # auto, file, sqlite-vec
```

The embedding profile is separate from `LLM_*`; no chat, ingest, or vision key
is reused implicitly. The public eval CLI builder is eval-dataset scoped. The
GUI/API can enqueue a whole-library rebuild of the default semantic index when
embedding provider/model/dimensions change, while successful ingest refreshes
only the affected file's semantic vectors.

Rerank is also opt-in:

```text
RERANK_ENABLED=true
RERANK_API_KEY=...
RERANK_MODEL=qwen3-rerank
RERANK_TOP_N=80
EVIDENCE_SELECTION=quota           # quota or rerank
```

`EVIDENCE_SELECTION=quota` preserves diversity across overlapping, tag,
lexical, and semantic signals. `EVIDENCE_SELECTION=rerank` takes the reranked
order directly.

## 6. Evidence Discovery

Relation discovery is split between cheap background mining and lazy LLM
vetting. It reduces online agent loops by surfacing likely neighbours once a
seed entry is known, while deferring expensive pair judgement until a relation
is actually queried.

Signals:

- session co-occurrence from journal rows;
- tag overlap;
- citation co-citation inside agent answers;

Pipeline:

```text
mine_relations
  -> entry_relations observations
  -> /discover on-demand vetting
  -> vetted entry_relations
  -> services.recommend random walk
  -> /discover and related_entries
```

`find_related` uses random walk with restart over the vetted relation graph.
The `/discover` route first LLM-vets directly hit unjudged seed edges and
caches the verdict on `entry_relations`. Search and metadata prefill remain
pure read paths: they use already-vetted edges only and do not trigger LLM
calls during ordinary browsing. Batch `vet_relations` remains available as an
optional maintenance task, but periodic dispatch skips it unless
`RELATION_BACKGROUND_VETTING_ENABLED=true`.

## 7. Background Task System

Task kinds:

```text
reflect_turn
ingest_file
summarize_session
recover_stuck_tasks
purge_deleted_files
tag_quality
restructure_catalogs
suggest_lifecycle
mine_relations
vet_relations
propose_views
refresh_entry_extra
prune
periodic_tick
```

`periodic_tick` dispatches recurring maintenance. Event-driven tasks such as `ingest_file` and `reflect_turn` are queued immediately after upload or completed chat turns. A worker with `WORKER_SCHEDULER_ENABLED=false` excludes `periodic_tick` from claims while continuing to process every ordinary queued task.

Growing maintenance paths are bounded before they allocate large intermediate
sets: tag relation mining advances through live entries by a durable keyset
cursor, activity miners cap recent rows, and candidate/tag sets have explicit
limits. Retention deletion is batched and capped per run. Stable document
sections have a configurable embedding cap; zero leaves only document vectors.

LLM-dependent task kinds fail fast when required profile credentials are missing.

## 8. Evaluation and Validation

Evaluation is part of the design because the system's goal is a final
source-grounded report, not only a ranked list.

`library eval` has three layers:

```text
run
  -> candidate-pool metrics: hit@k, candidate_recall@k, nDCG, MRR

answer / answer-run
  -> bounded retrieval + bounded source reads + one final-answer LLM call
  -> evidence hit, citation hit, optional label accuracy

compare-report
  -> one-shot RAG report
  -> full ReAct report workflow
  -> blind pairwise judge, with gold labels prioritized when available

ablation-run
  -> candidate-pool component matrix
  -> metadata-only, relation expansion, semantic recall, rerank, and full recall
  -> per-configuration deltas against the metadata-only baseline
```

External BEIR-style datasets are imported as normal file entries. Import runs
ingest synchronously and supports `--concurrency` and `--resume`. Semantic
index builds also support batched concurrent embedding requests and resume.
The ablation matrix currently measures retrieval candidate-pool behavior; the
plan-phase comparison remains the `compare-report` one-shot RAG vs full
plan/execute report workflow. This keeps component claims bounded to the
specific eval layer that produced them.
Regression coverage also includes a tiny CJK BEIR-style path for short-term
metadata queries; it is a correctness guard, not a benchmark-quality score.

Current local SciFact validation:

```text
retrieval, 300 queries, recall_knowledge + rerank top-80:
  MRR 0.7226, hit@10 0.8800, hit@100 0.9133

bounded answer-run, 300 queries, rerank top-80 + quota:
  evidence hit 0.8667, citation hit 0.7133, label accuracy 0.8085

end-to-end report comparison, 30 queries:
  ReAct wins 26, one-shot RAG wins 2, ties 2, timeouts 1
```

These results justify describing Library as strong for personal-library
research reports, while keeping the claim bounded to local validation and the
tested comparison setup.

## 9. Storage

Backends:

- `mirror`: readable folder tree under `<LIBRARY_HOME>/library`.
- `local`: UUID-flat object pool under `<LIBRARY_HOME>/objects`.
- `s3`: remote object storage for multi-host deployments.

The app checks storage-key shape at startup so switching backend without migration fails clearly. Migration is handled by:

```bash
library storage migrate --from mirror --to local
library storage migrate --from local --to mirror
```

S3 is intended for Postgres-backed deployments.

Live multi-device use should not be implemented by file-syncing
`LIBRARY_HOME`. SQLite plus mirror/local object files are safe to back up
after Library is stopped, but concurrent replication tools can corrupt the
database or split file/database state. Multi-device deployments use Postgres
plus S3-compatible object storage.

## 10. Lifecycle

Entry lifecycle values:

```text
active
demoted
archived
manual_active
manual_archived
```

Automatic transitions are disabled by default:

```ini
AUTO_LIFECYCLE_ENABLED=false
```

This preserves personal worker intent. Shared deployments may enable background demotion/archive suggestions for cost and recall management.

## 11. Invariants

- User files and folders are user-owned. AI does not mutate them directly through agent tools.
- AI-internal structures are not user-visible truth; they are retrieval aids.
- Audit logs are for humans and operations, not agent memory.
- Journal is the long-term investigation memory.
- The snapshot is not citable evidence.
- Citation `entry_id` values must come from current-turn tool results.
- Original-source reads are required for source-backed claims.
- Embedding and rerank credentials are independent from `LLM_*` profiles.
- Optional semantic recall must degrade to lexical/metadata recall when no
  valid semantic index or embedding key exists.
- Task idempotence belongs in `task_outcomes`, not ad hoc audit scans.
- Storage backend changes require migration, not just `.env` edits.
- Long documents must be read through targeted windows.

## 12. Deployment Shapes

The [private Compose reference](scripts/deploy/private/README.md) separates
the web gateway, main API, PostgreSQL, private index and broker. The API and
index exchange OCR requests over a restricted socket. Only the broker mounts
SMB. Compare effective code and mounts when upgrading; an image label alone
cannot identify a process running mounted Python modules.

Embedded default:

```text
library CLI
  -> in-process ASGI app
  -> in-process TaskRunner
  -> SQLite + mirror/local storage
```

Remote:

```text
CLI or web GUI
  -> FastAPI server
  -> TaskRunner
  -> Postgres + S3 or shared storage
```

Remote API deployments can set `LIBRARY_API_TOKEN`; when present, all
routes except `/health`, `/live`, `/ready`, and CORS preflight require
`Authorization: Bearer`.

Foreground chat runs independently from the attached HTTP stream. Every public
event is stored with a monotonic per-conversation cursor before SSE delivery;
reconnects resume after that cursor without changing event payloads. Provider
tool-call identifiers stay internal, while public turn/tool-index identifiers
are stable across live delivery and transcript replay. Explicit cancellation
is separate from viewer disconnect.

Shared deployments may enable global document, byte, ingest-backlog, and chat
concurrency gates. Zero disables a gate. PostgreSQL serializes each gate's
check-and-create window with transaction advisory locks. Transaction-pooled
PostgreSQL proxies disable asyncpg's prepared-statement cache and use unique
statement names. `/live` is dependency-free; `/ready` checks database and
storage concurrently under a bounded timeout.
Retention work is bounded by rows per batch and batches per run; it covers
audit records, terminal task deliveries, task outcomes, and durable chat
events without touching live queue work.
Runtime schema bootstrap remains enabled for zero-setup local installs. A
managed rollout applies Alembic first and disables it on API and worker
replicas, preventing concurrent startup DDL.

## 13. Non-goals

Current system behavior intentionally excludes:

- vector DB as the primary retrieval layer;
- opaque chunk stores as the source of truth;
- claiming general RAG/report-generation SOTA from local validation alone;
- automatic user-file deletion by AI;
- using audit logs or raw conversation history as retrieval memory;
- treating LLM-generated summaries as sufficient evidence when original text is available.
