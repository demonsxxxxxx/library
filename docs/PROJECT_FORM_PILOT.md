# Selecting current Word drafts in auto chat

This pilot uses the Library folder catalogue and verified Word archives. Refresh the catalogue from the source before validation. Files that have never been registered are invisible to chat. The private Share Search index stays separate.

## Enable in an isolated deployment

Use `PILOT_DOCUMENT_SEARCH_ENABLED=true` and `WORD_REVISION_RECALL_ENABLED=true`. Leave both at their existing defaults elsewhere. For new native fixtures, also enable `DOCUMENT_REVISION_INGEST_ENABLED=true` and use the Library Office parser. Existing readable revisions need no reparse. Only text-only Auto turns use the selector. Quick, Deep and unrelated questions keep the original planner.

The selector recognizes the Chinese form titles 研制情况信息表 and 生产情况信息表, including a shared suffix in a question. It needs two unambiguous folder names anywhere in the question, with the stage under the project. Matching normalizes case, width, spaces and brackets. It does not infer aliases. This pilot declines to choose from an incomplete inventory above 20,000 live folders, 500 folders in the stage subtree or 1,000 eligible entries in that subtree.

Each form is ranked separately by a numeric version in its filename, such as `V2`, `V2.1` or `第2版`. An unambiguous date in each tied filename can break the tie. Same-day conflicts, missing versions and an unverified newest file block a recommendation for that form. Pending files participate in selection. Typical template, history and backup markers are excluded. The winning DOCX needs matching original bytes, an active readable revision and a matching heading near the beginning. Check local naming conventions before wider use.

There is no trusted submission receipt integration. A question about submission gets an explicit statement of insufficient evidence. Follow-ups can use only the immediately preceding completed selection chain in the same session. The selector rechecks the catalogue, source bytes and revision before locating labels. It never infers a value cell from the position of a label. The original must open even when precise navigation is unavailable.

## Intranet acceptance before merge

Use synthetic names or an authorized isolated copy. Keep real paths, text, original files and chat logs out of public reports.

| Check | Expected result |
| --- | --- |
| Create two forms under 项目 A / 申报阶段 X, each with V1 and V2. Add newer templates, backups, a sibling stage and another project. Ask 我要写【项目 A】【申报阶段 X】，研制和生产情况信息表应该用哪版？ | Two independently verified internal drafts and exactly two original links. Open each and compare it with the intended V2. |
| Ask 那已经递交的是哪版？ in the same session. | No submission claim or draft link without a receipt. |
| Ask 生产单位在哪一格？ with two matching labels in a verified grid. | Confirm each label's table, row and column against the original. Check adjacent labels and absence of field values. |
| Ask 申报单位在哪里填？ with evidence in prose only. | Only the correct document link. No cell or paragraph claim. |
| Ask 注册地址从哪里核对？ with the address in V1 only. | No location or old link. Check all five answers in live SSE and session replay. |
| Add two conflicting latest drafts or register a newer file without an archive. Replace an original, move to a new session or insert an unrelated turn. | No silent fallback, redirected replay citation or selection inherited across gaps. |
| Press Stop immediately and during planning, then repeat on a second turn. | The cancel request uses the current conversation ID and replay ends. Failed confirmation permits a retry. |
| Repeat ordinary recall with empty and populated relation tables, then exceed the optional database budget. | Primary hits survive. Trace includes `relation_expansion` with `query_budget_exceeded`. Verify a subsequent query and commit on the same session. |

The 300 ms budget applies to optional relation expansion, not the full search or chat request. Test the PostgreSQL savepoint and restored statement timeout on a real instance if that deployment uses PostgreSQL. Record database type, build SHA, pass counts and aggregate timings separately.

## Local checks

```sh
uv run ruff check src tests
uv run pytest -q tests/test_project_forms.py tests/test_recall_relation_budget.py tests/test_pilot_document_search.py
cd frontend
node --test tests/turn-cancellation.test.mjs
npm run lint
npm run build
```
