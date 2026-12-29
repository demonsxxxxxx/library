# Configure Library's private SMB index broker

The broker mounts one operator-approved SMB subtree for one indexing run. The
Library owner enters credentials in **Settings → Share Index**. The browser
does not keep the session alive. The broker releases the mount before it
acknowledges that scanning is complete; Library then publishes the new index.

## Choose a source and host

- Use a private, owner-only Library instance and a dedicated, unprivileged API
  account. Use the same configured origin for the browser and API; an explicit
  private HTTP origin is supported but does not encrypt credentials. Keep the API
  bearer token private to the owner. If deployed in a container, mount only the
  broker socket, not the CIFS mount, and verify the host-side UID that the
  broker actually sees. Do not run a root API process or give it mount privilege.
- Get the approved **direct physical SMB server IPv4 address**, share name,
  precise share-relative subtree, and domain from the share administrator.
  The broker pins the endpoint, mounts the exact subtree with `prefixpath`,
  checks the actual mount root, and disables DFS referral following (`nodfs`).
  A DFS namespace UNC is not an acceptable broker endpoint. If the relevant
  direct target is unavailable or corporate policy requires DFS or Kerberos,
  stop and consult the share administrator; do not broaden the source to the
  share root, weaken transport security, or retry with a different server.
- Use an account whose **server-side** permissions are restricted to the
  approved root, ideally read-only. The broker defaults to SMB 3.1.1 and always
  requires signing, encryption, and a read-only kernel CIFS mount. An operator
  can explicitly select `--dialect 3.0` for a verified legacy target; there is no
  negotiation fallback to an older dialect. Access Based Enumeration may silently
  hide objects. If a path disappears, the text index refuses to replace its
  last complete result. A completed metadata catalogue lists only visible
  files and counts missing paths as not seen. Check permissions before
  treating a file as deleted.
- Use a Linux host with Python 3.11+, systemd with `Type=exec`, `PrivateMounts`
  and per-service resource controls, and a `mount.cifs`/kernel pair that can
  show the required options and exact subtree binding in `/proc/self/mountinfo`.
  The sample expects `/usr/sbin/mount.cifs` and `/usr/bin/umount` from trusted
  host packages. Verify path and behavior on the candidate host. This is not
  suitable for an older host merely because TCP port 445 is reachable.
- Prevent disk-backed swapping, hibernation, and core/VM dumps of both the
  Library and broker processes. The broker refuses active swap and a piped
  `core_pattern`; `LimitCORE=0` alone is not enough for Linux pipe collectors.
  Keep these host policies stable during a run; use an isolated candidate or
  ask the operator to approve policy changes. Disable body capture in ingress,
  telemetry, request diagnostics and exception reporters. Do not log original
  bytes, passwords, or absolute source names in acceptance evidence.

## Install the broker separately from the Library API

For a containerized, isolated catalogue, use the [private Compose guide](../scripts/deploy/private/README.md).
It packages the existing broker and a dedicated owner router. The systemd
instructions below are an alternative. Never run two listeners for one socket.

The trusted administrator installs the reviewed Library package, including
`library.share_index.connector`, into a **root-owned** Python virtual
environment such as `/opt/library-broker`. Copy the broker program from
`scripts/share_index_broker.py` into the root-owned installation. Never start
this root service from a user-writable checkout, virtual environment or script.

Use the example units in `scripts/share_index/`. Replace the documentation-only
IP, share, path, domain and API UID. Create the restricted `library-share-api`
group and assign only that API account to it. Install the two units into the
system instance and start **`library-share-broker.socket` only**. The service
template starts on accepted connections and runs in a private mount namespace.
The service uses one run at a time, limits wall time, and kills all processes
in the run together. The socket admits only the specified API UID; the API
checks that the listening peer UID is root before sending credentials. Credential
values travel in socket messages and a short-lived mode `0600` anonymous Linux
memory file, never in service arguments, environment, or on a normal filesystem.

