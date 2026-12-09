# Library parsing with WeKnora and internal PaddleOCR

Set these variables on the Library process that runs ingest tasks. For an isolated test, use a fresh `LIBRARY_HOME` and database. For the optional PDF viewer, give the API process the same parser settings.

```dotenv
DOCUMENT_INGEST_PARSER=weknora
PDF_REVISION_WEKNORA_PYTHON=/absolute/path/to/docreader-venv/bin/python
PDF_REVISION_WEKNORA_SOURCE=/absolute/path/to/pinned-weknora-source
PDF_REVISION_PADDLE_OCR_ENDPOINT=http://ocr.example.invalid/layout-parsing
# Optional: use this same OCR backend for the PDF viewer's Recognize action.
# PDF_REVISION_VIEWER_ENABLED=true
```

The source directory must contain `docreader/` from WeKnora commit `7d064bc3a259f87634840199f565ec4dd644ba1e`. Library verifies the upstream modules it loads. Use a separate worker virtualenv inside the Library runtime. Install `pypdfium2`, `Pillow`, `pydantic`, `markitdown[docx,pptx]`, `python-docx`, `python-pptx`, `pandas==2.3.3` and `openpyxl==3.1.5`. The pinned `ExcelParser` passes raw bytes to a pandas helper that rejects them in pandas 3; do not use Library's base interpreter if it ships pandas 3. No WeKnora server, database, OCR plugin, or user-facing endpoint is needed.

When using an offline wheelhouse, installing `markitdown` alone does not install its DOCX extra. A missing `mammoth` makes `Docx2Parser` fall back and can silently lose text inside Word text boxes. Use the [DOCX runtime layer](../scripts/deploy/weknora-docx-runtime/Dockerfile) to add `mammoth==1.11.0` and `cobble==0.1.4` to the existing interpreter without changing its other packages. Stage the Dockerfile, the hash-pinned `requirements.txt`, and the matching wheels under `wheels/` in one build context. Build offline with `docker build --network=none --pull=false --build-arg LIBRARY_BASE_IMAGE=<library-base-image> -t <docx-runtime-image> <build-context>`. The build checks imports as the non-root runtime user.

## What runs where

| Input | WeKnora docreader builtin | Library OCR and source mapping |
| --- | --- | --- |
| `.pdf` | `PDFParser` extracts native text and images by physical page. | Send at most four pages per request. Exclude verified blank pages and pages with usable projected or recovered text. Keep the original physical page numbers, OCR layout and validated table grids. |
| `.docx` | `Docx2Parser` tries MarkItDown and then its native `DocxParser` fallback. | Exclude headers and footers before conversion. Preserve body pictures as evidence with OCR disabled for Word. Assign paragraph, table, or text-box positions when verified against the original. |
| `.xlsx` | `ExcelParser` retains the first row and represents percentages as display text. | Verify cell text against the original sheet; unverified results carry a coarser location. OCR raster assets without inventing a cell address. |
| `.pptx` | `MarkitdownParser` extracts slide text and available images. | Correlate against original slide and shape positions. OCR raster assets with the best verified source location. |

WeKnora's Go application normally orchestrates OCR after docreader. In this deployment Library owns that stage and calls the server-configured `PDF_REVISION_PADDLE_OCR_ENDPOINT` endpoint. It does not follow redirects or use cloud OCR or a vision model as a fallback. The outputs go to Library's existing revision archive as `content.md`, a source map, images and available structured tables. Existing summary processing still receives the revision text; this option does not change retrieval or Agent orchestration. Word and Excel locators are structural, not rendered page numbers.

For PDF pages processed by PaddleOCR, Library can map an exact, standalone caption to one image occurrence. The crop key must agree with an image/chart layout box; the same caption must immediately follow the crop in the OCR Markdown and uniquely match a caption box beneath it. The source map stores `figure_map_id` on the text row and the crop's `asset_id`, physical page and normalized box on the image row. Caption and image coordinates use the top-left origin of the OCR-rendered page. Archive lookup, the PDF revision endpoint and the revision-backed viewer return the linked occurrence; use the existing authenticated revision asset endpoint to load JPEG bytes. This does not require any new database fields or send images to a model. If the OCR evidence is ambiguous, the text and image stay page-linked without an asserted pairing. References elsewhere in the document are not inferred. Older revisions remain readable; create a new revision to get caption links.

## Coverage and limits

