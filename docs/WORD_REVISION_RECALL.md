# Word revision recall pilot

Use `recall_knowledge` for a mixed question about a Word document. Send the
returned `revision_read` and relevant `other_revision_reads` selectors to
`read_files` for the same entry. No tool or classifier has to decide first
whether the question is about prose, a table, or a figure.

For a known Word entry, a `read_files` request with no `reads` opens a short
overview with citable passages such as headings and footnotes.
Use targeted recall when the overview doesn't contain the needed evidence.

For new WeKnora DOCX revisions, parsing uses an in-memory copy without section
headers or footers (including their exclusive images). Those parts do not enter
Markdown, OCR, or the passage index. A version number that occurs only in a
header or footer can still be viewed in the unchanged Word original. Body text,
tables, body images and footnotes remain in scope. Existing revisions and citations
are not rewritten by this policy change.

For a mixed question about one named Word file, resolve its entry first. Then
call the same `recall_knowledge` tool with `entry_id` and `word_questions`.
Use one question label and up to six literal clues per item. For an explicit
request to read a footnote, set `word_part` instead. Header and footer reads
are only available on prior revisions that actually archived those parts. The
response pins the revision in `word_scope` and returns per-question
`word_hits` plus `overview_reads`. Pass the selectors to `read_files`. Use
`next_part_offset` as `part_offset` to continue reading the requested part
beyond ten passages. Retry any missing item with the same `entry_id` and
`revision_id`; a changed revision fails that retry.

Finish with one `word_answers` row for each number in the first `word_scope`.
Each answered row requires a `word_question` citation from a visible read of
that same revision. Leave out `answer` for an item that could not be verified.
The runtime renders these rows instead of asking the model to rewrite them.
It checks the source and quote range, not whether the quote entails the answer.

`read_files.text` is the citable archive range. Section and table labels in
`extras.related_context_not_for_quote` help interpret it. A figure OCR read can
return its archived image occurrence; body text can return figures with the
same verified source address. Cite only `text`, using the `revision_id` and
`source_map_id` in `revision_evidence`. Word addresses are OOXML part, paragraph,
or table coordinates, not rendered page numbers.

If a verified Word grid contains a cell the Markdown omitted, the same recall
and read tools can return a `cell-<table>-<row>-<column>` evidence ID. It points
to the original grid cell, not to a covered slot of a merge. Citation offsets
for that ID are Unicode code points within the cell itself. Rebuild the passage
index to enable these IDs for archives that already have a verified grid.

Click a pinned Word citation to open the archived quote and its verified
address. **Open original Word** switches to the original viewer without a
text-based jump. A stale citation shows an unavailable state rather than
silently jumping to a similar sentence in a different version.

## Local use

1. Apply schema revision `0018_revision_passages` to the pilot database, then
   set `WORD_REVISION_RECALL_ENABLED=true`. The parser selection stays independent.
2. For newly ingested Word archives, the ingest persistence transaction builds
   the search projection. The archive and original are not changed by indexing.
3. To index already published revisions without running a parser or model,
   run `python -m library.document_revisions.rebuild_word_passages <entry-uuid> ...`
   against the same pilot database and `LIBRARY_HOME`. Supply the entry that
   owns the archive. A deduplicated sibling entry does not inherit its locator.

Rebuilding an old archive cannot recover content its parser omitted or add a
source address it never recorded. Disable the flag to hide pinned recall/read
without deleting originals, archives, or the index. Keep this lexical pilot
limited to a sample until its scan and ranking cost have been measured; the
tool regression uses SQLite and replayed parser/OCR output.

`PDF_REVISION_RECALL_ENABLED=true` independently enables the same passage
index for PDF archives. Use the selectors from `recall_knowledge` to read only
the matching archived PDF ranges. Each archived PDF citation links to a
physical page and its revision. It verifies that binding when opened and
shows an unavailable state after the entry is replaced or reindexed.
The existing rebuild command also accepts PDF entry IDs. This does not parse
the original again or change the PDF pixel-verification path.
