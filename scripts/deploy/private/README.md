# Release an owner-only Library instance

Use this reference to rebuild the four application services from one reviewed
commit. It assumes an existing PostgreSQL 17 cluster, mirror storage and an
approved read-only SMB source. For a local install without SMB, use the
[normal setup](../../../README.md#try-it).

| Service | What it can reach |
| --- | --- |
| `web` | The only published port. Routes `/v1/share-index` to the owner's Unix socket and ordinary requests to `api`. |
| `api` | Uploads, mirror, PostgreSQL socket and approved model services. Serves the optional private OCR socket. |
| `share-index` | Private SQLite, broker socket and optional OCR socket. No network, upload volume or database credentials. |
| `share-broker` | The specified SMB subtree and broker socket. Only this service mounts CIFS. |
| `library-pg` | Existing PostgreSQL data directory. Unix socket only; no network listener. |

## 1. Prepare a separate candidate

Run the commands from the root of a **clean Linux checkout** of the reviewed
commit. Use Docker Compose v2, BuildKit and Node 20. Keep the release settings
outside the checkout. Start from [release.env.example](release.env.example)
and [body-plan.example.json](body-plan.example.json). Use an unused loopback
port, distinct paths, isolated test data and a test account. Never start a
second process against a live PG cluster, owner catalogue or socket directory.

Set the following in your private release settings:

- Pin the three runtime images and PostgreSQL image to reviewed versions.
  The app base needs the Library CLI and dependencies matching `uv.lock`,
  OpenSSL 3 and the [DocReader environment](../../../docs/PDF-PADDLE-OCR.md)
  at `/opt/docreader-venv`. The broker base needs Python 3.11+, `/usr/bin/umount`
  and `test`. The gateway needs Nginx, its MIME types and curl. Keep all base
  images free of credentials, private data and site-specific configuration.
- The launchers check cgroup **v1** memory and memsw limits. The host needs
  CIFS, locked memory and an approved SELinux broker domain. Keep the existing
  host policy. A host without these controls cannot run this reference unchanged.
- Keep `WEB_BIND` on loopback for the example. Match `OWNER_ORIGIN` exactly
  to the browser's scheme, host and port. This gateway passes a private HTTP
  origin; HTTP does not encrypt credentials. For a different ingress, follow
  [the origin and proxy rules](../../../docs/SHARE-INDEX.md#protect-the-connection).
- Match `SOURCE_ID`, account, physical SMB server, dialect, subtree and body
  branches to the approved [broker settings](../../../docs/SHARE-INDEX-BROKER.md).
  The plan starts with one synthetic project. Keep the current production plan
  on upgrade. A project selector of `null` includes **all** matching projects.

Provision the following paths before Compose starts. Missing bind sources are
errors. Give containers the required read access under the existing security
policy; never relabel another service's private mount.

| Path | Contents and ownership |
| --- | --- |
| `PG_DATA` | Initialized PostgreSQL 17 cluster, UID 999, database `library`, non-superuser `library_app`, local SCRAM authentication. |
| `MAIN_HOME` and `PRIVATE_HOME` | Separate persistent directories for uploads and private index respectively, UID 1001, mode 0700. |
| `SOCKETS` | Four dedicated subdirectories: `pg` (999:1001, 0750), `broker` (0:1001, 0750), `web` (1001:1001, 0750), `ocr` (1001:1001, 0700). |
| `KEYS` | Private files readable by UID 1001 only, mode 0600: `pgpass` for the local socket, single-line `api-token`, `api.env` with required upload model profiles, and `share-grant.key` (32 raw bytes, regular file, one link). Keep the key outside both homes. Never store an SMB password here. |
| `API_READER` and `INDEX_READER` | Separate read-only checkouts of the same [pinned upstream source](../../../docs/WEKNORA_INGEST.md), containing `docreader/`. |
| `BODY_PLAN` | A read-only plan file. Its root and exact branches must match the broker arguments. |

Set `PADDLE_ENDPOINT` to the approved private IP URL ending in `/layout-parsing`.
On a fresh isolated test, leave both private OCR switches off initially. Test
`OCR_RELAY=1` with an approved synthetic raster before setting `OCR_QUEUE=1`.
On an upgrade preserve both live switch values and the endpoint. The switches
control private completion separately from upload OCR.

## 2. Build and check the candidate

Choose a unique test project name. The example environment contains no live
values. Put the reviewed settings in the file named by `ENV_FILE`.

~~~sh
set -eu
export REVISION=$(git rev-parse HEAD)
test -z "$(git status --porcelain)"
ENV_FILE=/etc/library/candidate.env
PROJECT=library-candidate
dc() { docker compose -p "$PROJECT" --env-file "$ENV_FILE" -f scripts/deploy/private/compose.yaml "$@"; }
dc config --quiet
(cd frontend && npm ci && npm run build)
dc build api share-broker web
dc up -d --wait library-pg
dc run --rm --no-deps --entrypoint library-db-prepare api
dc up -d --wait --no-build --pull never api share-broker share-index web
dc ps
~~~

The API and index share one application image. Expect five healthy services
and a successful schema preparation on the candidate database. Verify the
loaded package in both processes, not just the image tag:

~~~sh
for service in api share-index; do
  dc exec -T "$service" python -B -c 'import library; print(library.__file__)'
done
dc exec -T web curl -fsS http://127.0.0.1:8091/ready
~~~

Both paths should be `/opt/release/src/library/__init__.py`. Inspect the
revision labels and mounts on the four application containers. No previous
source, individual worker file or old frontend directory should override the
build. From the owner UI, check Server Status for PostgreSQL, mirror storage,
worker and retrieval settings. Verify one upload and one share-only scan using
[the retrieval checks](../../../docs/SEARCH_ACCEPTANCE.md). A healthy Unix
socket alone does not prove that the broker can release a mount or read a file.

## 3. Upgrade only after the queues drain

1. Keep the previous images, Compose files, source overrides and private
   settings available. Record the existing **project name**, database and
   storage paths. Use the site's existing release procedure and service names.
   Never use the candidate project against live data.
2. In authenticated `GET /v1/share-index` results, verify a successful listing,
   active grant and no work in `parsing.counts.pending`, `parsing.pending_edits`,
   `parsing.runtime.active`, `parsing.ocr.counts.pending` or `parsing.ocr.active`.
   Include delayed retries. A disabled or missing OCR section cannot confirm
   completion. Review limits, unavailable sources and errors separately.
3. Coordinate the maintenance window. Stop new writes, recheck for races and
   wait for uploads, listings, extraction and broker release. Defer if work
   resumed. Take consistent, recoverable backups of PostgreSQL, the mirror,
   revisions and the stopped private SQLite store, including any WAL state.
   Protect grants and keys separately. Verify restore on isolated storage.
4. Replace only application services with the tested release. Keep PostgreSQL,
   mounts for persistent data, owner binding, settings and security controls.
   Run approved schema changes once, only if needed. Recheck the build,
   authorized search, physical pages, original download and checkpoint counts
   before reopening writes. Do not clear the index to test an upgrade.

## Roll back without losing new work

Keep a separate administrative session available. If validation fails, stop
new writes and switch the application services back to the previous release
and matching configuration. Check schema compatibility first. If formats
changed, rehearse the [private content rollback](../../../docs/SHARE-INDEX-BROKER.md#incremental-scheduled-listings-for-a-large-source)
on an offline copy. Reconcile writes after the backup before any data restore.
Never reactivate an older saved grant. Recheck readiness and the same source
references after recovery.
