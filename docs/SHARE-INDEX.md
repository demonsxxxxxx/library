# Index a company share without importing the originals

In your private Library instance, open **Settings → Share Index**. Enter the share account and password and select **Connect and index**. After Library accepts the job, your browser can close. Return to the same tab to check progress, search the extracted text, or read a preview. This is a one-time connection by default. For unattended refresh, select **Save access and sync every 30 minutes** before submitting. The option appears only when your operator enables saved access.

### Keep the index current

Check the **approved folder** before saving access. A successful connection saves an encrypted password for this account and folder. The next sync time appears separately from the last successful index refresh: signing in does not mean that the scan finished. The server mounts the share read-only for each run and releases it afterward. It does not keep an interactive Windows session open.

- **Sync now** starts a refresh using saved access. **Pause sync** stops the current run and keeps the encrypted password. **Resume and sync now** turns the schedule back on. A restart runs an overdue refresh once; scans cannot overlap.
- **Update saved password** replaces the local authorization after a verified connection. It does not change the password in AD. If sign-in is denied or the connection ends before access is confirmed, automatic attempts stop, including after a restart. Check access and submit the current password again. A failed update does not reactivate the old password.
- **Remove saved access** cancels the local run, removes the encrypted password from the live database and stops future connections. It keeps search results. To remove those too, use **Clear index**. Clearing alone pauses automatic refresh and retains saved access.

### What is indexed

Check the mode under **Share Index** before signing in. **File catalogue** lists file names, paths, sizes and modification times, including images and large files. Search by a file name or part of a relative path. A file no longer visible is counted as *not seen*, not as a confirmed deletion. Only the last completed listing is searchable. In this mode a large tree needs saved access to finish across multiple short-lived connections. A one-time connection never saves a password and cannot reconnect automatically.

