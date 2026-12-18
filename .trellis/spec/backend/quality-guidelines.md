# Quality Guidelines

> Code quality standards for backend development.

---

## Overview

<!--
Document your project's quality standards here.

Questions to answer:
- What patterns are forbidden?
- What linting rules do you enforce?
- What are your testing requirements?
- What code review standards apply?
-->

(To be filled by the team)

---

## Forbidden Patterns

<!-- Patterns that should never be used and why -->

(To be filled by the team)

---

## Required Patterns

### Process-wide owned resources live in a lifecycle singleton

Any resource that is process-scoped and must be startable/stoppable at runtime
(not just at process start/end) — the in-process `TaskRunner` is the canonical
example — must NOT be constructed ad-hoc inside `main.py`'s lifespan. It lives
in a module-level singleton with idempotent, lock-guarded entry points.

See `src/library/services/worker_lifecycle.py`:

```python
_runner: TaskRunner | None = None
_lock: asyncio.Lock | None = None

async def start() -> bool:
    global _runner
    async with _get_lock():
        if _runner is not None and _runner.is_running:
            return False          # idempotent — no-op when already running
        runner = TaskRunner()
        await runner.start()
        _runner = runner
        return True

async def stop() -> bool:
    global _runner
    async with _get_lock():
        if _runner is None:
            return False          # no-op when not running
        runner = _runner
        _runner = None
        await runner.stop()       # drain in-flight work, never abandon it
        return True

def is_running() -> bool:
    runner = _runner
    return runner is not None and runner.is_running
```

Rules:
- `start()` / `stop()` are **idempotent** — concurrent callers race on an
  `asyncio.Lock`, exactly one call actually starts/stops.
- The singleton must expose a `reset()` test hook and be torn down in
  `tests/conftest.py::_restore_module_test_state` (see Testing Requirements).
- Toggle-on/off from an API handler maps 1:1 onto `start()`/`stop()`; a live
  status getter (`is_running()`) is separate from the *configured* intent
  (`worker_enabled`).

---

## Testing Requirements

### Distinguish empty OCR from a failed PDF page

For the WeKnora PDF archive, an empty, valid PaddleOCR result can leave a
verified page image with no transcription. Record `image_page_archived_no_text`
as partial coverage and keep the physical page available. Exclude it from
failed-page counts and text indexing. This is not evidence that the source
page was blank. A missing page image, OCR timeout, or invalid OCR response
must not be accepted as an archived page on this basis.

For WeKnora XLSX ingest, an archive of validated images can also have no
transcription. When OCR is disabled, not applicable to original EMF attachments,
or returns valid empty results, keep the images and build a catalogue summary
from the original filename, visible sheet names and archived image count. Keep
metadata terms out of the source map and report zero indexed body text. Do not
use this fallback for OCR service errors or a workbook with no archived images.

For background WeKnora PDF ingest, a DocReader subprocess timeout can resume
through the existing bounded shard pipeline, even with proactive sharding off.
Keep the subprocess deadline and original page numbering. Resume verified
shards for the same delivery instead of retrying the whole-file parse again.
An operator-confirmed packaging-artwork review is separate from parser evidence
and applies only to the verified source revision. Preserve the archived pages
and raw failure records; exclude the reviewed pages from unresolved failures
and automatic visual fallback.

If DocReader opens an original PDF but pypdf cannot resolve its root when
preparing OCR input, use the bounded shard path to rebuild parse copies. Reject
encrypted originals before PDFium writes a shard, including files opened with
an empty password. Publish the source checksum and physical page locators of
the original, not the parse copies. Other PDF and OCR errors keep their normal
handling.

### Budget Excel address verification on content-bearing cells

Stream the worksheet XML without expanding its declared dimensions. Excel may
serialize a fully formatted column as a million empty cells. Skip those empty
elements before charging the Office address budget; still count cells with
values or formulas, even when a formula has no cached display value. Keep the
existing Office package limits and verify original coordinates for citations.

### Tear down process-wide singletons at module boundaries

`worker_lifecycle._runner` (and any future process-wide singleton) must be
reset in `tests/conftest.py::_restore_module_test_state`, which already runs at
the start and end of every module. Without this, a runner left running by one
test module makes the next module see `is_running() == True` and fail
web-toggle baselines.

```python
# inside _restore_module_test_state()
runner = worker_lifecycle._runner
worker_lifecycle._runner = None
worker_lifecycle._lock = None
if runner is not None and runner.is_running:
    asyncio.run(runner.stop())
```

Note the `_lock` reset: a lock bound to a previous event loop must not leak into
the next module either.

### Never reset a running singleton via monkeypatch teardown

**Forbidden**: using `monkeypatch.setattr` in a fixture's teardown to "clear" a
singleton attribute. `monkeypatch` records the value present at teardown time as
the thing to restore — if that value is a *running* runner, monkeypatch's undo
puts it right back, leaking state into the next test/module.

```python
# BAD — the running FakeRunner is captured as the "original" and re-restored
@pytest.fixture
def runner(monkeypatch):
    ...
    yield
    monkeypatch.setattr(wl, "_runner", None)   # undo restores the runner!

# GOOD — direct assignment; nothing to re-restore
@pytest.fixture
def runner(monkeypatch):
    ...
    yield
    wl._runner = None
    wl._lock = None
```

The same rule applies to any process-wide singleton fixture, not just
`worker_lifecycle`.

### Cross-loop teardown: `stop()` awaits a loop-bound lock/task

`tests/conftest.py::_restore_module_test_state` runs in a fresh event loop
(`asyncio.run`). If a test leaves a *real* `TaskRunner` running, that runner's
polling-loop task and internal lock are bound to the test's (now-closed) loop.
Calling `runner.stop()` from the fresh loop awaits that dead loop's lock/task
and raises `asyncio.CancelledError`.

Two layers of defense (both needed):

1. **Tests stop their own runner** before returning — leave the module with the
   runner stopped so teardown never joins a loop-bound task.
2. **`reset()` swallows the stop failure** — catch
   `(asyncio.CancelledError, Exception)` (CancelledError is a `BaseException`,
   so `except Exception` alone will NOT catch it). The globals are already
   cleared before the stop, so the stop is best-effort.

```python
# worker_lifecycle.reset()
_runner = None
if runner is not None:
    try:
        await runner.stop()
    except (asyncio.CancelledError, Exception):
        log.warning("runner stop failed across loops", exc_info=True)
```

---

## Code Review Checklist

<!-- What reviewers should check -->

(To be filled by the team)
