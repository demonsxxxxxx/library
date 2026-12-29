"""Only complete, current private bodies may become hits."""

import io
import json
import signal
import time
from hashlib import sha256
from zipfile import ZipFile

import pytest

from library.share_index import body, docreader
from library.share_index.body import BodyQueue, Plan
from library.share_index.extract import (
    MAX_BODY_BYTES,
    MAX_TEXT_BYTES,
    ExtractError,
    check_child_exit,
)
from test_share_body import A, SCOPE, Session, publish, store as fixture_store, word

store = fixture_store
PDF = "active/Alpha/data/test.pdf"


@pytest.mark.parametrize(
    "code,reason",
    [(3, "memory"), (8, "package"), (9, "output"), (10, "raster"), (11, "input"), (-11, "signal")],
)
def test_child_limits(code, reason):
    with pytest.raises(ExtractError) as exc:
        check_child_exit(code)
    assert (exc.value.code, exc.value.reason) == ("limit", reason)


@pytest.mark.skipif(not hasattr(signal, "SIGKILL"), reason="POSIX signals")
def test_kill_is_not_proof_of_oom():
    with pytest.raises(ExtractError) as killed:
        check_child_exit(-signal.SIGKILL)
    assert killed.value.reason == "killed"


@pytest.mark.parametrize(
    "reason, retry",
    [
        ("package", False),
        ("output", False),
        ("signal", False),
        ("killed", True),
        ("memory", True),
        ("timeout", True),
        ("cpu", True),
    ],
)
async def test_only_one_protected_retry(store, monkeypatch, reason, retry):
    calls = []

    async def parse(path, data, *, recovery, **kwargs):
        calls.append(recovery)
        if not recovery or reason == "memory":
            raise ExtractError("limit", reason=reason)
        return "Recovered entry"

    monkeypatch.setattr(body, "extract", parse)
    publish(store, {A: (b"x", 2)})
    queue = store.bodies
    for _ in range(1 + retry):
        work = queue.batch()
        assert not store.search("::Recovered entry")
        result = await queue.collect(Session({A: b"x"}), work, time.monotonic() + 5, True)
        queue.publish(result)
    assert calls == ([False, True] if retry else [False])
    assert not queue.batch()
    success = retry and reason != "memory"
    assert bool(store.search("::Recovered entry")) == success
    assert queue.status()["counts"] == {"ready" if success else "limit": 1}


def test_office_package_cap_precedes_conversion(tmp_path):
    source = io.BytesIO()
    with ZipFile(source, "w") as z:
        for n in range(2049):
            z.writestr(str(n), b"")
    with pytest.raises(ExtractError) as exc:
        docreader._word_text(tmp_path, source.getvalue(), preview=False, repair_only=False)
    assert exc.value.reason == "package"


def test_word_lines_survive_legacy_limit_without_truncation(monkeypatch, tmp_path):
    line = "|行政字段|测试|\r\n"
    raw = word()

    def project(value, protected=True):
        monkeypatch.setattr(docreader, "_word_text", lambda *a, **kw: value)
        return docreader._project(tmp_path, ".docx", raw, protected_body=protected)

    text = "开头\n" + line * 30000 + "末行"
    assert len(text.encode()) > MAX_TEXT_BYTES
    assert project(text) == text.encode()
    with pytest.raises(ExtractError, match="limit"):
        project(text, False)
    for value in (text * 4, "x" * (MAX_TEXT_BYTES + 1)):
        with pytest.raises(ExtractError) as exc:
            project(value)
        assert exc.value.reason == "output"


def start(store, monkeypatch):
    monkeypatch.setenv("LIBRARY_PRIVATE_OCR_QUEUE", "1")
    store.bodies = BodyQueue(store, Plan(SCOPE))
    publish(store, {PDF: (b"pdf", 1)})
    gen, _ = store.bodies.batch()
    store.bodies.publish(
        (gen, [(PDF, 3, "1", "digest", "ready", "[Page 1]\nOriginal title", False)], 0, 0)
    )
    return store.bodies.ocr


def save(task, row, n, total, text):
    return task.save(
        row, n, total, {1: "Original title"}, text, dict(page=n, added=bool(text)), True
    )