In Library's private instance configuration, set:

```dotenv
SHARE_INDEX_OWNER_ONLY=true
SHARE_INDEX_ORIGIN=https://private-library.example.test
SHARE_INDEX_SOCKET=/run/library-share-broker.sock
SHARE_INDEX_SOURCE_ID=personal-share-v1
SHARE_INDEX_SOURCE_LABEL=Approved personal share
```

The instance also needs an existing `LIBRARY_API_TOKEN` configured through the
normal private deployment mechanism. Set `SHARE_INDEX_SOURCE_ID` to match the
trusted broker configuration and change it if the actual source changes. The
broker accepts a bare username; its configured domain is not editable in the
browser. Credentials containing control characters and leading ASCII spaces
in passwords are rejected for compatibility with the mount helper's file format.
Do not work around this by passing a password in command arguments.

For [optional saved access](SHARE-INDEX.md#enable-unattended-refresh-on-a-private-instance), pin `--username` to the configured account. Saving access alone does not change the broker protocol, approved subtree, limits or unmount checks. Only the private API reads the independent key. The broker never receives the key or stores an authorization.

### Metadata-only catalogue for a large tree

Use `--catalogue` with `--username` and `SHARE_INDEX_CATALOGUE=true` on the private API. Never combine this with `--file`. Use a separate socket directory and a new source ID, key and private volume for each new scope. Keep the old index isolated and pause it before switching. The API and broker must switch together: metadata IPC v2 rejects v1 requests, including submissions from stale clients. By default v2 accepts only directory listings below the pinned root. It uses the same mount verification as v1.

Each direct directory is bounded to 5,000 children. The API checkpoints groups of up to 128 directories. At 70 seconds it requests a clean unmount before using saved access for the next connection. Each session must acknowledge the exact entry count after unmount. A failed session keeps the previous published catalogue; a new run starts a new generation. A full run has a 30-minute deadline. The next scheduled refresh is measured from the beginning of the run, not from each new connection. If a queued directory disappears or the broker detects a change during enumeration, a saved-access run discards the incomplete generation and restarts once at the root within the same deadline. A second change fails the run. No retry is made for denied access, unverified mounts or generic read failures. The source tree is not a point-in-time filesystem snapshot. Changes to a previously enumerated directory can appear on the next run.

### Opt in to selected text extraction

The private queue skips macOS AppleDouble sidecars (basenames beginning
with `._`) but keeps the directory entries. Reopening the catalogue retires
their old derived jobs, not the original files.

Both the text index and selected catalogue extraction use the pinned WeKnora DocReader PDF and DOCX modules from [upload ingest](WEKNORA_INGEST.md). Set `PDF_REVISION_WEKNORA_PYTHON` and `PDF_REVISION_WEKNORA_SOURCE` to absolute paths on the private service. Verify that the service user can read the pinned sources under the container's security policy. Startup checks the source modules before opening the index. Give each container its own read-only source mount if private security labels differ. Do not relabel another service's mount. Metadata-only listings do not require a reader.

The private child runs offline. Its normal output is bounded text with physical PDF page anchors. The optional completion pass below can also render selected rasters into a private pipe. Candidate reader revision 5 has no fallback parser. The [publication policy](SHARE-READER-PUBLICATION.md) keeps compatible R4 results searchable. Only R5 results can satisfy a new R5 extraction from cache. Incompatible revisions stay separate as `legacy`.

On the isolated catalogue broker only, add `--body-root active --body-branch data --body-branch deliverables`. The directory immediately below the root is the project. Mount a read-only JSON file on the private API and point `SHARE_INDEX_BODY_PLAN` to it. For a single-project trial use:

    {"root":"active","branches":["data","deliverables"],"project":"Example","workers":1}

The broker enforces the exact root and branch names independently; the private queue selects the pilot project. Reads and listings cannot mix on one connection. After checking the pilot's results, change the plan's project to JSON null and restart the private API when idle. This preserves unchanged results and admits other projects under the same root and branches. Do not change source ID or account to switch stages.

The scheduler needs active saved access and a published listing. Batches start up to 96 reads within a 52-second window. A due listing takes priority between batches. The broker uses one verified mount at a time. Each batch needs a matching release receipt before publication. A pre-ready failure blocks automatic login attempts.

The optional `workers` setting (integer 1–4, default 1) limits isolated parser subprocesses, not mount connections. First attempts use up to 512 MiB of address space, 18 CPU seconds and 25 elapsed seconds per child. Previously attempted jobs run separately from fresh work and never overlap a listing. Protected retries use at most two children with 1 GiB, 40 CPU seconds and 55 elapsed seconds each. Keep the parent, buffered inputs and SQLite within the existing 3 GiB no-swap budget. Changing only the worker count does not invalidate completed jobs.

On the protected queue a timeout, memory exhaustion, SIGXCPU or SIGKILL
allows one recovery attempt. A kill alone does not prove memory exhaustion.
Input, archive and output limits remain terminal. The worker checks each
PDF page and Word line against 512 KiB, and each complete transcript against
2 MiB. It reserves up to 8 MiB per batch. Preview, owner-local sync and OCR
response limits are unchanged. OCR commits ordered page checkpoints. A gap
or overflow prevents publication of the replacement text and FTS row.

Private PDF extraction uses the metadata phase of the pinned WeKnora `PDFParser._route_locked` under its PDFium lock. It does not materialize scanned JPEGs or create the streaming reader's temporary PDF. For image-dominant pages, only an unfiltered visible layer qualifies for supplemental layout extraction. If hidden or off-page glyphs were filtered, leave that scan for review rather than indexing residual characters. For image classification, inspect PDF drawing operators with byte operands before attempting Unicode blank-page analysis. On a DocReader upgrade, retest the private routing, glyph filtering, layout and source-locator helpers as well as the upload reader.

**Operator-assisted OCR reuse:** `tools/share_pdf_revision.py` runs only for an approved, byte-identical PDF already available as an upload. The upload-side `project` command accepts an explicit revision or `auto`. Automatic selection verifies the latest fully OCR-backed revision and renews older figure mappings through the configured internal PaddleOCR service. Do not redirect the derived text to disk. Pipe it locally to the protected `receive` command, with the private listener stopped and the exclusive lease held. The receiver checks the current grant, policy, published generation, a unique matching path, the original and the broker release. In auto mode it can also resolve a pending retry if re-reading and parsing confirms no usable text. It never replaces a live transcript. This command is not a background OCR service and does not cover share-only originals.

With multiple workers and a matching published generation, a normal refresh can interleave short body reads between listing slices. These reads take up to eight seconds to start files and accept at most 96 MiB per slice. After release, parsing can overlap the next listing. Results are committed between slices against the original published generation, with the same scan ID and an active grant. A restarted listing or a refresh nearing its deadline takes priority over further body reads. Pause or revoke cancels outstanding work.

New generations drop absent paths and invalidate changes in size or modification time. A listing alone cannot detect a replacement with identical size and modification time. A selected refresh compares actual bytes and withdraws the old result on mismatch. Unavailable and failed reads get at most one more extraction attempt on reconciliation. Removing the plan and the broker options disables new reads; use Clear index to remove online data.

### Private PDF completion

Use only with authorization for the existing internal Paddle layout endpoint. Set `LIBRARY_PRIVATE_OCR_RELAY=1` on the main API with the enabled, operator-pinned `PDF_REVISION_PADDLE_OCR_ENDPOINT` (private IP, path `/layout-parsing`). Mount a dedicated directory at `/run/library-ocr` on the API (read/write) and on the protected catalogue (read-only, network disabled). Use the same non-root UID, directory mode 0700, socket mode 0600, no extra swap, disabled core dumps and no request capture. Do not expose the socket to the web container or share either database. Test a synthetic raster over the socket before enabling `LIBRARY_PRIVATE_OCR_QUEUE=1` on the catalogue. There is no public relay route.

New ready and text-free PDFs join automatically. Backfill existing results with `library.share_index.ocr_queue.enroll(db, rowid)` for a canary or `enroll(db)` for compatible published readers in an operator-controlled private transaction. Check active access, matching plan and publication before enrollment. The scheduler prioritizes listings and native work. It reopens one authorized reference per digest and reader revision, checks size, modification time and content, and waits for the release acknowledgement. A protected child renders at most four candidate pages or 32 inspected pages per pass. Mixed-page masks retain visible image regions. Raster screening is heuristic, not proof of blankness. A page containing a figure may go through layout detection; image-block OCR, chart and seal recognition are disabled. Only the visible raster goes to the server-selected layout endpoint; no path, credentials or PDF. Never forward OCR data to a model or store raw images.

The private database checkpoints accepted pages. Text and FTS switch together when the whole document finishes. An interrupted in-flight page can be retried. Monitor `parsing.ocr.counts`: `enriched` added text, `checked` retained text, `no_text` found no searchable text, `reused` retained verified prior coverage. Review errors separately. `layout_pages` counts accepted responses, not transport attempts. Test the owner search with a share-only scan and compare its physical page to the original; do not infer table accuracy from a hit. Pause or revoke through the existing owner controls. Removing the flags stops new OCR; existing derived hits remain in the private catalogue.

The catalogue and the API relay each allow at most two private OCR requests in flight. A render pass can still supply four candidate pages. Only raster requests use a slot. The catalogue commits results in physical page order, so a later response cannot move the checkpoint past a failed page. After interruption, a page that returned but was not committed can be requested again. Check the API log for the private OCR peak and the owner status for accepted pages. This is separate from the number of DocReader workers.

### Incremental scheduled listings for a large source

In the existing private body plan, add `"incremental": true` to process one bounded slice every ten minutes. This is opt-in. The first saved run on an empty catalogue also uses a slice. Manual **Sync now** on a populated catalogue still requests the original full refresh and has the same 30-minute deadline. Scheduled slices resume from the private database after restart. They do not require a change in the broker, account or source.

The root, project and selected business folder entries, plus directories with recent changes, get priority. Other due directories are interleaved to catch edits that do not update a parent timestamp. Quiet directories become due after a day. The interval is a scheduling target, not a freshness guarantee. A slice selects at most 2,048 directories and stops starting listings after 70 seconds or 16,384 accumulated entries. Only complete direct listings with an acknowledged release update their paths. Other directories retain their previous observations. When a directory disappears mid-read, its parent is scheduled for confirmation. An empty root cannot replace the current catalogue.

The owner status endpoint reports `refresh.slices`, `refresh.unchecked` and `refresh.due`. The latest success time and change counts describe the last slice, not the entire tree. Content is identified by source digest, parser revision and format within this private store. Each visible path remains a separate job. Changes in previously inspected directories are interleaved with the initial backlog. The final reference removal deletes the shared text and its search entry.

**Upgrade:** Opening an existing catalogue with body extraction enabled migrates its legacy path-based text and FTS records, even when incremental scheduling is disabled. Before deploying, pause and verify idle, preserve the matched code, private catalogue and recovery instructions, and rehearse on a private copy. The migration streams rows in one transaction, compares all legacy rows against jobs and checks the new FTS index before deleting the old rows. Inconsistent rows stop migration. Streaming avoids materializing a second copy of all text on a small temporary filesystem. The separate text-only service is unaffected.

**Rollback:** Rolling back the code alone cannot reconstruct the per-path index. Pause sync, confirm that the broker has released the source, stop the indexer and back up the current private database. On a separate offline copy of that paused database, run `python tools/share_content_rollback.py /absolute/path/to/copy-directory` with the current release and its memory protections. The directory must contain a standalone `index.sqlite3`. The tool streams ready paths into the old index and checks the count and FTS before removing the shared text and scheduling tables. Validate jobs, paths, text and search with the previous release before installing the converted database and matching previous plan together. Preserve the current permissions and paused grant. Never restore a historical grant into an active scheduler.

Run `python -m tools.catalogue_scale NEW_PRIVATE_DIRECTORY` to exercise 500,000 synthetic metadata records with real SQLite transactions, a reopen and a targeted delta. It does not measure SMB transfer or parsing throughput.

### Isolated single-file acceptance on a legacy host

Keep the default host checks for the sample systemd units. On a legacy host, the
kernel and active host swap require a separate acceptance deployment rather
than editing global policy. The candidate uses one unprivileged API process,
one socket broker, an API network namespace with no external interfaces, no
Docker socket in either container, and separate persistent derived data. The
HTTPS listener is a private Unix socket, reached through operator SSH forwarding.

`SHARE_INDEX_ISOLATED_MEMORY=true` and broker `--isolated-memory` are explicit
settings for this deployment. Apply a finite cgroup memory-plus-swap limit
equal to the memory limit to both containers, disable request capture and
container logging, and set up `protect_process()` in the API process before
binding the listener. The API fails closed without that setup. The broker
and extraction subprocess set their own memory and dump protections before
reading credentials and originals, respectively. The isolated broker calls the
kernel directly rather than executing a mount helper. For the verified legacy
SMB 3.0 parser, it doubles literal commas in the password option; the
unverified isolated SMB 3.1.1 path rejects comma passwords.

Use `--username` and `--file` to pin the approved account and sample basename.
This mode neither enumerates the approved subtree nor opens other files.
Use `--server-name` with the pinned IPv4 if the verified physical UNC uses a
DNS name; the mount must still report the pinned peer and precise subtree.

## Validate before scanning a real share

1. Test the units on an isolated Linux candidate using a designated non-sensitive
   fixture and credentials. Verify the effective mount is `ro,nosuid,nodev,noexec`
   CIFS, is at the approved subtree, uses the required SMB security options, and
   is absent from the normal host/API mount namespaces. Do not perform a write
   probe on the real share.
2. Submit the run through the configured owner-authenticated origin and close the browser. Verify
   the row is searchable and the one-time run retains only derived text, source metadata and the index.
   For a saved grant also verify the encrypted envelope, restart without opening a browser,
   then pause, revoke and confirm no further connections occur. Check no original or plaintext password appears in
   service arguments, environment, diagnostics, caches, or swap. The socket
   protocol's `done` frame is sent only after successful unmount and removal of
   the mountpoint. An incomplete stream must not publish a new generation.
3. Test invalid credentials, an inaccessible subtree, cancellation, broker/API
   loss, and a restarted API. Verify the last good index survives. Clearing the
   local index is not an unmount acknowledgement; inspect that the mount-owning
   service and namespace are gone. Runtime and socket deadlines
   bound cleanup; a kernel-blocked CIFS operation may require host remediation.
   Test same-path updates and a skipped unsupported format with synthetic files.
4. Separately obtain authorization for a live check with one designated
   sample. A relay from a PC is not evidence of direct authenticated SMB from the candidate.
   If effective SMB options, direct server access, mountinfo checks, or host
   policy fail, leave indexing disabled and report the failed precondition.

To roll back, remove any saved authorization before disabling the feature. Then turn off `SHARE_INDEX_OWNER_ONLY`, stop the socket and any active
broker instance, and restart the private API. This leaves ordinary uploads and
their storage alone. Use Library's clear action while enabled to remove visible
derived data, or handle the dedicated index store under the operator's backup
and retention policy. Neither action changes remote files.
