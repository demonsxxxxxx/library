# Can a reader find the right original?

Start with a question that gives the project and purpose but no filename,
folder, version or expected answer. Keep the expected sources separate from
the query. A top hit from the wrong project, an obsolete version or a quote
that cannot be reopened fails the check.

## Reproduce the search checks

From the repository root, use the development environment and an empty,
private test home. These fixtures generate their own records. They replace
site-specific catalogue exports and hard-coded project answers.

~~~sh
uv run pytest -q tests/test_project_forms.py tests/test_recall_relation_budget.py tests/test_pilot_document_search.py tests/test_weknora_retrieval_pilot.py
~~~

| Question to test | Expected behaviour | Regression |
| --- | --- | --- |
| 我要写 EX123B 中国 BLA，研制和生产情况信息表应该用哪版？ | Return both internal V3 originals. Reject the V9 entries from a different project, stage or purpose. | [Form selection and SSE](../tests/test_project_forms.py) |
| 那已经递交的是哪版？ | Say that a submission receipt is missing. Do not promote a draft. | Same session, same fixture |
| 这次写生产表，在哪一格查是哪家单位负责生产？ | Link to the production original only. Verify the label in table 1, row 1, column 2 of this synthetic document. Do not guess a value cell. | Same session, same fixture |
| What if only the document, not the cell, can be verified? | Preserve the source link, qualify precision. A missing label must not produce a fabricated location. | Same session, development form follow-ups |
| What if optional relation expansion times out? | Keep the primary result and usable database session. Record the degraded expansion in the trace. | [One-hop query budget](../tests/test_recall_relation_budget.py) |
| Can a text hit be reopened? | Open the exact table quote. Exclude stale passages and ambiguous project matches. | [Upload search](../tests/test_pilot_document_search.py) |
| Can a separate ranker establish a citation? | Reject out-of-scope, revoked or stale pairings. Reopen the matching current Library source. | [Paired candidate tests](../tests/test_weknora_retrieval_pilot.py) |

The form checks exercise the application with synthetic uploads. The paired
ranker tests use controlled responses. For a live ranker evaluation use the
[approved upload pairing procedure](WEKNORA_RETRIEVAL_PILOT.md). Project wiki
pages and alternative agents are future comparisons. Keep the query, corpus,
permissions and time budget fixed when comparing them with direct retrieval.

## Verify the private catalogue separately

With the [pinned reader environment](WEKNORA_INGEST.md) set in the test shell,
set `LIBRARY_TEST_WEKNORA_PYTHON` and `LIBRARY_TEST_WEKNORA_SOURCE` to the same
paths as their `PDF_REVISION_WEKNORA_*` counterparts. Run:

~~~sh
uv run pytest -q tests/test_share_docreader.py tests/test_share_ocr.py tests/test_share_index_api.py tests/test_share_index_connector.py tests/test_share_partitions.py
~~~

For end-to-end acceptance, use an approved isolated share and the normal owner UI:

1. Select a PDF absent from uploads. Put a distinctive phrase in a scanned
   table, not in its filename or text layer. Include a mixed page, a blank
   page and a photo with a printed caption as controls.
2. Complete one sync. Confirm the listing, extraction and PDF completion
   separately. Search for `::` followed by the phrase. It must return the
   expected path and physical page. Compare the actual table, caption and
   numbers with the original. Record the completed job and OCR request count.
   Repeat a hit and a miss with the worker idle. Searches must issue zero OCR
   requests and create zero new jobs for that revision. Verify the physical
   page again. Count visual reads separately from parse-time recognition.
3. Check a second path to the same content. Expect one PDF completion record
   and two authorized paths. Change one source and resync. The stale hit for
   that path must disappear without losing the other path.
4. On the test instance, interrupt with a later page in flight. After resume,
   verify page continuity and absence of duplicated text. Pause the test
   grant and confirm private body hits disappear. Upload search, chat and MCP
   must never surface this share-only document.

Record the build, enabled options, data path, candidate rank, verified
location, rejection reason, time to first hit and end-to-end time. Separate
cold runs from warm runs. Keep names, queries from real users, paths, document
text and credentials out of public reports.