def test_ocr_large_page_map_atomic_restart_and_location(store, monkeypatch):
    task = start(store, monkeypatch)
    row = task.next()
    for n in (1, 2):
        row = save(task, row, n, 3, ("公盘" * 50000) + f" anchor{n}")
    assert len(row["extra"].encode()) > MAX_TEXT_BYTES
    assert not store.search("::anchor2") and store.search("::Original title")
    store.bodies = BodyQueue(store, Plan(SCOPE))
    task = store.bodies.ocr
    row = task.next()
    assert row["seen"] == 2
    row = save(task, row, 3, 3, "final record")
    assert row["extra"] == "{}" and row["state"] == "enriched"
    for n, phrase in enumerate(("anchor1", "anchor2", "final record"), 1):
        assert store.search("::" + phrase)[0]["excerpt"].endswith(f"{n} 页")
    assert store.search("::Original title")
    with store._transaction() as db:
        assert db.execute("SELECT count(*) FROM body_content").fetchone()[0] == 1
        db.execute("INSERT INTO content_fts(content_fts,rank) VALUES('integrity-check',1)")
    store.pause_grant(revoke=True)
    assert not store.search("::final record")


def test_overflow_rolls_back_last_page_and_leaves_native_body(store, monkeypatch):
    task = start(store, monkeypatch)
    row = task.next()
    for n in range(1, 5):
        row = save(task, row, n, 5, "x" * (MAX_BODY_BYTES // 4 - 100))
    with pytest.raises(ExtractError, match="limit"):
        save(task, row, 5, 5, "y" * 380)
    saved = task.next()
    assert saved["seen"] == 4 and "5" not in json.loads(saved["extra"])
    assert store.search("::Original title") and not store.search("::yyyyy")
    task.fail(saved, "limit")
    assert task.next() is None
    assert store.bodies.status()["ocr"]["counts"] == {"limit": 1}


def test_incomplete_checkpoint_cannot_publish(store, monkeypatch):
    task = start(store, monkeypatch)
    save(task, task.next(), 1, 2, "first pending page")
    with store._transaction() as db:
        db.execute("UPDATE body_ocr SET extra='{}'")
    with pytest.raises(ExtractError, match="mapping"):
        save(task, task.next(), 2, 2, "")
    assert task.next()["seen"] == 1
    assert store.search("::Original title") and not store.search("::first pending page")


async def test_recovery_reuses_verified_success_without_retrying_same_content(store, monkeypatch):
    files = {A: b"same", "active/Alpha/data/other.docx": b"same"}
    publish(store, {path: (data, 1) for path, data in files.items()})
    queue = store.bodies
    gen, _ = queue.batch()
    digest = sha256(files[A]).hexdigest()
    queue.publish((gen, [(A, 4, "1", digest, "ready", "Indexed record", False)], 0, 0))
    with store._transaction() as db:
        db.execute("UPDATE body_job SET attempts=1 WHERE status='pending'")
    monkeypatch.setattr(body, "extract", lambda *a, **kw: pytest.fail("duplicate extraction"))
    result = await queue.collect(Session(files), queue.batch(), time.monotonic() + 5, True)
    queue.publish(result)
    assert len(store.search("::Indexed record")) == 2 and queue.batch() is None
    assert queue.status()["reused"] == 1


async def test_protected_batch_reclaims_unused_reservations(store, monkeypatch):
    import asyncio

    queue = BodyQueue(store, Plan(SCOPE, workers=4))
    files = {f"active/Alpha/data/{i}.docx": bytes([i // 2]) for i in range(20)}
    publish(store, {path: (data, 1) for path, data in files.items()})
    calls = []

    async def parse(path, data, **options):
        calls.append(data)
        await asyncio.sleep(0)
        return "small result"

    monkeypatch.setattr(body, "extract", parse)
    result = await queue.collect(Session(files), queue.batch(), time.monotonic() + 5, True)
    queue.publish(result)
    assert len(calls) == len(set(calls)) == 10
    assert queue.status()["counts"] == {"ready": 20}
    assert queue.peak == 4
    assert queue.batch() is None
