# Choosing current Word drafts from a share or from Library

Use the **owner-local CLI** to check drafts on a mounted share. Use **Auto chat** to check drafts already registered in Library. Both paths use the same scope, ranking, title and label rules. Chat cannot see a new share file until it has been registered. Neither path reads the private Share Search index.

## Check the mounted source as the current OS user

Use absolute paths and a private, local state directory outside the source. The state directory contains sensitive filenames and timestamps. Keep one directory per user and source, protected by OS permissions. Do not run the command under a shared service account.

```sh
python -m library.source_catalog --source "$SOURCE" --state "$STATE" scan
python -m library.source_catalog --source "$SOURCE" --state "$STATE" ask --versions \
  '我要写 EX123B 中国 BLA，研制和生产情况信息表应该用哪版？' \
  '那已经递交的是哪版？' '这次写生产表，在哪一格查是哪家单位负责生产？'
```

- `scan` enumerates metadata only, with up to four workers and 128 directories per committed batch. No file bodies, embeddings, uploads, credentials or model calls. Use `scan --batches 1` to pause after one batch, then `scan --resume` after a pause or interruption. Plain `scan` starts a fresh enumeration. Each refresh lists all directories; only the comparison is incremental. There is no watcher.
- A complete pass publishes the new SQLite generation and its delta together. The last two complete generations are retained. An unfinished pass blocks selection; it never marks the rest of the share missing. `modified` compares size and modification time. `not_seen` can indicate an access change. `possible_moves` counts unique size/time pairings between added and missing paths, not confirmed moves. The scan is not a point-in-time filesystem snapshot.
- `ask` needs a complete inventory. It rechecks the project namespace down to the selected stage depth and lists the selected subtree live. Refresh after moves, access changes, or new project structures. Links and reparse points are skipped. Only explicit internal drafts compete. `--versions` adds a live register grouped by filename version, date and role; this is not a list of approved releases.
- Only winning DOCX originals are read, up to 32 MiB each, using the [pinned WeKnora Office worker](WEKNORA_INGEST.md) in memory. The selector checks the title, flags tracked edits and pins the path and content digest within one invocation. Changes require a new selection. A successful result provides the OS path, not an immutable copy. Open it as the same user. Inspect tracked edits in Word before reuse. Label coordinates are grid origins, not filling instructions or rendered page numbers.

## Run scheduled source checks in an isolated worker

Use a dedicated, private Library home and a read-only source mounted by the operator. The worker and the person searching must have the same OS access. The local catalogue contains sensitive paths, derived text and historical revisions. Do not expose it to other users or point the mirror vault at the source.

Set these variables in the existing Library environment for both the worker and the querying shell. The relative scope uses forward slashes. An empty scope inventories metadata only. Each root and scope needs its own private home.

    export LIBRARY_HOME=/private/pilot-home DB_BACKEND=sqlite
    export SOURCE_SYNC_ENABLED=true WORKER_SCHEDULER_ENABLED=false
    export SOURCE_SYNC_ROOT=/mounted/approved-projects
    export SOURCE_SYNC_SCOPE='Example/Drafts'
    python -m library.worker

When capacity is available the worker checks at startup and about once a minute whether a scan is due. Scans start 30 minutes apart or later, except for retries. Every pass lists all directories. Each complete generation publishes its delta and pending work together. On the first successful pass of each UTC+8 calendar day, the worker also schedules digest checks of eligible scoped files to catch replacements with preserved timestamps. Other passes compare size and modification time. Interrupted enumeration restarts on the next automatic scan; manual checkpoint resume belongs to the separate manual catalogue.

After the first pass, check the result from a second shell with the same environment:

    python -m library.source_catalog --source "$SOURCE_SYNC_ROOT" --state "$LIBRARY_HOME/source-catalogue" status
    python -m library.source_catalog --source "$SOURCE_SYNC_ROOT" --state "$LIBRARY_HOME/source-catalogue" find '生产单位'

- Status reports the last inventory, pending work, outcomes and revision count. It does not indicate whether a worker is running. Do not run a manual scan in the worker state directory.
- The same DocReader runtime extracts text from DOCX and PDF up to 16 MiB, with a 512 KiB text limit. PDFs above 200 pages are marked long. Other formats are metadata only. Empty text, encryption, size limits, parser errors and access failures have distinct statuses. There is no OCR or model call. The manual SMB index keeps its own limits.
- Literal lookup returns up to 25 paths after re-reading candidates and checking digests. Use the separate ask command for version selection. Changed or missing paths drop from current results; history is retained privately. A failed or incomplete scan cannot publish. Keep the catalogue outside chat, WebDAV and the upload vault until per-user authorization is implemented.
- To stop, drain the worker and disable SOURCE_SYNC_ENABLED. Global maintenance settings are independent.

