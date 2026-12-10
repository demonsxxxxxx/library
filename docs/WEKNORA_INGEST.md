# WeKnora document ingest

The default Library parsers are unchanged. To opt in on a server, set
`DOCUMENT_INGEST_PARSER=weknora` and configure `PDF_REVISION_WEKNORA_PYTHON`
and `PDF_REVISION_WEKNORA_SOURCE` for the pinned docreader checkout and runtime.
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
