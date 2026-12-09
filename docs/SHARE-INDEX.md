# Index a company share without importing the originals

In your private Library instance, open **Settings → Share Index**. Enter the share account and password and select **Connect and index**. After Library accepts the job, your browser can close. Return to the same tab to check progress, search the extracted text, or read a preview. To refresh again, re-enter the credentials. A server restart interrupts the current job; it does not reconnect automatically.

The index supports DOCX text and tables and PDF files with a text layer. It keeps relative paths, file version metadata, and extracted text in its own local SQLite store. It does not contain the source files, run OCR, call a model, or feed the regular uploads, Agent, export, or WebDAV paths. Parsed previews show up to 50,000 characters. Use the share itself to open originals.

## Pilot a local Word and PDF sample

For a small trial on a Mac, point the native revision parser at a directory of trusted test files. Give it a new output directory outside the input tree.

```sh
uv run python -m library.document_revisions.parse_sample ./test-documents --output ./pilot-results --per-format 3 --seed 20261206
```

`report.json` lists the eligible counts, selected relative paths, source checksums, outcomes and revision directories. Each readable revision contains Markdown, a source map, a manifest and any preserved assets. PDF coverage follows physical pages. Word locations follow paragraphs and tables. Inspect warnings for image text, unverified layout and Word parts outside the body. A revision can pass archive readback while its text extraction is partial or failed.

On macOS the sample command enables offline Apple Vision by default. A PDF page with extractable text uses that layer, including searchable scans and pages containing both text and images. When the native reader finds no text, PDFium checks the original physical page before rendering it for OCR. A page verified empty is recorded as `blank_page_verified`. OCR text appears in `content.md` with a corresponding `kind="ocr"` row in `source-map.jsonl`. The manifest marks the page `apple_vision` and `partial` so reviewers can check text and reading order against the original. An OCR error or empty response records a failed page and parsing continues.

Use `--no-pdf-ocr` for a native-only comparison. The local OCR worker accepts PDFs up to 16 MiB and 1,000 physical pages, with a 45-second timeout per candidate page. Out-of-limit pages retain a failure reason. Linux native samples use text extraction by default. Native PDF **upload revisions** on a Mac can opt into the same recognition with `DOCUMENT_REVISION_INGEST_ENABLED=true` and `PDF_REVISION_APPLE_VISION_ENABLED=true`.

This command processes local inputs independently of the SMB service. The broker uses a lighter extractor. Its mixed-PDF preview includes markers for pages with missing text or extraction errors when at least one page yielded text.

## Enable only for a single owner

Use one Linux Library API process with a local data volume. It holds an exclusive filesystem lock on the private index; a second API process sharing that volume cannot open it. Route the UI and `/v1/share-index` to the same configured origin. Require `LIBRARY_API_TOKEN` and give it only to the owner. The token identifies the private instance, not individual users. Do not set `SHARE_INDEX_OWNER_ONLY=true` on a shared or unauthenticated deployment.

| Setting | Required value |
| --- | --- |
| `SHARE_INDEX_OWNER_ONLY` | `true` only on the dedicated owner-only instance. Default: `false`. |
| `SHARE_INDEX_ORIGIN` | The browser origin, e.g. `https://library.example.com`, with no path or trailing slash. Private deployments can explicitly set an `http://` origin. The browser scheme, host, and port must match. |
| `SHARE_INDEX_SOCKET` | Absolute path to the local broker's socket. |
| `SHARE_INDEX_SOURCE_ID` | A versioned identifier matching the broker's approved root. Change the identifier when the source binding changes. |
| `SHARE_INDEX_SOURCE_LABEL` | A short label displayed to the owner. |

Block bypasses to the API listener. The reverse proxy must overwrite forwarded protocol headers, preserve the browser `Host` including any non-default port, and be the only trusted Uvicorn forwarding peer. Do not allow arbitrary trusted proxy addresses. Disable request body logging, buffering credentials to disk, and caching for the share routes. HTTP transmits the password and Bearer token without encryption; use HTTPS when the network path is not private and trusted. Do not put passwords in a URL or `.env`. The API refuses new runs when credentials cannot be protected from swap and core dumps. Follow the broker guide for host or isolated-process memory protections, and verify that telemetry does not capture request bodies.

Install the restricted Linux broker as described in [the broker guide](SHARE-INDEX-BROKER.md). Library does not need mount privileges. The broker is configured with the approved share root before users can connect; the settings form cannot select another host or root. Do not enable the feature until an isolated fixture confirms direct authenticated access, effective read-only mode, cleanup after failure, and no persistent original on the candidate host.

## Refresh and recover

On a successful refresh, changed files replace their derived contents under the same document ID. An unchanged file is not parsed again. If a previously indexed path disappears, the scan fails without replacing the last successful index: a listing cannot distinguish deletion from a permission change. Check access first. If the files or permissions changed, clear the index before rebuilding from the approved source. Search remains available when the source is offline; the timestamp is the last successful index, not a check of current share permissions.

**Clear index** cancels the API's local run and removes online search results without connecting to the share. The broker owns the mount and may still be cleaning it up. Check the broker service and private mount namespace if completion of unmount matters. Use Clear index to remove derived contents when the index is no longer authorized. Manage old copies in backups separately. To turn the feature off, set `SHARE_INDEX_OWNER_ONLY=false` and restart the API; regular uploads and their storage are unchanged.
