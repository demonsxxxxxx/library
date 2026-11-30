# Implementation and verification plan

## Order of work

1. **Define the isolated service contract.** Add opt-in owner-only config, fail-closed HTTPS authentication and source binding, request/status response models, and a typed connector interface. Use a fake connector in application tests. Restrict the privileged broker to the configured subtree and run lifecycle; prove that credentials never enter persistable responses, validation errors, task state, logs, process arguments, or a general worker. Reject invalid settings without breaking existing Library behavior. Keep source-loss and authentication errors distinct.
2. **Extract and publish derived text.** Select native DOCX and text PDF extraction without the model-assisted pipeline. Add fixtures for Chinese text and short search terms, parser failure, unsupported formats, maliciously large inputs, and version changes. Implement the isolated store, atomic replacement, search, bounded text preview, and owner-initiated clear. Test stable IDs, unchanged skips, old-result removal after success, stale job fencing, and last-good reads after a failed refresh. Verify the derived data does not appear in ordinary uploads, raw download, Agent, exports, or WebDAV.
3. **Wire Settings and Share Search.** Reuse project Settings sections, API client, localization and theme. The single action submits credentials once and begins polling the accepted run. Make status understandable through text, not color alone; show connection vs indexing, last successful date, counts, and clear/retry paths. Search and preview show local extracted text. Check keyboard interaction, password masking/clearing, errors, and rendering on desktop and a narrow screen. Reapply the relevant form guidance before editing frontend code.
4. **Add the deployable Linux broker and operations guide.** Validate supported mount and credential transport on the host stack using a controlled fixture. Demonstrate effective read-only mount, bounded browse/read, trusted source binding, and release after normal exit and worker loss. Prove raw bytes cannot spill to disk-backed scratch, swap, logs, or dumps. Document operator setup, recovery, and the approved activation gate. Do not mount the live share or use real credentials until given approval for isolated live acceptance.

## Decisive checks

Run focused tests first. Paths are planned, not yet present. Use the assigned absolute workspace-local base for `--basetemp` and do not rely on global pytest scratch.

```powershell
$project = (Get-Location).Path
$pyTemp = "$project/.pytest-tmp/$env:CODEX_THREAD_ID"
uv run --extra dev pytest -q --basetemp $pyTemp tests/test_share_index_api.py tests/test_share_index_versioning.py tests/test_share_index_connector.py
uv run --extra dev pytest -q --basetemp $pyTemp tests/test_ingest_cancellation_unit.py
uv run --extra dev ruff check src/library tests
npm --prefix "$project/frontend" run build
```

Add adjacent tests for any ordinary settings or export surface actually changed. Run an isolated browser check with synthetic credentials and documents. Observe that the accepted run completes after closing the browser, a restart returns interrupted rather than retrying credentials, and a private search/preview reads after unmount. Check the denied paths against the same candidate rather than relying on the separation in the design alone. On Linux, use synthetic content to verify the effective mount, read-only flags, credential/scratch diagnostics, worker-death cleanup, and absence of a persistent original on each affected failure path. Do not test write denial by trying to write into the live share.

## Review and rollout gates

- Before implementation: review `prd.md`, `design.md`, and this plan with the owner; obtain explicit approval to implement. Validate both context manifests. No product edits happen in planning.
- Before the isolated live check: an owner-only HTTPS instance, restricted connector, authorized fixture/root, confirmed storage/swap policy, and independently usable disable/cleanup path. The owner supplies credentials through the approved Settings page. Read only the authorized fixture for the first live verification. Verify direct CIFS from the candidate, successful extracted search, released mount, and no original on persistent volumes. Delineate any incompatible legacy SMB/DFS behavior rather than weakening the transport.
- Before any broader scan or production rollout: review scope, private instance configuration, test evidence, and rollback. A successful fixture run is not authority to change an existing shared service. No implicit deployment or migration.
