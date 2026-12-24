# Library + WeKnora: scoped retrieval pilot

Library decides which source and revision the reader may use. WeKnora Server
ranks candidates. Library verifies quotations and supplies the final location.
The [local parser](WEKNORA_INGEST.md) remains independent of server availability.

## Run one bounded probe

Use [the pilot module](../tools/weknora_retrieval_pilot.py) with a trusted test
runner and a document already present in both systems. The pilot has no upload,
sync or account setup step. It is not wired into user search or the private
share. Do not pass paths, credentials, live source text or client-selected IDs
into the pairing record. Queries may be logged by WeKnora and sent to its
embedding service. Use approved test queries only.

1. Select a current Library upload through normal authorization and project/version
   selection. Resolve the active revision; an old viewer revision is insufficient.
   Match an existing readback receipt by original SHA-256 and size. Check the
   live WeKnora record against the receipt (KB, knowledge ID, file marker, size,
   enabled and completed). Its file marker is not a Library digest.
2. Call the pilot with owner-supplied callbacks. The transport accepts only the
   approved API origin and should reject redirects and non-2xx responses. The
   authorization callback reloads the current permitted revisions on each call.

```python
count, hits = probe(
    pair, question="Where is the delivery date?", literal="Delivery date",
    mode="keyword", authorized=current_refs, post=authenticated_post,
    read=lambda ref, allowed: archive.read(ref, allowed=allowed),
)
for hit in hits:
    archive.read_hit(pair.revision, hit, allowed=current_refs())
```

3. Run keyword, vector and hybrid separately. Validate the actual channels in
   the service logs; a successful hybrid response can be partial. The literal
   is a verification target, never an expansion of the question sent upstream.
   Report the candidate count and verified locations separately. A matching
   phrase does not by itself answer a question or prove approval status.

The request limits retrieval to one authorized document and disables context
expansion. The pilot rejects cross-document results. It requires exact,
non-partial source mappings, an unchanged source marker, a quote contained in
the returned text and one matching Library location. For PDF the physical page
must agree. A Word block counts paragraphs and tables together; never use its
number as a Library paragraph or cell. The current document's source map, not a
remote block ID, supplies that address. For split transports, use
`search_request` before the call and `verified_hits` with freshly resolved access
and the current revision afterwards. A missing pairing, unavailable service,
ambiguous quote and verified hit are distinct outcomes.

## Before expanding the pilot

- Verify the generated-question exclusion on the deployed PostgreSQL keyword
  backend. The [v0.9.1 query](https://github.com/Tencent/WeKnora/blob/v0.9.1/internal/application/repository/retriever/postgres/repository.go)
  can produce SQLSTATE XX000 on ParadeDB. Compare the
  [upstream predicate](https://github.com/Tencent/WeKnora/blob/3b7f18c988802a65b27a2dbecc6df4bb3122e087/internal/application/repository/retriever/postgres/repository.go)
  and its integration tests. A SQL replay does not qualify the deployed API.
- Standard [file ingestion](https://github.com/Tencent/WeKnora/blob/v0.9.1/internal/application/service/knowledge_create.go)
  saves a file. Keep the [private share](SHARE-INDEX-BROKER.md) isolated. Before
  transferring even derived text, approve retention, recipients, identity and
  revocation. Test an opaque evidence ID round trip, deletion and reauthorization
  without uploading an original. Otherwise keep retrieval local for that source.
- Recheck the upstream search request, source locator and file revision contracts
  on upgrade. Run `python -m pytest tests/test_weknora_retrieval_pilot.py` for
  local scope and archive verification. The fixtures exercise synthetic PDFs,
  table cells and revocation; live endpoint behavior requires a separate trial.
