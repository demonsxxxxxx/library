# WeKnora document ingest

## Use one reader for uploads and share files

Configure `PDF_REVISION_WEKNORA_PYTHON` (interpreter) and `PDF_REVISION_WEKNORA_SOURCE`
(checkout root) with absolute paths for each process doing extraction. Set
`DOCUMENT_INGEST_PARSER=weknora` on the upload worker. Share text search, the
selected catalogue queue and owner-local source tools use DocReader directly.
Metadata-only listing does not load it. No WeKnora database, HTTP server, queue
or separate knowledge base is needed.

Library reads the authorized original and passes bytes to a local child. The
child verifies the pinned WeKnora v0.9.3 modules and uses `PDFParser` or
`Docx2Parser`. A missing or mismatched runtime stops extraction. Library checks
physical page numbers and Word locations against the original. The two outputs
serve different readers:

- Uploads can retain mapped Markdown, images and coverage in a document revision.
  Office support includes XLSX and PPTX. OCR settings below apply to uploads.
- [Private share extraction](SHARE-INDEX-BROKER.md#opt-in-to-selected-text-extraction)
  returns bounded text for PDF and DOCX. An authorized catalogue can use the
  [internal layout relay](SHARE-INDEX-BROKER.md#private-pdf-completion) for PDF regions.
  The index stays separate from the upload vault, chat and embeddings. The project form selector checks the
  winning DOCX files in memory for titles and table locations.

Before changing the pin, review upstream `docreader/parser/pdf_parser.py`,
`source_locator.py`, `docx2_parser.py` and the Office modules including
`excel_parser.py`. Update the commit and module manifests in the two WeKnora
workers. If the projected text changes, advance the private reader revision.
Run `tests/test_share_docreader.py` against the candidate runtime, then compare
the same authorized PDF and DOCX samples across deployment boundaries. Check
page order, table text, source locations and unreadable cases before resuming.

## Upgrade from revision 4

The private R5 candidate serves compatible published R4 transcripts under their
original revision. An upgrade alone does not enqueue the catalogue. Only a
matching source and scope may adopt the old plan key. An R4 PDF checkpoint
resumes against its R4 text; R5 jobs use separate checkpoints. Rehearse the
[publication and recovery procedure](SHARE-READER-PUBLICATION.md) on an isolated
copy before switching. Never run the old writer on the migrated database.

The new reader verifies additional Office helpers and uses an unwritable
scratch prefix for private children. Test PDF source block overlaps against the
real v0.9.3 export; do not edit the revision stamp of a v0.9.1 fixture.

## Configure OCR for uploads

If using PaddleOCR, set `PDF_REVISION_PADDLE_OCR_ENDPOINT` to the full layout
parsing URL for the trusted internal service. With no endpoint, the adapter
does not send document content and reports `paddle_ocr_endpoint_not_configured`.
After setting the endpoint in the worker configuration, use **Reprocess** for
affected files once their previous task has finished. An automatic retry of
that same task cannot reuse an archive marked with the missing-endpoint warning.
Reprocess starts a new task and leaves the old revision intact.

## Reading an indexed PDF

The default PDF read follows the revision selected at ingest. Use `page_start`
and `page_end` for physical pages, or search the archived text with `pattern`.
Those reads return mapped native or OCR text without fetching the source PDF.
To read by its printed label, pass `page_label`; Library requires an exact,
unique match in the verified original's page-label metadata, within the 16 MiB
whole-file limit. If there is no unique label, use `page_start` instead. For
PDFs with alphabetic numbering (`/A` or `/a`) anywhere in the label metadata,
use `page_start`: the PDF parser cannot reliably resolve those labels.
If a selected page range has no archived text, an explicit `question` can use
the configured vision profile within that same limit. For exact numeric
verification, `numeric_check` still uses original pixels, not the archived OCR.
If DocReader opens an unencrypted PDF but the OCR slicer cannot read its root,
the background worker retries with bounded PDFium copies. Archived page
numbers and source links still identify the original upload.

## What the Word parser keeps

The WeKnora DOCX path removes section headers and footers from an in-memory
copy before conversion. Their text and exclusive images do not enter Markdown,
OCR, or the text sent for indexing. Body paragraphs, tables, body images, and
referenced footnotes remain available. An image also used in live body content
is not removed with the header or footer. Deleted or moved-out references do not
keep otherwise header-only images in the parser copy.
If a section header or footer points to an absent `NULL` image, the worker can
exclude that damaged part from the parser copy and record a coverage warning.
Missing body assets do not qualify for this recovery.

The original upload remains unchanged. The archive records its identity and
size rather than those of the parser copy. A version number or document code
written only in a header or footer can still be read in the original Word
file, but it is not searchable through the new parse. Existing revisions
remain unchanged, including revisions already published by a retrying delivery.

The Word parser preserves pictures without sending them to OCR, even when
PaddleOCR is enabled for PDF or other Office formats. When a unique native
figure caption immediately follows a body paragraph containing a single
supported picture, the caption links to that specific figure occurrence.
The Word evidence viewer displays supported raster pictures and offers the
original EMF as a download without rasterizing it. If the caption cannot be
linked reliably, the figure is preserved without guessing a caption. Already
published archives are not modified; a new revision requires reprocessing.
When DocReader exports a picture byte-for-byte from the Word package, the
worker sends its content reference rather than another Base64 copy. Library
still archives the original picture bytes; the worker output limit is unchanged.
An image-only Word document without readable text is not indexed. Once a
revision with EMF or native caption links has been published, keep a compatible
archive reader when rolling back.
