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

The source directory must contain `docreader/` from WeKnora commit `4818e29f8a7dd6d33402181e4eb7441a6691270f`. Library verifies the upstream modules it loads. Use a separate worker virtualenv inside the Library runtime. Install `pypdfium2`, `Pillow`, `pydantic`, `markitdown[docx,pptx]`, `python-docx`, `python-pptx`, `pandas==2.3.3` and `openpyxl==3.1.5`. The pinned `ExcelParser` passes raw bytes to a pandas helper that rejects them in pandas 3; do not use Library's base interpreter if it ships pandas 3. No WeKnora server, database, OCR plugin, or user-facing endpoint is needed.

When using an offline wheelhouse, installing `markitdown` alone does not install its DOCX extra. A missing `mammoth` makes `Docx2Parser` fall back and can silently lose text inside Word text boxes. Use the [DOCX runtime layer](../scripts/deploy/weknora-docx-runtime/Dockerfile) to pin `python-docx==1.2.0` and `pypdf==6.14.2` in both application and reader interpreters. The reader also requires `mammoth==1.11.0` and `cobble==0.1.4`. The R5 candidate uses the same package versions as the R4 resource update. Stage the Dockerfile, the hash-pinned `requirements.txt`, and the matching wheels under `wheels/` in one build context. Build offline with `docker build --network=none --pull=false --build-arg LIBRARY_BASE_IMAGE=<library-base-image> -t <docx-runtime-image> <build-context>`. The build checks imports as the non-root runtime user.

## What runs where

| Input | WeKnora docreader builtin | Library OCR and source mapping |
| --- | --- | --- |
| `.pdf` | `PDFParser` extracts native text and images by physical page. | Send at most four selected pages per request. Skip verified blanks and usable text, but include full scans where the only text is the physical page number. Keep original page numbers, OCR layout and validated table grids. |
| `.docx` | `Docx2Parser` tries MarkItDown and then its native `DocxParser` fallback. | Exclude headers and footers before conversion. Preserve body pictures as evidence with OCR disabled for Word. Assign paragraph, table, or text-box positions when verified against the original. |
| `.xlsx` | `ExcelParser` retains the first row and represents percentages as display text. | Verify cell text against the original sheet; unverified results carry a coarser location. OCR raster assets without inventing a cell address. |
| `.pptx` | `MarkitdownParser` extracts slide text and available images. | Correlate against original slide and shape positions. OCR raster assets with the best verified source location. |

WeKnora's Go application normally orchestrates OCR after docreader. In this deployment Library owns that stage and calls the server-configured `PDF_REVISION_PADDLE_OCR_ENDPOINT` endpoint. It does not follow redirects or use cloud OCR or a vision model as a fallback. The outputs go to Library's existing revision archive as `content.md`, a source map, images and available structured tables. Existing summary processing still receives the revision text; this option does not change retrieval or Agent orchestration. Word and Excel locators are structural, not rendered page numbers.

The full WeKnora application also offers a separate whole-file PaddleOCR-VL converter. This Library adapter uses the pinned DocReader and selects PDF pages locally. It does not upload the PDF to a WeKnora instance. These settings apply to Library revisions; the [private share reader](WEKNORA_INGEST.md#use-one-reader-for-uploads-and-share-files) stays offline.

## Finding a figure by its printed caption

Search a new revision for the printed caption. When the mapping is unambiguous, the hit returns the physical page and the image occurrence on that page. When only the page is certain, the text stays searchable without an asserted image link. Library does not generate descriptions from the picture or infer links from references elsewhere in the document.

- **One photo or chart:** the crop key must match its layout box. A unique standalone caption must immediately follow that crop in OCR Markdown and match the box beneath it. For sideways scans, a numbered caption can sit on the left or right. A caption between two columns needs an unambiguous direction elsewhere on the page. A `figure_title` block counts as a caption only with a figure number.
- **One caption across tables:** a unique numbered caption immediately after the tables must span aligned adjacent columns, with no competing figure. Library crops the combined region from the scanned page and keeps the individual tables. The crop identifies the group, not an individual cell. Check the original before relying on any transcribed values.

Both rules use the existing `figure_map_id` on the text row and the image row's `asset_id`, physical page and normalized box. Coordinates use the top-left origin of the rendered page. The revision endpoint and viewer resolve this occurrence through the authenticated asset endpoint. Library does not send these crops back for OCR. Older revisions retain their original links. Deploy compatible archive readers with writers before publishing new revisions; start a fresh ingest task for any in-progress shard checkpoint created under the prior page-selection policy.

## Coverage and limits

- Library checks projected text and, if necessary, tries to recover text from the same original physical page before selecting pages for OCR. Missing or unusable text is eligible. On a full-page scan, a lone folio matching the original physical number (for example, `2`, `第 2 页` or `Page 2 of 3` on page 2) does not block OCR or mask a failed request. Shards compare against the original page number. Other usable text, including short titles, still prevents automatic OCR. Mixed pages with a real heading but an unread scanned body still need review.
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