- Library checks projected text and, if necessary, tries to recover text from the same original physical page before selecting pages for OCR. The presence of a native layer alone does not block OCR; a page whose projected and recovered text is missing or unusable (for example, a recovered string containing NUL) is eligible. Usable native text is retained even on mixed scan pages.
- Verified blank pages are skipped before OCR. Library checks the original page instructions, including a bounded white-page render for supported space-only text. An image, drawing, annotation or unrecognized instruction prevents this shortcut. The Text view shows **Blank page skipped**. The page retains its physical number, is counted in `blank_page_count` and listed in `blank_pages`, and is excluded from failed pages, archived content pages and text indexing. Existing revisions are unchanged. Deploy compatible archive readers with the writer before publishing new blank-page records.
- When Paddle returns no Markdown text, Library can reuse readable title, caption or body blocks from the same layout pass as review-required text at the physical page. It does not infer a specific figure attachment. When the layout shows only figures and incidental marks and a page-linked image is available, the PDF viewer shows **Figure page archived** in the Text view. That page counts in `archived_pages`, not `indexed_pages`. A detected body/table with no usable text or a failed OCR request is not a figure-only success. No additional OCR request is made for figure crops. Older revisions remain unchanged; deploy compatible archive readers along with writers before publishing figure-only pages.
- If WeKnora emits overlapping text ranges on one physical page, Library reads their covered span once and keeps page-level evidence for that page. Its coverage records `docreader_source_locator_overlap_page_only`. Other pages keep the normal projection and OCR selection. Cross-page overlaps, invalid offsets and uncovered nonblank text still fail validation.
- An embedded image that WeKnora lists but does not anchor to a page range remains available in the original PDF. Library keeps the mapped content, omits that image from the archive, and records the document-wide warning `docreader_document_has_unanchored_images`. A missing scan-page anchor or inconsistent scan-page counts still fail validation.
- Excel and PowerPoint OCR covers up to 24 distinct raster assets per document. Vector charts are not rendered for OCR. Unmatched or skipped media are reported in revision warnings. A document with neither native nor OCR text does not pass ingest. Image-only Word files with no readable text therefore fail this route. [Word parser and image policy](WEKNORA_INGEST.md#what-the-word-parser-keeps)
- OCR text remains review-required (`paddle_ocr_needs_review`). Check signs, values, units and table layout in the source before relying on the transcription. An archive with text on every page is not evidence that every value is correct.
- A direct parse is limited to **16 MiB** and **200 physical pages**. Legacy `.doc`, `.xls`, `.ppt` and macro formats retain their existing handling. For modern inputs rejected by this route, ingest reports failure instead of silently using the old parser.
- Direct revision ingest skips recognized encrypted PDFs and modern Office packages without decrypting them. The original is retained and the delivery is cancelled with `encrypted_document_skipped` instead of retried. This is not a successful parse.

## Background large-PDF pilot

Set `PDF_INGEST_SHARDING_ENABLED=true` on an isolated Library worker using the WeKnora PDF route. Office inputs and the on-demand **Recognize** endpoint keep their existing limits.

| Server setting | Default | Meaning |
| --- | --- | --- |
| `PDF_INGEST_SHARD_MAX_BYTES` | `16777216` | Direct-parse threshold and measured maximum bytes per shard. |
| `PDF_INGEST_SHARD_MAX_PAGES` | `200` | Direct-parse threshold and physical-page ceiling per shard. The initial large-PDF extraction window is at most eight pages. |
| `PDF_INGEST_SOURCE_MAX_BYTES` | `4294967296` | Admission ceiling for an original, independent of any upload/proxy limits. |
| `PDF_INGEST_SOURCE_MAX_PAGES` | `2500` | Admission ceiling for physical pages in the original. |

Library streams the original to private worker storage and checks it against the catalogue version. The PDFium child process extracts standalone PDFs from that file. Library halves an oversized range until it fits; a page that still exceeds the budget is recorded at its original page number, without dropping later pages. Only selected pages go to the internal OCR endpoint. Archived images are copied from finished shards without collecting all image bytes in memory.

One large PDF runs at a time per worker process. A transient OCR or parser failure prevents final publication; retrying the task resumes from its private checkpoints. If the configured OCR endpoint changes, start a new ingest task instead of using checkpoints produced by the previous endpoint. Merging preserves physical page numbers, image occurrences and caption links. Successful publication removes its checkpoints. The daily `prune` task removes checkpoints for expired terminal deliveries before deleting their task rows (`TASK_RETENTION_DAYS`, default 30; zero disables this task retention). Pending retries and running deliveries keep their checkpoints. Reserve disk for the original, intermediate archives, and the published copy.

Large-file revision text and images come from the immutable archive; obtaining them does not verify the bytes currently in storage. The viewer requests revision metadata initially, and loads the selected page's text and layout when switching to those modes. New archives have per-page preview records; older archives without those records use the canonical text, source map and layout, but do not load unrelated image bytes. Each image request verifies only its requested asset. The original-page panel checks the current original separately; changing pages cancels the old request, and a busy slot is retried with backoff. Each large-file original-page proof still streams the current original to verify its checksum. The browser's authenticated whole-PDF preview and high-volume retrieval performance are separate from this pilot.

## Reprocess and rollback

The setting applies to new ingest tasks. For an existing file, enqueue a **new reprocess task** (`POST /v1/files/{file_id}/reprocess`). This creates a new immutable revision; retrying the same delivery may reuse the revision it already published. Do not start bulk reprocessing until the pilot formats and quality have been accepted.

The text-box locator records one-based XML order (`textbox`, `textbox_paragraph`) in `word/document.xml`, tied to the revision's original bytes. Repeated text without a unique match retains document-level evidence. These are structural locations, not rendered page numbers or viewer links. Before publishing archives with these fields, deploy a compatible reader alongside the writer; an older strict reader cannot open such archives. Keep that reader compatibility in the rollback image and roll back behavior rather than restoring a database snapshot over later writes.

To roll back, restore `DOCUMENT_INGEST_PARSER=configured` and the previous `PDF_INGEST_PARSER`, `OFFICE_INGEST_PARSER`, and `PDF_REVISION_PADDLE_OCR_ENABLED` settings, then restart the Library processes. This changes future parsing, not the content already archived. For PDF-only trials, use `configured` with `PDF_INGEST_PARSER=weknora-builtin` and `PDF_REVISION_PADDLE_OCR_ENABLED=true` instead of the unified switch.
