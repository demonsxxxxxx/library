# Personal SMB read-only indexing

## Project background

This is a personal development project for the Library owner to validate read-only retrieval from an existing internal share. It is a proof of concept for one authorized owner, not a department-wide knowledge base or an enterprise rollout. The owner signs in to the share with their own domain account. Possessing the Library API token does not confer access to the share.

## Goal

Let the Library owner connect an authorized company share from Settings and build a private, searchable index on a private deployment host. The owner keeps the source documents on the share instead of uploading them into Library storage.

## PoC stages

1. **Connect to the approved project-management root.** Verify direct read-only access with the owner's domain account and show the visible first-level directories. Connecting or browsing must not start a recursive content scan.
2. **Select a bounded indexing scope.** Choose a child folder or a batch of eligible files under that root. Confirm what will be indexed before reading file contents. Report indexed and skipped items separately. A single-project run validates the extraction path; it is not evidence that the project-management root has been connected on the server.

## Requirements

- **R1 — Settings and connection.** From Settings → Share Index, enter the share account and password to connect to the approved SMB root. Show the folders the owner can browse before offering indexing for a selected scope. The server, not the browser or the owner's PC, reads the files. After an indexing run is accepted, closing the browser or switching off the PC does not stop it. Display connection and indexing state separately, including safe error messages and counts of skipped or failed documents.
- **R2 — Read-only source, derived-only storage.** The source is read-only throughout. Library actions must never write, rename, or delete share files. The server may persist only the source reference and derived material needed for search (text, sections, summaries, and enabled indexes). Do not retain originals in the database, writable vault, object store, archives, or disk-backed scratch space. If parsing needs a path, provide bounded memory-backed scratch or skip that parser.
- **R3 — Private by default.** Provide a dedicated Share search and extracted-text preview in Library. Keep share-derived content, titles, and paths inside the owner's authenticated Library instance. The existing shared bearer token is not a per-user identity. Keep the integration disabled in a tokenless or shared instance. Do not include share content in upload catalogs, Agent/chat, exports, or cross-instance publication in the first release.
- **R4 — Versioned refresh.** A second scan of the same content creates no duplicate. A successful edit refreshes the same entry, replacing stale search and preview material. Failed, interrupted, or incomplete scans must not publish a partially indexed update or interpret an unreadable tree as deleted. Settings distinguishes the last successful index from a current scan failure. The owner can clear the derived index without touching the share.
- **R5 — Run-scoped credentials.** Accept credentials only from the owner at the configured same origin. The private PoC can use its explicitly configured HTTP origin; HTTP does not encrypt the request. No saving or autofilling by the application. Never return the password or include it in logs, task payloads, application settings, browser storage, or the document/model pipeline. Do not accept a caller-selected SMB host or fall back to anonymous or weaker authentication. Release the connection after the operation. On the next refresh or after the API restarts, the owner must enter credentials again.

## Acceptance Criteria

- [ ] **A1 (R1, R5):** An authenticated owner can connect and list the first level without scheduling an indexing run, then start a run for a selected scope beneath that root. An accepted run survives browser disconnect; a server restart requires a new submission. Invalid credentials, an unavailable share, and a disabled connector yield distinct statuses without revealing credentials or scheduling scans. An unauthenticated or unauthorized request fails before any SMB connection attempt.
- [ ] **A2 (R2):** Source content and its metadata are unchanged, and the effective SMB mount is verified read-only. Persistent storage and temporary-file diagnostics find no full source document on success, parse failure, cancellation, or worker loss. The fixture remains searchable using the derived data.
- [ ] **A3 (R3):** The index returns an expected text hit and parsed preview only to the owner. Shared or tokenless configurations cannot enable the feature. Raw preview, downloads, exports, and cross-instance sync cannot leak source material. Existing local uploads continue to work.
- [ ] **A4 (R4):** For an unchanged fixture, a repeated run does no parse work. When the share owner provides an edited version, the entry ID remains stable; the new phrase is searchable and the old phrase is absent from current results and previews. Simulated loss of the connection does not delete the entry or report a successful refresh. Clearing the index removes all online results and does not connect to the share.
- [ ] **A5 (R1–R5):** After isolated tests, run an authorized live acceptance check with a designated fixture on the actual SMB share. Capture redacted evidence for authenticated CIFS access, read-only flags, derived search, and released resources. The operator enters credentials in the approved interface, not in chat or test fixtures.

## Evidence and constraints

- The production-base commit used for planning is `e19519d`. At that revision `src/library/main.py:251` implements optional instance-wide bearer auth, not an owner identity on a shared instance.

## Out of scope for the first release

- Unattended refresh, secret storage, automatic recursive scans on connection, multi-user ACL inheritance, writes to the source, migration of already-uploaded originals, and raw-file preview or download. Use the share for access to originals.
- OCR, external models, and other formats. Start with native DOCX and text PDF extraction; report unsupported formats and empty extraction instead of silently marking them indexed.
