# Reader upgrades without a catalogue rebuild

2026-12-29 · Private catalogue · R4 to R5 candidate

Keep the current publication for an unchanged original while upgrading the reader.
Search checks the published listing, scope, active grant and path metadata before
ranking results. A new reader is not a new access grant. No source files move.

## What changes on open

The plan key identifies root, branch set and project. The migration recognizes the
exact earlier scope with either known WeKnora pin. It preserves directory progress,
existing text and FTS rows. Only pending basic work changes writer. A different
scope must reconcile first. R4 and R5 results keep their actual parser revisions;
pre-DocReader text stays excluded. New extraction cache hits require the current
writer, matching format and verified original digest.

With private OCR enabled, the SQLite transaction changes the checkpoint key from
digest to (digest, reader). It retains physical page position, pending additions,
evidence, attempts and deadlines. Completion resumes against the original native
text. A new path for identical bytes can get R5 work without overwriting R4.

## Refresh only selected paths

Use the internal operator function `publication.request(queue, rowid)` under the
existing private owner lease, selecting a current eligible published R4 row. Do
not accept paths from a browser or persist row IDs for later execution. Finish
any pending OCR on that publication first. No public write endpoint is added.
The normal scheduler reads the selected original through the restricted broker
and requires its release receipt. Inspect `reader_refresh` by state for this
separate work; basic job counts still describe the serving paths.

The old text remains visible during refresh. For PDF the replacement waits for
enabled OCR. Automatic promotion requires each prior page's text on the same
physical page; for DOCX the prior body must remain intact. This deliberately
sends changed reading order and formatting to review. This comparison does not
certify factual accuracy, table structure, or ranking. Failed or incomplete
candidates cannot erase good text. Changed or missing originals are different:
withdraw the stale reference rather than falling back to it. A successful switch
updates only the selected path in the same transaction as its evidence. Unused
versions are released when their last reference disappears.

Only successful, non-empty layout responses without a review flag may be reused.
The original digest, physical page, rendered JPEG digest and layout policy must
all match. Change `LAYOUT_POLICY` when the deployed model, options or projection
change. The private store keeps derived reports, not rasters. Never reconstruct
layout replies from historical merged text. Previously completed documents need
no new OCR on upgrade; an explicit reparse may need OCR on pages with no exact
cache entry. Checkpoints and layout responses have different lifetimes.

## Evidence and release gate

The private catalogue and local sync regression run passed 340 tests on Windows;
Linux descriptor semantics and POSIX signals require their target platform.
In a separate-process rehearsal, actual v0.9.1 and v0.9.3 DocReaders processed
synthetic DOCX and mixed PDF inputs using simulated SMB and layout replies. Both
the completed and interrupted R4 copies kept matching paths and physical pages.
The interrupted copy finished after page 2 with no repeated layout request.
Two paths were then promoted; one identical PDF alias stayed on R4. Revocation
hid all test hits. The independent R4 copy still served its original results.
See [publication tests](../tests/test_share_publication.py) and the
[pinned reader procedure](WEKNORA_INGEST.md#upgrade-from-revision-4).

Before release, finish outstanding work, preserve the matching R4 application
and a cold private snapshot, and rehearse on a separate protected copy. Compare
authorized paths and known queries, per-page coverage and outstanding retry
positions; verify the actual broker and layout endpoint. Keep only one writer.
For rollback before new writes, return to the untouched R4 copy with current
authorization verified. After new writes, stop and reconcile the delta first.
Never point the old writer at the new checkpoint schema or restore revoked access.
Full private-corpus acceptance remains outstanding.