## Enable registered-file Auto chat in an isolated deployment

Use `PILOT_DOCUMENT_SEARCH_ENABLED=true` and `WORD_REVISION_RECALL_ENABLED=true`. Leave both at their existing defaults elsewhere. For new native fixtures, also enable `DOCUMENT_REVISION_INGEST_ENABLED=true` and use the Library Office parser. Existing readable revisions need no reparse. Only text-only Auto turns use the selector. Quick, Deep and unrelated questions keep the original planner.

The selector recognizes the Chinese form titles 研制情况信息表 and 生产情况信息表, including a shared suffix in a question. Use either a project folder with a distinct stage below it, or a combined folder such as `EX123B（中国BLA）`. The latter requires an explicit internal draft branch such as `内部撰写版本`. In the original split-folder chat layout, a directly registered draft can still be used if no internal branch has the form. Matching normalizes case, width, spaces and brackets. Duplicate scopes and conflicting projects or stages do not select a draft. A joint-region folder is not an alias for a single region.

The registered catalogue is bounded at 100,000 live folders. It streams entries in batches of 400 and applies the 1,000-candidate guard to plausible form files, not all documents in the project. The share scan does not use those chat folder limits.

Each form is ranked separately by a numeric version in its filename, such as `V2`, `V2.1` or `第2版`. An unambiguous date in each tied filename can break the tie. Same-day conflicts, contradictory dates, version-folder conflicts, missing versions and an unverified newest file block a recommendation for that form. Pending files participate in selection. Typical template, history and backup markers are excluded. The registered DOCX needs matching original bytes, an active readable revision and a matching heading near the beginning. A version stated in that heading must agree with the filename. Check local naming conventions before wider use.

There is no trusted submission receipt integration. A question about submission gets an explicit statement of insufficient evidence. Follow-ups can use only the immediately preceding completed selection chain in the same session. The selector rechecks the catalogue, source bytes and revision before locating labels. It never infers a value cell from the position of a label. The original must open even when precise navigation is unavailable.

## Intranet acceptance before merge

Use synthetic names or an authorized isolated copy. Keep real paths, text, original files and chat logs out of public reports.

| Check | Expected result |
| --- | --- |
| Create two forms under 项目 A / 申报阶段 X, each with V1 and V2. Add newer templates, backups, a sibling stage and another project. Ask 我要写【项目 A】【申报阶段 X】，研制和生产情况信息表应该用哪版？ | Two independently verified internal drafts and exactly two original links. Open each and compare it with the intended V2. |
| Ask 那已经递交的是哪版？ in the same session. | No submission claim or draft link without a receipt. |
| Ask 生产单位在哪一格？ with two matching labels in a verified grid. | Confirm each label's table, row and column against the original. Check adjacent labels and absence of field values. |
| Ask 申报单位在哪里填？ with evidence in prose only. | Only the correct document link. No cell or paragraph claim. |
| Ask 注册地址从哪里核对？ with the address in V1 only. | No location or old link. Check all five answers in live SSE and session replay. |
| Add two conflicting latest drafts or register a newer file without an archive. Replace an original, move to a new session or insert an unrelated turn. | No silent fallback, redirected replay citation or selection inherited across gaps. |
| Press Stop immediately and during planning, then repeat on a second turn. | The cancel request uses the current conversation ID and replay ends. Failed confirmation permits a retry. |
| Repeat ordinary recall with empty and populated relation tables, then exceed the optional database budget. | Primary hits survive. Trace includes `relation_expansion` with `query_budget_exceeded`. Verify a subsequent query and commit on the same session. |

The 300 ms budget applies to optional relation expansion, not the full search or chat request. Test the PostgreSQL savepoint and restored statement timeout on a real instance if that deployment uses PostgreSQL. Record database type, build SHA, pass counts and aggregate timings separately.

## Local checks

```sh
uv run ruff check src tests
uv run pytest -q tests/test_source_sync.py tests/test_source_catalog.py tests/test_project_forms.py tests/test_recall_relation_budget.py tests/test_pilot_document_search.py
cd frontend
node --test tests/turn-cancellation.test.mjs
npm run lint
npm run build
```