With [selected extraction](SHARE-INDEX-BROKER.md#opt-in-to-selected-text-extraction) enabled, enter `Example/ :: applicant name` to find a phrase within matching paths, or `:: applicant name` for text matches alone. Use at least three characters for the phrase.

Simple searches return up to 25 locations. They take the first 15 path matches, then ranked text matches, then any remaining path matches. Each path appears once. A matching file can show both its size and a text or page hint. Open the original on the share to check the evidence and current access. Search uses the published snapshot. Pausing or revoking access hides text matches. The catalogue retains paths until cleared.

For recognized Chinese lookup questions with a project code or stage, the catalogue checks the requested scope before ranking paths and text. Other queries start with a literal search. A question can supply up to three phrases. For page questions, the topic locates matching pages and a named document helps rank results. Version questions use modification time to order candidates for review. Check the original for approval and effective dates. [Search evaluation](SEARCH_PHASE_14.zh-CN.md)

The private status API reports `parsing.counts` separately from listing progress. Eligible files are nonempty PDF and DOCX files up to 16 MiB outside temporary and held paths. Selected extraction uses WeKnora DocReader and skips encrypted files and PDFs over 200 pages. A `ready` result means searchable text exists, not that every page was readable. `no_text` means the reader found no text; it does not establish that a page is blank. `legacy` counts incompatible results, including pre-DocReader v2/v3. Published R4 text stays searchable during a reader upgrade; new jobs use R5. See [reader upgrades](SHARE-READER-PUBLICATION.md). Resource limits, unavailable sources and parser failures are reported separately.

With [private PDF completion](SHARE-INDEX-BROKER.md#private-pdf-completion), check `parsing.ocr` as well: it counts unique PDFs, not paths or reader revisions. If two revisions coexist, pending work (including delayed retries) takes precedence, followed by errors and then the newest completed revision. Checked pages count the longest contiguous prefix per PDF; layout responses count actual accepted calls across retained checkpoints, excluding cache hits. Search results include up to six physical pages for a literal PDF text hit. Use the listed path to open the original on the share and check those pages. A zero pending count in the basic reader does not mean PDF completion has finished.

The default **text index** uses the same [WeKnora DocReader](WEKNORA_INGEST.md) as selected extraction. It supports DOCX text and tables and PDFs with a text layer, with a separate 500-page limit for this mode. Previews show up to 50,000 characters, with physical page numbers and verified Word paragraph or table anchors where available. The local SQLite store contains relative paths, file version metadata and text. It does not contain originals, run OCR, call models or publish to uploads, Agent, export or WebDAV. Open originals on the share.

Both extraction modes require the pinned reader. A catalogue that only lists files needs no reader. On upgrade, refresh a text index to replace its last published snapshot. Selected catalogue extraction keeps previous-reader results separate until a source changes or an operator explicitly rebuilds it.

For live progress check `parsing.runtime` on `GET /v1/share-index`. It reports the worker limit, current and peak parser use, committed batches, files processed during listings, read volume and read time since service startup. Runtime counters reset at restart; the file counts persist. A processed file may be a skip or an error. A listing and text extraction can both advance while the phase is `scanning`.

With [incremental listings](SHARE-INDEX-BROKER.md#incremental-scheduled-listings-for-a-large-source), each scheduled refresh checks part of the tree. The last successful time applies only to that batch. Unchecked directories can still contain older results. A ten-minute schedule does not mean all files have been rechecked within ten minutes. Use `refresh.unchecked` for directories awaiting an initial visit and `refresh.due` for work already due. Use `parsing.unique_texts` for distinct indexed contents and `parsing.pending_edits` for priority changes. Searching shared content still returns individual source paths.

## Pilot a local Word and PDF sample

For a small trial on a Mac, point the native revision parser at a directory of trusted test files. Give it a new output directory outside the input tree.

```sh
uv run python -m library.document_revisions.parse_sample ./test-documents --output ./pilot-results --per-format 3 --seed 20261206
```

`report.json` lists the eligible counts, selected relative paths, source checksums, outcomes and revision directories. Each readable revision contains Markdown, a source map, a manifest and any preserved assets. PDF coverage follows physical pages. Word locations follow paragraphs and tables. Inspect warnings for image text, unverified layout and Word parts outside the body. A revision can pass archive readback while its text extraction is partial or failed.

On macOS the sample command enables offline Apple Vision by default. A PDF page with extractable text uses that layer, including searchable scans and pages containing both text and images. When the native reader finds no text, PDFium checks the original physical page before rendering it for OCR. A page verified empty is recorded as `blank_page_verified`. OCR text appears in `content.md` with a corresponding `kind="ocr"` row in `source-map.jsonl`. The manifest marks the page `apple_vision` and `partial` so reviewers can check text and reading order against the original. An OCR error or empty response records a failed page and parsing continues.

Use `--no-pdf-ocr` for a native-only comparison. The local OCR worker accepts PDFs up to 16 MiB and 1,000 physical pages, with a 45-second timeout per candidate page. Out-of-limit pages retain a failure reason. Linux native samples use text extraction by default. Native PDF **upload revisions** on a Mac can opt into the same recognition with `DOCUMENT_REVISION_INGEST_ENABLED=true` and `PDF_REVISION_APPLE_VISION_ENABLED=true`.

This command processes local inputs independently of the SMB service. Only the separate text-index mode offers a mixed-PDF preview with markers for missing text or extraction errors. The private catalogue returns matching paths only.

## Enable only for a single owner

Use one Linux Library API process with a local data volume. It holds an exclusive filesystem lock on the private index; a second API process sharing that volume cannot open it. Route the UI and `/v1/share-index` to the same configured origin. Require `LIBRARY_API_TOKEN` and give it only to the owner. The token identifies the private instance, not individual users. Do not set `SHARE_INDEX_OWNER_ONLY=true` on a shared or unauthenticated deployment.

| Setting | Required value |
| --- | --- |
| `SHARE_INDEX_OWNER_ONLY` | `true` only on the dedicated owner-only instance. Default: `false`. |
| `SHARE_INDEX_ORIGIN` | The browser origin, e.g. `https://library.example.com`, with no path or trailing slash. Private deployments can explicitly set an `http://` origin. The browser scheme, host, and port must match. |
| `SHARE_INDEX_SOCKET` | Absolute path to the local broker's socket. |
| `SHARE_INDEX_SOURCE_ID` | A versioned identifier matching the broker's approved root. Change the identifier when the source binding changes. |
| `SHARE_INDEX_SOURCE_LABEL` | A short label displayed to the owner. |
| `SHARE_INDEX_CATALOGUE` | Default `false`. Enable only with the matching broker `--catalogue` flag, fixed account, separate source ID and fresh private data directory. |
| `SHARE_INDEX_BODY_PLAN` | Optional read-only operator plan for scoped extraction. Requires an isolated catalogue, saved access and matching broker options. |
| `SHARE_INDEX_ACCOUNT` | Optional. Exact bare username fixed by the broker's `--username`. Use a separate source ID and data directory for a different owner or root. |
| `SHARE_INDEX_KEY_FILE` | Optional. Absolute path to a separate, read-only, owner-private file containing 32 random binary bytes. Both optional settings are needed for saved access. |

### Enable unattended refresh on a private instance

Use the protected share API process only. Provision the key outside `LIBRARY_HOME`, in a trusted directory separate from the data volume, logs and backups. Mount it read-only for the API UID (e.g. mode `0400`); do not reuse the Bearer token. The key must be a regular file with no other hard links, not a symlink, and not readable by group or others. Keep it stable across restarts. Use a separate key per owner. Do not use an instance where someone else can obtain the owner's token, including through shared browser configuration.

The private database adds a singleton `saved_grant` table containing an AES-256-GCM envelope, state and next scheduled time. The key is read on demand via the protected process; OpenSSL 3 (`libcrypto.so.3`) authenticates the source ID, origin and account with the ciphertext. Losing the key requires fresh authorization. Revoking the live grant cannot erase backups: never restore a saved grant directly into a running scheduler. Before changing keys, revoke access, replace the protected key file, then sign in again.

Use the existing FastAPI router with ASGI lifespan enabled. Its scheduler runs under the same exclusive owner lock as manual scans and does not depend on an open browser or a task worker. The previous one-time `POST /runs` never saves credentials. Explicit `POST /authorization` is the only enrollment route; `POST /sync`, `POST /pause` and `DELETE /authorization` do not take credentials. The UI uses the same owner and origin checks as private search. Catalogue requests that change state or search also require `X-Share-Source` to match the source reported by the status endpoint. Refresh old tabs after a change of source. Never copy a saved grant between roots. Use a bounded pilot folder for the text index: scheduling does not remove its per-run limits.

### Protect the connection

Block bypasses to the API listener. The reverse proxy must overwrite forwarded protocol headers, preserve the browser `Host` including any non-default port, and be the only trusted Uvicorn forwarding peer. Do not allow arbitrary trusted proxy addresses. Disable request body logging, buffering credentials to disk, and caching for the share routes. HTTP transmits the password and Bearer token without encryption; use HTTPS when the network path is not private and trusted. Do not put passwords in a URL or `.env`. The API refuses new runs when credentials cannot be protected from swap and core dumps. Follow the broker guide for host or isolated-process memory protections, and verify that telemetry does not capture request bodies.

Install the restricted Linux broker as described in [the broker guide](SHARE-INDEX-BROKER.md). Library does not need mount privileges. The broker is configured with the approved share root before users can connect; the settings form cannot select another host or root. Do not enable the feature until an isolated fixture confirms direct authenticated access, effective read-only mode, cleanup after failure, and no persistent original on the candidate host.

## Refresh and recover

In the text index, on a successful refresh, changed files replace their derived contents under the same document ID. An unchanged file is not parsed again. If a previously indexed path disappears, the scan fails without replacing the last successful index: a listing cannot distinguish deletion from a permission change. Check access first. If the files or permissions changed, clear the index before rebuilding from the approved source. Search remains available when the source is offline; the timestamp is the last successful index, not a check of current share permissions.

**Clear index** cancels the API's local run and removes online search results without connecting to the share. The broker owns the mount and may still be cleaning it up. Check the broker service and private mount namespace if completion of unmount matters. Use Clear index to remove derived contents when the index is no longer authorized. Manage old copies in backups separately. To turn the feature off, set `SHARE_INDEX_OWNER_ONLY=false` and restart the API; regular uploads and their storage are unchanged.
