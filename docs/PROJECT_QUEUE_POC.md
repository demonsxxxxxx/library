# Project registration, deduplication, and incremental parsing POC

This POC is an owner-local validation of a read-only document source. It is not a hosted index, an upload path, or an authorization grant.

## Flow
1. Publish a two-generation metadata inventory. A scan records relative paths, size, and modification time without opening file bodies. A partial scan cannot publish.
2. Select a bounded allowlist for the experiment. The source is re-read through the same path and identity checks used by the source catalogue; originals are not copied into the work directory.
3. Refresh the selection and queue extraction through the normal leased worker. PDF and DOCX extraction is bounded and records distinct `ready`, `no_text`, `encrypted`, `limit`, `parse`, and `unavailable` outcomes.
4. Store a revision per source path. A digest may reuse derived text only after a fresh authorized read; source identity, path, and permissions remain separate. Project-scoped literal lookup re-reads every candidate before returning it.
5. Compare a second inventory. Changed paths lose their old revision before extraction; missing paths leave the current generation rather than being treated as confirmed deletion. Equal size and timestamp are only a possible move signal.

## Acceptance evidence
The run should report scan generations, selected counts, read and parse timings, terminal statuses, digest groups, and project-scoped lookup results. A successful POC must include a changed file, a renamed file, a removed file, a same-name cross-project file, and an extraction error. The POC must not claim that metadata equality proves duplicate content, that a no-text PDF is blank, or that a filename proves a release or submission state.

## Find a current draft without parsing all versions

Use a private manual inventory. Set SOURCE to the parent of the project folders and STATE to an absolute local directory dedicated to this source. Run these commands as the operator who can read the originals:

    python -m library.source_catalog --source "$SOURCE" --state "$STATE" scan
    python -m library.source_catalog --source "$SOURCE" --state "$STATE" register --project 'EX123B（中国BLA）' --branch '03-项目交付'
    python -m library.source_catalog --source "$SOURCE" --state "$STATE" current --project 'EX123B（中国BLA）' --branch '03-项目交付' --title '生产情况信息表' '生产单位'
    python -m library.source_catalog --source "$SOURCE" --state "$STATE" pdf 'EX123B（中国BLA）/03-项目交付/example.pdf'

The register re-lists the requested branches and computes a metadata view in memory. Repeat --branch for each relevant business folder. The register reports the source, project, regulatory stage, delivery phase, branch, role, normalized title, version, filename date and decision. Keep its output private. The decisions mean:

- current: a unique internal draft candidate within this scope. Approval and submission require separate evidence.
- superseded: an older candidate in that family, retained for historical lookups.
- review: evidence is missing, conflicting or split between folders. Use --phase '02-第二阶段' only if that is the intended delivery phase. For a multi-market project, use --stage '中国IND' on current to request an explicitly identified region.
- metadata: outside the internal draft competition. Reference data, feedback and templates can still be useful for other questions.

The current command filters families before it reads originals. It reports literal body matches and keeps unreadable, unavailable and unsupported candidates distinct. It never substitutes an older file. For the supported form questions, use the [natural-language selector](PROJECT_FORM_PILOT.md) to verify the winning title and obtain table labels. These local commands do not modify the scheduled worker's indexing scope.

The pdf command reports page states in original order. A page with extractable text is classified as text even if it also contains figures. A directly painted image without text is not a blank page. Structural proof is required to skip a blank. A visual filename is a review hint only; the command sends no OCR requests. Mixed documents may still need page-level review.

## Repair a failed Word revision

For an existing owner-local worker catalogue, use its configured source, home and scope. Do not run a manual scan in the worker state directory.

    python -m library.source_catalog --source "$SOURCE_SYNC_ROOT" --state "$LIBRARY_HOME/source-catalogue" retry-word-images

Only current v2 DOCX parse failures are eligible for this repair. The isolated reader checks each authorized original against the recorded digest and verifies a missing internal NULL image in a referenced, excluded header or footer. A matching recovery appends a [DocReader](WEKNORA_INGEST.md) revision, leaving the old failure intact. A changed or inaccessible original, unrelated damage or concurrent generation change cannot publish a replacement.

New DOCX and PDF extractions use reader revision 5. A verified v4 publication stays searchable under its original revision. New extractions cannot use it as a v5 cache hit. Older v2/v3 transcripts remain excluded. A parser change alone does not enqueue a full rebuild.

## Operating boundaries
Keep the catalogue, derived body text, and task database outside the source and protected for the same operator. Do not expose them to chat or another user until per-user authorization and retention are designed. Do not point the experiment at the production upload vault, enable global vector recall, or modify the source share.
